"""The owner's PWA: a device-authenticated app server and an optional admin server.

Both listen on loopback only. Publish the app through a reverse proxy on a private
network (for example Tailscale Serve, or Caddy reachable only over a VPN); see the README.
The admin server exposes invites and devices over HTTP for an external console; it is
disabled unless ADMIN_TOKEN is set, and the `bankhub invite` / `bankhub devices` commands
do the same from the terminal.
"""

import asyncio
import dataclasses
import csv
import hashlib
import io
import hmac
import json
import os
import re
import threading
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from starlette.concurrency import run_in_threadpool
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .. import category_groups, fx, ledger, mcp_auth, sync, trips
from ..config import Config, _read_env_file, load_config
from ..db import connect, connect_readonly, transaction, utcnow
from .. import statements
from ..statements import csv_import
from ..enablebanking import EnableBanking
from ..rules import load_rules
from . import data, rules_edit
from .alerts import Alerts
from .auth import AuthStore, RedeemLimiter

COOKIE = "bankhub_device"
STATIC = Path(str(resources.files("bankhub") / "web" / "static"))
SHELL_FILES = {"index.html", "app.js", "style.css", "manifest.webmanifest", "pwa-update.js", "sw-update.js",
               "bust.html", "bust.js", "PWA-KIT-LICENSE"}
MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


@dataclass
class WebConfig:
    core: Config
    admin_token: str | None
    base_url: str          # public URL of the app, e.g. https://host.ts.net/bank
    cookie_path: str
    port: int
    admin_port: int
    bind: str = "127.0.0.1"   # 0.0.0.0 only inside a container whose port is published to loopback
    background: bool = False  # the running server's own jobs (the weekly summary); off for tests
    mcp_url: str | None = None  # the public AI-assistant endpoint (`bankhub mcp-http`), if one is set up

    @property
    def callback_url(self) -> str:
        return self.base_url.rstrip("/") + "/callback"


def load_web_config(core: Config | None = None) -> WebConfig:
    core = core or load_config()
    env = {**_read_env_file(core.data_dir / ".env"), **os.environ}
    token = env.get("ADMIN_TOKEN") or None
    return WebConfig(core=core, admin_token=token,
                     base_url=env.get("PUBLIC_BASE_URL", "http://127.0.0.1:8041").rstrip("/"),
                     # The cookie is scoped to the app's own path (e.g. /bank) unless set explicitly.
                     cookie_path=env.get("COOKIE_PATH") or (urlsplit(env.get("PUBLIC_BASE_URL", "")).path.rstrip("/") or "/"),
                     port=int(env.get("WEB_PORT", "8041")), admin_port=int(env.get("ADMIN_PORT", "8141")),
                     bind=env.get("BANKHUB_BIND", "127.0.0.1"),
                     mcp_url=(env.get("BANKHUB_MCP_URL") or "").rstrip("/") or None)


try:
    from importlib.metadata import version as _pkg_version
    APP_VERSION = _pkg_version("bankhub")
except Exception:                     # running from a checkout that was never installed
    APP_VERSION = "dev"


def _build_version() -> str:
    h = hashlib.sha256()
    for p in sorted(STATIC.rglob("*")):
        if p.is_file():
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


class Redeem(BaseModel):
    code: str


class Rule(BaseModel):
    pattern: str
    category: str
    subcategory: str | None = None
    name: str | None = None
    card_only: bool = False      # a named shop seen only in card payments: never names a bank transfer


class LinkStart(BaseModel):
    bank: str


class RuleEdit(BaseModel):
    etag: str
    patterns: list[str]
    category: str
    subcategory: str | None = None
    name: str | None = None


class Recategorize(BaseModel):
    scope: str            # "payee": every payment to this payee (a rule); "one": this payment only
    category: str
    subcategory: str | None = None
    pattern: str | None = None   # the match text the owner chose; a narrower one makes a new rule
    name: str | None = None


class CategoryGroup(BaseModel):
    category: str
    group: str


class SplitPart(BaseModel):
    amount: float                 # in the payment's currency, positive
    category: str
    subcategory: str | None = None
    note: str | None = None       # the owner's own words; kept out of the redacted ledger


class Split(BaseModel):
    parts: list[SplitPart]


class Trip(BaseModel):
    name: str                     # the owner's own words; never shown to the AI assistant
    start: str                    # YYYY-MM-DD
    end: str


class TripPayment(BaseModel):
    included: bool | None = None  # True: add it, False: take it out, None: back to automatic


def _check_trip(body: Trip) -> tuple[str, str, str]:
    name = body.name.strip()[:60]
    if not name:
        raise HTTPException(400, "Give the trip a name.")
    try:
        start, end = date.fromisoformat(body.start), date.fromisoformat(body.end)
    except ValueError:
        raise HTTPException(400, "Dates must be YYYY-MM-DD.")
    if end < start:
        raise HTTPException(400, "The trip ends before it starts.")
    if (end - start).days > 366:
        raise HTTPException(400, "A trip can last at most a year.")
    return name, start.isoformat(), end.isoformat()


class PushSubscription(BaseModel):
    endpoint: str
    keys: dict


class AssistantSwitch(BaseModel):
    enabled: bool


class AlertSettings(BaseModel):
    large_payment_ron: float | None = None
    balance_below_ron: float | None = None
    income_late: bool | None = None
    price_change: bool | None = None
    consent_expiring: bool | None = None
    health: bool | None = None
    card_due: bool | None = None
    details: bool | None = None
    weekly: bool | None = None
    weekly_day: int | None = None
    weekly_hour: int | None = None
    show_pending: bool | None = None
    payday_months: bool | None = None


class AccountName(BaseModel):
    name: str | None = None


class Group(BaseModel):
    name: str
    behaviour: str
    category: str = "family"
    subcategory: str | None = None
    money_back: str = "money_in"
    sent_as: str = "spending"
    accounts: list[str] | None = None
    payees: list[str] = []
    ignored: list[str] = []


class CsvBody(BaseModel):
    account: str
    csv: str
    delimiter: str | None = None
    mapping: dict | None = None
    rebuild_after: bool = True


class OneOff(BaseModel):
    value: bool | None     # True: always one-off, False: never, None: automatic (by size)


CATEGORY = re.compile(r"^[a-z_]{2,30}$")


def _check_category(category: str, subcategory: str | None) -> None:
    if not CATEGORY.match(category) or (subcategory and not CATEGORY.match(subcategory)):
        raise HTTPException(400, "Categories are lowercase letters and underscores, 2-30 characters.")


def _secure(app: FastAPI) -> None:
    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if request.url.path.startswith("/api/") or request.url.path == "/callback":
            response.headers["Cache-Control"] = "no-store"
        return response


def create_app(cfg: WebConfig) -> FastAPI:
    # Apply any pending database migrations before serving: the app's reads use read-only
    # connections, which never migrate, so a new column would otherwise be missing until the next sync.
    connect(cfg.core.db_path).close()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    _secure(app)
    app.add_middleware(GZipMiddleware, minimum_size=800)
    auth = AuthStore(cfg.core.data_dir / "web.db")
    alerts = Alerts(cfg.core.data_dir / "web.db", cfg.core.data_dir)
    assistant = mcp_auth.Store(cfg.core.data_dir / "web.db")
    data.show_pending(alerts.settings()["show_pending"])
    data.payday_months(alerts.settings()["payday_months"])
    if cfg.background:
        def weekly_loop():
            # Checks every five minutes whether the weekly summary is due; sending is logged, so it goes once.
            while True:
                time.sleep(300)
                try:
                    with closing(connect_readonly(cfg.core.db_path)) as conn:
                        alerts.weekly(conn)
                except Exception as e:      # never stop the loop; the next check tries again
                    print(f"weekly summary: {type(e).__name__}: {e}", flush=True)
        threading.Thread(target=weekly_loop, daemon=True, name="weekly-summary").start()
    limiter = RedeemLimiter()
    write_lock = threading.Lock()   # rebuilds and syncs from the UI run one at a time
    link_status: dict = {}          # the latest bank import started from the app
    version = _build_version()

    def ro():
        return closing(connect_readonly(cfg.core.db_path))

    def device(request: Request) -> dict:
        dev = auth.device_for_token(request.cookies.get(COOKIE))
        if not dev:
            raise HTTPException(401, "This device is not registered.")
        if request.method != "GET" and request.headers.get("x-bankhub") != "1":
            # A custom header cannot be sent cross-site without a CORS preflight, which we never allow.
            raise HTTPException(403, "Missing request header.")
        return dev

    def rebuild() -> dict:
        with write_lock, closing(connect(cfg.core.db_path)) as conn:
            fx.ensure_rates(conn)
            return ledger.rebuild(conn, load_rules(cfg.core.rules_path), one_off_ron=cfg.core.one_off_ron)

    # --- shell -------------------------------------------------------------------

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js")
    def service_worker():
        body = (STATIC / "sw.js").read_text().replace("__BUILD_VERSION__", version)
        return Response(body, media_type="text/javascript", headers={"Cache-Control": "no-cache, no-store"})

    @app.get("/bust")
    def bust():
        return FileResponse(STATIC / "bust.html", headers={"Cache-Control": "no-store", "Clear-Site-Data": '"cache"'})

    @app.get("/icons/{name}")
    def icon(name: str):
        path = STATIC / "icons" / name
        if not re.fullmatch(r"[a-z0-9-]+\.(png|svg)", name) or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})

    # --- registration ------------------------------------------------------------

    @app.post("/api/invites/redeem")
    @app.post("/api/auth/redeem")
    def redeem(body: Redeem, response: Response):
        if limiter.blocked():
            raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
        result = auth.redeem(body.code)
        if not result:
            limiter.fail()
            raise HTTPException(400, "This code is not valid. It may have been used, revoked or expired.")
        token, dev = result
        response.set_cookie(COOKIE, token, max_age=400 * 86400, path=cfg.cookie_path, httponly=True,
                            secure=cfg.base_url.startswith("https://"), samesite="lax")
        return {"device": dev}

    @app.get("/api/me")
    def me(dev: dict = Depends(device)):
        return {"device": dev}

    # --- data --------------------------------------------------------------------

    @app.get("/api/overview")
    def overview(month: str | None = None, dev: dict = Depends(device)):
        if month and not MONTH.match(month):
            raise HTTPException(400, "month must be YYYY-MM")
        with ro() as conn:
            m = month or data.months(conn).name(date.today())
            out = data.overview(conn, m)
            out.update(groups_of(conn))
            start, end = data.months(conn).bounds(m)
            # The month's trips; the month in progress also shows the ones still to come.
            today = date.today().isoformat()
            ahead = start <= today <= end
            out["trips"] = [t for t in trips.summaries(conn, groups=out["category_groups"])
                            if (t["start"] <= end and t["end"] >= start) or (ahead and t["end"] >= today)]
            out["trips_total"] = conn.execute("SELECT count(*) FROM trips").fetchone()[0]
            return out

    @app.get("/api/transactions")
    def transactions(month: str | None = None, category: str | None = None, q: str | None = None,
                     account: str | None = None, include_internal: bool = True, kind: str | None = None,
                     trip: int | None = None, limit: int = 50, offset: int = 0, dev: dict = Depends(device)):
        if month and not MONTH.match(month):
            raise HTTPException(400, "month must be YYYY-MM")
        with ro() as conn:
            out = data.transactions(conn, month=month, category=category, q=q, account=account,
                                    include_internal=include_internal, kind=kind, trip=trip, limit=limit,
                                    offset=max(0, offset))
            out.update(groups_of(conn))
            return out

    @app.get("/api/recurring")
    def recurring(dev: dict = Depends(device)):
        with ro() as conn:
            return data.recurring(conn)

    @app.get("/api/accounts")
    def accounts(dev: dict = Depends(device)):
        with ro() as conn:
            result = data.accounts(conn)
        result["can_link"] = bool(cfg.core.app_id) and cfg.core.redirect_url == cfg.callback_url
        result["link_status"] = dict(link_status) or None
        with ro() as conn:
            result["health"] = data.health(conn, cfg.core.data_dir)
        result["problems"] = data.problems(result["health"])
        result["version"] = APP_VERSION
        result["one_off_ron"] = cfg.core.one_off_ron
        result["callback_url"] = cfg.callback_url
        return result

    @app.get("/api/status")
    def status(dev: dict = Depends(device)):
        """What needs a look (a bank not syncing, backups, an old card statement), for the banner on Month."""
        with ro() as conn:
            return {"problems": data.problems(data.health(conn, cfg.core.data_dir))}

    @app.get("/api/alerts")
    def alerts_status(dev: dict = Depends(device)):
        return alerts.status(dev["id"])

    @app.get("/api/week")
    def week(dev: dict = Depends(device)):
        """The latest weekly summary (worked out now, the same way it is sent), and when it was due."""
        from . import weekly
        st = alerts.settings()
        at = weekly.last_scheduled(datetime.now(), int(st["weekly_day"]), int(st["weekly_hour"]))
        with ro() as conn:
            return {"at": at.isoformat(timespec="minutes"), "summary": weekly.summary(conn, at.date())}

    @app.post("/api/alerts/settings")
    def alerts_settings(body: AlertSettings, dev: dict = Depends(device)):
        saved = alerts.save_settings({k: v for k, v in body.model_dump().items() if v is not None})
        data.show_pending(saved["show_pending"])
        data.payday_months(saved["payday_months"])
        return saved

    @app.post("/api/push/subscribe")
    def push_subscribe(body: PushSubscription, dev: dict = Depends(device)):
        try:
            alerts.subscribe(dev["id"], body.model_dump())
        except ValueError as e:
            raise HTTPException(400, str(e))
        return alerts.status(dev["id"])

    @app.post("/api/push/unsubscribe")
    def push_unsubscribe(dev: dict = Depends(device)):
        alerts.unsubscribe(dev["id"])
        return alerts.status(dev["id"])

    @app.post("/api/push/test")
    def push_test(dev: dict = Depends(device)):
        if not alerts.test(dev["id"]):
            raise HTTPException(400, "This device is not subscribed, or the push service refused the message.")
        return {"ok": True}

    # --- the AI assistant (the remote MCP endpoint, which runs as its own process) -----------

    def assistant_state() -> dict:
        return {"enabled": assistant.enabled(), "url": f"{cfg.mcp_url}/mcp" if cfg.mcp_url else None,
                "clients": assistant.clients(), "calls": assistant.recent_calls(20)}

    @app.get("/api/assistant")
    def assistant_status(dev: dict = Depends(device)):
        return assistant_state()

    @app.post("/api/assistant")
    def assistant_switch(body: AssistantSwitch, dev: dict = Depends(device)):
        assistant.set_enabled(body.enabled)
        return assistant_state()

    @app.post("/api/assistant/pairing")
    def assistant_pairing(dev: dict = Depends(device)):
        if not assistant.enabled():
            raise HTTPException(409, "Turn the connection on first.")
        return assistant.new_pairing_code()

    @app.post("/api/assistant/clients/{client_id}/disconnect")
    def assistant_disconnect(client_id: str, dev: dict = Depends(device)):
        if not assistant.disconnect(client_id):
            raise HTTPException(404, "No such connection.")
        return assistant_state()

    @app.post("/api/accounts/{alias}/name")
    def rename(alias: str, body: AccountName, dev: dict = Depends(device)):
        with write_lock, closing(connect(cfg.core.db_path)) as conn:
            if not data.rename_account(conn, alias, body.name):
                raise HTTPException(404)
        return {"ok": True}

    def save_group(group_id: int | None, body: Group):
        _check_category(body.category, body.subcategory)
        payload = body.model_dump(exclude_none=True)
        try:
            with write_lock, closing(connect(cfg.core.db_path)) as conn, transaction(conn):
                gid = data.save_group(conn, group_id, payload)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except LookupError:
            raise HTTPException(404)
        return {"id": gid, "rebuilt": rebuild()}

    @app.post("/api/groups")
    def create_group(body: Group, dev: dict = Depends(device)):
        return save_group(None, body)

    @app.post("/api/groups/{group_id}")
    def update_group(group_id: int, body: Group, dev: dict = Depends(device)):
        return save_group(group_id, body)

    @app.delete("/api/groups/{group_id}")
    def remove_group(group_id: int, dev: dict = Depends(device)):
        with write_lock, closing(connect(cfg.core.db_path)) as conn:
            with transaction(conn):
                found = data.delete_group(conn, group_id)
            if not found:
                raise HTTPException(404)
        return {"rebuilt": rebuild()}

    @app.post("/api/statements")
    async def add_statement(request: Request, rebuild_after: bool = True, account: str | None = None,
                            dev: dict = Depends(device)):
        """A statement file (PDF, CAMT.053 XML or OFX) as the request body. Only what is read from it is kept.
        `account`: the linked account it belongs to, when the file does not say so in a way Bank Hub recognises."""
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > statements.MAX_PDF_BYTES:
            raise HTTPException(413, "That PDF is larger than 5 MB.")
        body = await request.body()
        try:
            st = statements.parse_statement(await run_in_threadpool(statements.statement_text, body))
            if account and isinstance(st, statements.AccountStatement):
                st.alias = account
            with write_lock, closing(connect(cfg.core.db_path)) as conn:
                result = statements.store(conn, st)
        except statements.NotLinked as e:
            raise HTTPException(409, str(e))
        except statements.StatementError as e:
            raise HTTPException(400, str(e))
        if rebuild_after:
            result["rebuilt"] = rebuild()
        return result

    def _csv_account(conn, alias: str):
        acc = conn.execute("SELECT id, alias, institution, currency, coalesce(display_name, alias) AS name FROM accounts"
                           " WHERE alias = ? AND source = 'bank' AND active = 1", (alias,)).fetchone()
        if not acc:
            raise HTTPException(404, "That account is not linked.")
        return acc

    @app.post("/api/statements/csv/preview")
    def csv_preview(body: CsvBody, dev: dict = Depends(device)):
        """What a CSV looks like, and the column mapping to start from (the one saved for the account, if any)."""
        try:
            result = csv_import.sniff(body.csv, body.delimiter)
        except statements.StatementError as e:
            raise HTTPException(400, str(e))
        with ro() as conn:
            acc = _csv_account(conn, body.account)
            saved = conn.execute("SELECT mapping FROM statement_formats WHERE account_id = ?", (acc["id"],)).fetchone()
        result["saved"] = json.loads(saved[0]) if saved else None
        return result

    @app.post("/api/statements/csv")
    def csv_add(body: CsvBody, dev: dict = Depends(device)):
        """Adds the rows of a CSV the account does not have yet, with the mapping the owner confirmed."""
        if len(body.csv) > csv_import.MAX_CSV_CHARS:
            raise HTTPException(413, "That file is too large.")
        try:
            with write_lock, closing(connect(cfg.core.db_path)) as conn:
                acc = _csv_account(conn, body.account)
                mapping = csv_import.clean_mapping(body.mapping or {})
                st = csv_import.statement_from_csv(body.csv, mapping, bank=acc["institution"], alias=acc["alias"],
                                                   currency=acc["currency"])
                result = statements.store(conn, st)
                with transaction(conn):
                    conn.execute("INSERT INTO statement_formats(account_id, mapping, updated_at) VALUES (?,?,?)"
                                 " ON CONFLICT(account_id) DO UPDATE SET mapping=excluded.mapping, updated_at=excluded.updated_at",
                                 (acc["id"], json.dumps(mapping), utcnow()))
        except statements.StatementError as e:
            raise HTTPException(400, str(e))
        if body.rebuild_after:
            result["rebuilt"] = rebuild()
        return result

    @app.get("/api/export.csv")
    def export_csv(dev: dict = Depends(device)):
        """Every transaction, as a spreadsheet. Downloaded by the owner's device only (it has names)."""
        with ro() as conn:
            rows = data.export_transactions(conn)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=data.EXPORT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="bankhub-transactions-{date.today().isoformat()}.csv"'})

    @app.get("/api/export.json")
    def export_json(dev: dict = Depends(device)):
        """Everything, as JSON: accounts, transactions, groups, cards, recurring payments, net worth, own rules."""
        rules_text = cfg.core.rules_path.read_text() if cfg.core.rules_path.exists() else ""
        with ro() as conn:
            body = data.export_everything(conn, rules_text)
        return Response(json.dumps(body, ensure_ascii=False, indent=1, default=str), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="bankhub-export-{date.today().isoformat()}.json"'})

    @app.get("/api/inbox")
    def inbox(dev: dict = Depends(device)):
        with ro() as conn:
            result = data.inbox(conn)
            result["categories"] = categories(conn)
        return result

    def categories(conn) -> list[str]:
        rules_text = cfg.core.rules_path.read_text() if cfg.core.rules_path.exists() else ""
        defaults = (resources.files("bankhub") / "data" / "categories.yaml").read_text()
        return sorted(set(data.category_choices(conn, defaults)) | set(data.category_choices(conn, rules_text)))

    def groups_of(conn) -> dict:
        """Each category's colour group, and the groups in their stacking order."""
        chosen = rules_edit.load(cfg.core.rules_path).get("category_groups") or {}
        return {"category_groups": category_groups.group_map(categories(conn), chosen),
                "colour_groups": [{"id": k, "name": n} for k, n in category_groups.GROUPS]}

    @app.put("/api/category_groups")
    def set_category_group(body: CategoryGroup, dev: dict = Depends(device)):
        _check_category(body.category, None)
        if not category_groups.valid_group(body.group):
            raise HTTPException(400, "Unknown group.")
        with write_lock:
            current = rules_edit.load(cfg.core.rules_path)
            chosen = dict(current.get("category_groups") or {})
            if body.group == category_groups.DEFAULTS.get(body.category, category_groups.OTHER):
                chosen.pop(body.category, None)      # back to the default: nothing to remember
            else:
                chosen[body.category] = body.group
            if chosen:
                current["category_groups"] = chosen
            else:
                current.pop("category_groups", None)
            rules_edit.save(cfg.core.rules_path, current)
        with ro() as conn:
            return groups_of(conn)

    @app.post("/api/inbox/rule")
    def add_rule(body: Rule, dev: dict = Depends(device)):
        _check_category(body.category, body.subcategory)
        try:
            entry = rules_edit.add(cfg.core.rules_path, patterns=[body.pattern], category=body.category,
                                   subcategory=body.subcategory, name=body.name or None,
                                   card_only=bool(body.name) and body.card_only)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"rule": entry, "rebuilt": rebuild()}

    @app.get("/api/rules")
    def list_rules(dev: dict = Depends(device)):
        with ro() as conn:
            return {"rules": rules_edit.list_rules(conn, cfg.core.rules_path), "categories": categories(conn),
                    **groups_of(conn)}

    @app.put("/api/rules/{rule_id}")
    def edit_rule(rule_id: str, body: RuleEdit, dev: dict = Depends(device)):
        _check_category(body.category, body.subcategory)
        try:
            entry = rules_edit.update(cfg.core.rules_path, rule_id, body.etag, patterns=body.patterns,
                                      category=body.category, subcategory=body.subcategory, name=body.name)
        except rules_edit.RuleConflict as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"rule": entry, "rebuilt": rebuild()}

    @app.delete("/api/rules/{rule_id}")
    def delete_rule(rule_id: str, etag: str, dev: dict = Depends(device)):
        try:
            rules_edit.delete(cfg.core.rules_path, rule_id, etag)
        except rules_edit.RuleConflict as e:
            raise HTTPException(409, str(e))
        return {"rebuilt": rebuild()}

    def payee_source(row) -> str:
        return (row["counterparty_name"] if row["counterparty_has_account"]
                else (row["remittance"] if row["remittance"] and "*" in row["remittance"] else
                      row["counterparty_name"] or row["remittance"])) or ""

    @app.get("/api/transactions/{tx_id}/payee_rule")
    def payee_rule(tx_id: int, dev: dict = Depends(device)):
        """The rule 'all payments to this payee' would create or change, and what it would catch."""
        with ro() as conn:
            row = conn.execute("""SELECT t.*, c.merchant, c.counterparty_type FROM transactions_raw t
                                  JOIN transactions_clean c ON c.id = t.id WHERE t.id = ?""", (tx_id,)).fetchone()
            if not row:
                raise HTTPException(404)
            user_rules = rules_edit.parse_rules(rules_edit.load(cfg.core.rules_path))
            existing = rules_edit.first_match(user_rules, row)
            pattern = data.suggest_pattern(payee_source(row))
            current = None
            if existing:
                section, i = existing.split(":")
                entry = rules_edit.load(cfg.core.rules_path)[section][int(i)]
                current = {"id": existing, "name": entry.get("name"), "patterns": entry["patterns"],
                           "category": entry["category"]}
            return {"pattern": pattern, "existing": current, "preview": rules_edit.preview(conn, pattern),
                    "named": row["counterparty_type"] == "merchant"}

    @app.get("/api/rules/preview")
    def rules_preview(pattern: str, dev: dict = Depends(device)):
        if len(pattern.strip()) < 3:
            raise HTTPException(400, "At least 3 characters.")
        with ro() as conn:
            return rules_edit.preview(conn, pattern)

    @app.post("/api/transactions/{tx_id}/category")
    def recategorize(tx_id: int, body: Recategorize, dev: dict = Depends(device)):
        _check_category(body.category, body.subcategory)
        with ro() as conn:
            row = conn.execute(
                """SELECT t.*, c.merchant, c.counterparty_type, c.is_internal_transfer
                   FROM transactions_raw t JOIN transactions_clean c ON c.id = t.id WHERE t.id = ?""",
                (tx_id,)).fetchone()
        if not row:
            raise HTTPException(404)
        if row["is_internal_transfer"]:
            raise HTTPException(400, "Transfers between your own accounts are not spending and have no category.")
        if body.scope == "one":
            with write_lock, closing(connect(cfg.core.db_path)) as conn:
                conn.execute(
                    """INSERT INTO transaction_overrides(raw_id, category, subcategory, updated_at)
                       VALUES (?,?,?,datetime('now'))
                       ON CONFLICT(raw_id) DO UPDATE SET category=excluded.category,
                           subcategory=excluded.subcategory, updated_at=excluded.updated_at""",
                    (tx_id, body.category, body.subcategory))
            return {"scope": "one", "rebuilt": rebuild()}
        if body.scope != "payee":
            raise HTTPException(400, "scope must be 'payee' or 'one'")
        if row["amount_minor"] > 0:
            raise HTTPException(400, "Money in can only be recategorized one payment at a time.")
        user_rules = rules_edit.parse_rules(rules_edit.load(cfg.core.rules_path))
        rule_id = rules_edit.first_match(user_rules, row)
        chosen = (body.pattern or "").strip()
        if chosen and not chosen.startswith("re:"):
            chosen = chosen.lower()
        if rule_id and chosen:
            section, i = rule_id.split(":")
            if chosen not in rules_edit.load(cfg.core.rules_path)[section][int(i)]["patterns"]:
                rule_id = None   # a narrower match: a new rule, checked first, instead of changing the broad one
        try:
            if rule_id:
                # The payee already has one of your rules: change that rule rather than stacking another.
                current = rules_edit.load(cfg.core.rules_path)
                section, i = rule_id.split(":")
                entry = current[section][int(i)]
                result = rules_edit.update(cfg.core.rules_path, rule_id, rules_edit.etag(entry),
                                           patterns=entry["patterns"], category=body.category,
                                           subcategory=body.subcategory, name=entry.get("name"))
            else:
                pattern = chosen or data.suggest_pattern(payee_source(row))
                name = None
                if row["counterparty_type"] == "merchant":
                    # A narrower match on a known merchant ("google*cloud") gets its own name ("Google Cloud").
                    name = body.name or (rules_edit.rule_name(pattern) if chosen else row["merchant"])
                result = rules_edit.add(cfg.core.rules_path, patterns=[pattern],
                                        category=body.category, subcategory=body.subcategory, name=name)
        except ValueError as e:
            raise HTTPException(400, f"Could not make a rule for this payee ({e}); change this payment only.")
        with write_lock, closing(connect(cfg.core.db_path)) as conn:
            conn.execute("UPDATE transaction_overrides SET category=NULL, subcategory=NULL WHERE raw_id=?", (tx_id,))
        return {"scope": "payee", "rule": result, "rebuilt": rebuild()}

    def split_target(conn, tx_id: int):
        """The bank payment a row belongs to (a split part leads to the payment it was carved from)."""
        row = conn.execute(
            """SELECT t.id, t.amount_minor, t.currency, t.booking_date, c.is_internal_transfer, c.kind
               FROM transactions_clean c JOIN transactions_raw t ON t.id = c.raw_id WHERE c.id = ?""",
            (tx_id,)).fetchone()
        if not row:
            raise HTTPException(404)
        return row

    @app.get("/api/transactions/{tx_id}/split")
    def get_split(tx_id: int, dev: dict = Depends(device)):
        with ro() as conn:
            row = split_target(conn, tx_id)
            parts = [{"amount": p["amount_minor"] / 100, "category": p["category"], "subcategory": p["subcategory"],
                      "note": p["note"]}
                     for p in conn.execute("SELECT * FROM transaction_splits WHERE raw_id = ? ORDER BY position, id",
                                           (row["id"],))]
            rest = conn.execute("SELECT category, subcategory FROM transactions_clean WHERE id = ?", (row["id"],)).fetchone()
        return {"id": row["id"], "total": -row["amount_minor"] / 100, "currency": row["currency"],
                "booking_date": row["booking_date"], "parts": parts,
                "rest_category": rest["category"], "rest_subcategory": rest["subcategory"],
                "can_split": row["amount_minor"] < 0 and not row["is_internal_transfer"] and row["kind"] != "dependent"}

    @app.put("/api/transactions/{tx_id}/split")
    def put_split(tx_id: int, body: Split, dev: dict = Depends(device)):
        with ro() as conn:
            row = split_target(conn, tx_id)
        if row["amount_minor"] >= 0 or row["is_internal_transfer"] or row["kind"] == "dependent":
            raise HTTPException(400, "Only money out can be split, and not transfers between your own accounts.")
        if len(body.parts) > 20:
            raise HTTPException(400, "At most 20 parts.")
        parts = []
        for p in body.parts:
            _check_category(p.category, p.subcategory)
            minor = round(p.amount * 100)
            if minor <= 0:
                raise HTTPException(400, "Each part needs an amount above zero.")
            note = (p.note or "").strip()[:200] or None
            parts.append((minor, p.category, p.subcategory, note))
        if sum(m for m, *_ in parts) > -row["amount_minor"]:
            raise HTTPException(400, "The parts add up to more than the payment.")
        with write_lock, closing(connect(cfg.core.db_path)) as conn, transaction(conn):
            conn.execute("DELETE FROM transaction_splits WHERE raw_id = ?", (row["id"],))
            conn.executemany(
                """INSERT INTO transaction_splits(raw_id, position, amount_minor, category, subcategory, note, updated_at)
                   VALUES (?,?,?,?,?,?,datetime('now'))""",
                [(row["id"], i, *p) for i, p in enumerate(parts)])
        return {"id": row["id"], "parts": len(parts), "rebuilt": rebuild()}

    # --- trips: what a stretch of days away cost -------------------------------------

    def trip_list(conn) -> dict:
        g = groups_of(conn)
        return {"trips": trips.summaries(conn, groups=g["category_groups"]), **g}

    @app.get("/api/trips")
    def get_trips(dev: dict = Depends(device)):
        with ro() as conn:
            return trip_list(conn)

    @app.post("/api/trips")
    def add_trip(body: Trip, dev: dict = Depends(device)):
        name, start, end = _check_trip(body)
        with write_lock, closing(connect(cfg.core.db_path)) as conn, transaction(conn):
            if conn.execute("SELECT count(*) FROM trips").fetchone()[0] >= 500:
                raise HTTPException(400, "Too many trips.")
            trip_id = conn.execute("INSERT INTO trips(name, start_date, end_date, created_at) VALUES (?,?,?,?)",
                                   (name, start, end, utcnow())).lastrowid
        with ro() as conn:
            return {"id": trip_id, **trip_list(conn)}

    @app.put("/api/trips/{trip_id}")
    def edit_trip(trip_id: int, body: Trip, dev: dict = Depends(device)):
        name, start, end = _check_trip(body)
        with write_lock, closing(connect(cfg.core.db_path)) as conn, transaction(conn):
            if not conn.execute("UPDATE trips SET name=?, start_date=?, end_date=? WHERE id=?",
                                (name, start, end, trip_id)).rowcount:
                raise HTTPException(404)
        with ro() as conn:
            return trip_list(conn)

    @app.delete("/api/trips/{trip_id}")
    def delete_trip(trip_id: int, dev: dict = Depends(device)):
        with write_lock, closing(connect(cfg.core.db_path)) as conn, transaction(conn):
            conn.execute("DELETE FROM trip_payments WHERE trip_id=?", (trip_id,))
            if not conn.execute("DELETE FROM trips WHERE id=?", (trip_id,)).rowcount:
                raise HTTPException(404)
        with ro() as conn:
            return trip_list(conn)

    @app.put("/api/trips/{trip_id}/payments/{clean_id}")
    def set_trip_payment(trip_id: int, clean_id: int, body: TripPayment, dev: dict = Depends(device)):
        with write_lock, closing(connect(cfg.core.db_path)) as conn, transaction(conn):
            if not conn.execute("SELECT 1 FROM trips WHERE id=?", (trip_id,)).fetchone():
                raise HTTPException(404)
            if not conn.execute("SELECT 1 FROM transactions_clean WHERE id=?", (clean_id,)).fetchone():
                raise HTTPException(404)
            if body.included is None:
                conn.execute("DELETE FROM trip_payments WHERE trip_id=? AND clean_id=?", (trip_id, clean_id))
            else:
                conn.execute("""INSERT INTO trip_payments(trip_id, clean_id, included) VALUES (?,?,?)
                                ON CONFLICT(trip_id, clean_id) DO UPDATE SET included=excluded.included""",
                             (trip_id, clean_id, int(body.included)))
        with ro() as conn:
            return {"trips": trips.labels(conn).get(clean_id, [])}

    @app.post("/api/transactions/{tx_id}/one_off")
    def set_one_off(tx_id: int, body: OneOff, dev: dict = Depends(device)):
        with write_lock, closing(connect(cfg.core.db_path)) as conn:
            if not conn.execute("SELECT 1 FROM transactions_raw WHERE id=?", (tx_id,)).fetchone():
                raise HTTPException(404)
            conn.execute(
                """INSERT INTO transaction_overrides(raw_id, one_off, updated_at) VALUES (?,?,datetime('now'))
                   ON CONFLICT(raw_id) DO UPDATE SET one_off=excluded.one_off, updated_at=excluded.updated_at""",
                (tx_id, None if body.value is None else int(body.value)))
        return {"rebuilt": rebuild()}

    @app.delete("/api/transactions/{tx_id}/category")
    def reset_category(tx_id: int, dev: dict = Depends(device)):
        with write_lock, closing(connect(cfg.core.db_path)) as conn:
            conn.execute("UPDATE transaction_overrides SET category=NULL, subcategory=NULL WHERE raw_id=?", (tx_id,))
        return {"rebuilt": rebuild()}

    @app.post("/api/sync")
    def sync_now(dev: dict = Depends(device)):
        if not cfg.core.app_id:
            raise HTTPException(400, "Enable Banking is not configured.")
        with write_lock, closing(connect(cfg.core.db_path)) as conn, \
                EnableBanking(cfg.core.app_id, cfg.core.key_path) as eb:
            sync.expire_consents(conn)
            result = sync.sync_all(conn, eb)
        rebuilt = rebuild()
        try:
            with ro() as conn:
                alerts.run(conn)
        except Exception:   # an alert problem must never break a sync
            pass
        return {"accounts": [a.__dict__ for a in result.accounts], "rebuilt": rebuilt}

    # --- bank linking ------------------------------------------------------------

    @app.get("/api/banks")
    def banks(dev: dict = Depends(device)):
        with EnableBanking(cfg.core.app_id, cfg.core.key_path) as eb:
            return {"banks": sorted(a["name"] for a in eb.aspsps(cfg.core.country))}

    @app.post("/api/link/start")
    def link_start(body: LinkStart, dev: dict = Depends(device)):
        if cfg.core.redirect_url != cfg.callback_url:
            raise HTTPException(400, f"Set BANKHUB_REDIRECT_URL={cfg.callback_url} and register it in the "
                                     "Enable Banking Control Panel first.")
        with EnableBanking(cfg.core.app_id, cfg.core.key_path) as eb:
            match = [a for a in eb.aspsps(cfg.core.country) if a["name"].lower() == body.bank.lower()]
            if not match:
                raise HTTPException(404, "Unknown bank.")
            state = str(uuid.uuid4())
            auth.add_pending_link(state, match[0]["name"], dev["id"])
            url, _, valid_until = eb.start_auth(match[0], cfg.core.country, cfg.callback_url, state=state)
        return {"url": url, "valid_until": valid_until.date().isoformat()}

    @app.get("/callback")
    def callback(request: Request, state: str = "", code: str = "", error: str = ""):
        back = cfg.base_url + "/#settings"
        dev = auth.device_for_token(request.cookies.get(COOKIE))
        pending = auth.take_pending_link(state) if state else None
        if not dev or not pending or pending["device_id"] != dev["id"]:
            return RedirectResponse(back + "?link=invalid", status_code=303)
        if error or not code:
            return RedirectResponse(back + "?link=cancelled", status_code=303)
        # Exchange the code now (it expires quickly); fetch the history in the background, so the phone
        # gets an answer at once instead of a blank screen while years of transactions download.
        with EnableBanking(cfg.core.app_id, cfg.core.key_path) as eb:
            session = eb.create_session(code)
        bank = pending["bank"]
        link_status.clear()
        link_status.update({"bank": bank, "state": "importing", "accounts": 0, "transactions": 0})

        def run_import():
            try:
                with write_lock, closing(connect(cfg.core.db_path)) as conn, \
                        EnableBanking(cfg.core.app_id, cfg.core.key_path) as eb2:
                    ids = sync.register_session(conn, session, cfg.core.country)
                    if not ids:
                        link_status.update(state="no-accounts")
                        return
                    for acc in conn.execute(f"SELECT * FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids):
                        r = sync.sync_account(conn, eb2, acc, backfill=True)
                        link_status["accounts"] += 1
                        link_status["transactions"] += r.fetched
                rebuild()
                link_status.update(state="ok")
            except Exception as e:   # shown to the owner; bank error bodies carry no account data
                link_status.update(state="error", error=str(e)[:200])

        threading.Thread(target=run_import, daemon=True).start()
        return RedirectResponse(back + "?link=importing", status_code=303)

    # Registered last: a catch-all would shadow /callback and anything after it.
    @app.get("/{name}")
    def shell_file(name: str):
        if name not in SHELL_FILES:
            raise HTTPException(404)
        media = "application/manifest+json" if name.endswith(".webmanifest") else None
        return FileResponse(STATIC / name, media_type=media, headers={"Cache-Control": "no-cache"})

    return app


def create_admin_app(cfg: WebConfig) -> FastAPI:
    """Invites and devices over HTTP, for an external admin console. Every request needs the
    X-Admin-Token header; with ADMIN_TOKEN unset, everything is refused."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    _secure(app)
    auth = AuthStore(cfg.core.data_dir / "web.db")

    @app.middleware("http")
    async def admin_only(request: Request, call_next):
        given = request.headers.get("x-admin-token", "")
        if not cfg.admin_token or not hmac.compare_digest(given.encode(), cfg.admin_token.encode()):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        return await call_next(request)

    class Label(BaseModel):
        label: str = ""

    class Revoked(BaseModel):
        revoked: bool = True

    @app.get("/api/admin/invites")
    def invites():
        return {"invites": auth.list_invites(cfg.base_url)}

    @app.post("/api/admin/invites")
    def create_invite(body: Label):
        return auth.create_invite(body.label.strip()[:60], cfg.base_url)

    @app.post("/api/admin/invites/{invite_id}/revoke")
    def revoke_invite(invite_id: int):
        if not auth.revoke_invite(invite_id):
            raise HTTPException(404)
        return {"ok": True}

    @app.get("/api/admin/devices")
    def devices():
        return {"devices": auth.list_devices()}

    @app.post("/api/admin/devices/{device_id}/revoke")
    def revoke_device(device_id: int, body: Revoked | None = None):
        if not auth.set_device_revoked(device_id, True if body is None else body.revoked):
            raise HTTPException(404)
        return {"ok": True}

    @app.post("/api/admin/devices/{device_id}/label")
    def label_device(device_id: int, body: Label):
        if not auth.set_device_label(device_id, body.label.strip()[:60]):
            raise HTTPException(404)
        return {"ok": True}

    @app.delete("/api/admin/devices/{device_id}")
    def delete_device(device_id: int):
        if not auth.delete_device(device_id):
            raise HTTPException(404)
        return {"ok": True}

    return app


def serve() -> None:
    cfg = dataclasses.replace(load_web_config(), background=True)

    async def main():
        servers = [uvicorn.Server(uvicorn.Config(create_app(cfg), host=cfg.bind, port=cfg.port,
                                                 proxy_headers=False, access_log=False, log_level="warning"))]
        if cfg.admin_token:   # the admin API exists only for an external console that has the token
            servers.append(uvicorn.Server(uvicorn.Config(create_admin_app(cfg), host=cfg.bind, port=cfg.admin_port,
                                                         proxy_headers=False, access_log=False, log_level="warning")))
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(main())
