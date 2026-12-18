from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bankhub import ledger, sync
from bankhub.config import Config
from bankhub.web.auth import AuthStore, normalize_code
from bankhub.web import rules_edit
from bankhub.web.data import suggest_pattern
from bankhub.web.server import WebConfig, create_admin_app, create_app

from conftest import session, store, tx

TOKEN = "a" * 64


@pytest.fixture
def cfg(tmp_path: Path, conn, rules):
    sync.register_session(conn, session("Revolut", [("rev-ron", "RON", "CACC")]))
    store(conn, "rev-ron", [tx("45.20", date.today().strftime("%Y-%m-02"), name="Lidl"),
                            tx("200", date.today().strftime("%Y-%m-03"), name="Jane Example",
                               iban="RO49AAAA1B31007593840000")])
    ledger.rebuild(conn, rules)
    core = Config(data_dir=tmp_path, app_id=None, key_path=tmp_path / "none.pem",
                  redirect_url="https://enablebanking.com/", country="RO")
    return WebConfig(core=core, admin_token=TOKEN, base_url="http://testserver", cookie_path="/",
                     port=0, admin_port=0)


def test_admin_requires_token_and_fails_closed(cfg):
    admin = TestClient(create_admin_app(cfg))
    assert admin.get("/api/admin/invites").status_code == 403
    assert admin.get("/api/admin/invites", headers={"X-Admin-Token": "b" * 64}).status_code == 403
    cfg.admin_token = None
    assert TestClient(create_admin_app(cfg)).get("/api/admin/invites",
                                                 headers={"X-Admin-Token": ""}).status_code == 403


def test_invite_registers_exactly_one_device(cfg):
    admin = TestClient(create_admin_app(cfg), headers={"X-Admin-Token": TOKEN})
    inv = admin.post("/api/admin/invites", json={"label": "Phone"}).json()
    assert inv["url"].endswith("/#invite=" + inv["code"])     # code in the fragment, not the path
    app = TestClient(create_app(cfg))
    assert app.get("/api/overview").status_code == 401
    r = app.post("/api/invites/redeem", json={"code": inv["code"].lower().replace("-", " ")})
    assert r.status_code == 200
    assert app.get("/api/overview").status_code == 200
    assert TestClient(create_app(cfg)).post("/api/invites/redeem", json={"code": inv["code"]}).status_code == 400
    devices = admin.get("/api/admin/devices").json()["devices"]
    assert [d["label"] for d in devices] == ["Phone"]
    admin.post(f"/api/admin/devices/{devices[0]['id']}/revoke", json={"revoked": True})
    assert app.get("/api/overview").status_code == 401


def test_revoked_invite_is_refused(cfg):
    admin = TestClient(create_admin_app(cfg), headers={"X-Admin-Token": TOKEN})
    inv = admin.post("/api/admin/invites", json={"label": "x"}).json()
    admin.post(f"/api/admin/invites/{inv['id']}/revoke")
    assert TestClient(create_app(cfg)).post("/api/invites/redeem", json={"code": inv["code"]}).status_code == 400
    assert admin.get("/api/admin/invites").json()["invites"][0]["revoked"] is True


def _device(cfg) -> TestClient:
    admin = TestClient(create_admin_app(cfg), headers={"X-Admin-Token": TOKEN})
    code = admin.post("/api/admin/invites", json={"label": "t"}).json()["code"]
    app = TestClient(create_app(cfg))
    app.post("/api/invites/redeem", json={"code": code})
    return app


def test_writes_need_the_custom_header(cfg):
    app = _device(cfg)
    body = {"pattern": "obscure shop", "category": "groceries"}
    assert app.post("/api/inbox/rule", json=body).status_code == 403
    assert app.post("/api/inbox/rule", json=body, headers={"X-Bankhub": "1"}).status_code == 200
    assert "obscure shop" in cfg.core.rules_path.read_text()


def test_owner_ui_shows_names_but_security_headers_are_set(cfg):
    app = _device(cfg)
    r = app.get("/api/transactions")
    assert "Jane Example" in r.text            # the owner sees their own data
    assert r.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in app.get("/").headers["content-security-policy"]


def test_callback_rejects_unknown_state(cfg):
    app = _device(cfg)
    r = app.get("/callback?state=forged&code=x", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("link=invalid")


def test_shell_only_serves_known_files(cfg):
    app = TestClient(create_app(cfg))
    assert app.get("/app.js").status_code == 200
    assert app.get("/auth.py").status_code == 404
    assert app.get("/sw.js").text.count("__BUILD_VERSION__") == 0


def test_suggested_patterns_are_substrings():
    for raw in ["Ep*example.ro", "Ntp*bookshop", "Corner Steel C2"]:
        assert suggest_pattern(raw) in raw.lower()


def test_user_rule_file_is_private(tmp_path):
    p = tmp_path / "categories.yaml"
    rules_edit.add(p, patterns=["corner shop"], category="groceries", subcategory=None, name=None)
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    assert normalize_code("abcd efgh-ijkl") == "ABCD-EFGH-IJKL"


def _ids(app):
    return {t["payee"]: t for t in app.get("/api/transactions").json()["transactions"]}


H = {"X-Bankhub": "1"}


def test_recategorize_payee_edits_one_rule_without_duplicates(cfg):
    app = _device(cfg)
    lidl = _ids(app)["Lidl"]
    r = app.post(f"/api/transactions/{lidl['id']}/category", json={"scope": "payee", "category": "household"}, headers=H)
    assert r.status_code == 200
    assert _ids(app)["Lidl"]["category"] == "household"
    # A second change for the same payee updates the same rule.
    app.post(f"/api/transactions/{lidl['id']}/category", json={"scope": "payee", "category": "groceries",
                                                               "subcategory": "discount"}, headers=H)
    rules = app.get("/api/rules").json()["rules"]
    assert len(rules) == 1 and rules[0]["name"] == "Lidl" and rules[0]["subcategory"] == "discount"
    assert rules[0]["matches"] == 1


def test_person_rule_stays_unnamed(cfg):
    app = _device(cfg)
    jane = _ids(app)["Jane Example"]
    app.post(f"/api/transactions/{jane['id']}/category", json={"scope": "payee", "category": "rent"}, headers=H)
    rule = app.get("/api/rules").json()["rules"][0]
    assert rule["named"] is False and rule["name"] is None
    import sqlite3
    c = sqlite3.connect(cfg.core.db_path)
    assert c.execute("SELECT merchant, category FROM transactions_clean WHERE id=?", (jane["id"],)).fetchone() \
        == ("unnamed_payee", "rent")


def test_one_payment_override_and_undo(cfg):
    app = _device(cfg)
    lidl = _ids(app)["Lidl"]
    app.post(f"/api/transactions/{lidl['id']}/category", json={"scope": "one", "category": "gifts"}, headers=H)
    t = _ids(app)["Lidl"]
    assert t["category"] == "gifts" and t["overridden"] == 1
    assert app.get("/api/rules").json()["rules"] == []
    app.delete(f"/api/transactions/{lidl['id']}/category", headers=H)
    assert _ids(app)["Lidl"]["category"] == "groceries"


def test_rule_edit_rename_delete_and_stale_etag(cfg):
    app = _device(cfg)
    app.post("/api/inbox/rule", json={"pattern": "jane example", "category": "rent"}, headers=H)
    rule = app.get("/api/rules").json()["rules"][0]
    body = {"etag": rule["etag"], "patterns": ["jane example"], "category": "housing", "subcategory": "rent"}
    assert app.put(f"/api/rules/{rule['id']}", json=body, headers=H).status_code == 200
    assert app.put(f"/api/rules/{rule['id']}", json=body, headers=H).status_code == 409   # stale etag
    fresh = app.get("/api/rules").json()["rules"][0]
    assert (fresh["category"], fresh["subcategory"]) == ("housing", "rent")
    assert app.delete(f"/api/rules/{fresh['id']}?etag={fresh['etag']}", headers=H).status_code == 200
    assert app.get("/api/rules").json()["rules"] == []
    assert app.put("/api/rules/merchants:0", json=body, headers=H).status_code == 409
    assert app.post("/api/inbox/rule", json={"pattern": "x", "category": "Bad Cat"}, headers=H).status_code == 400


def test_amount_search():
    from bankhub.web.data import amount_filter
    assert amount_filter("38.68") == ("abs(abs(c.amount) - ?) < 0.005", [38.68])
    assert amount_filter("38,68 lei")[1] == [38.68]
    assert amount_filter("38") == ("abs(c.amount) >= ? AND abs(c.amount) < ?", [38.0, 39.0])
    assert amount_filter(">500") == ("abs(c.amount) > ?", [500.0])
    assert amount_filter("200-100")[1] == [100.0, 200.0]
    assert amount_filter("Lidl") is None and amount_filter("5 to go") is None


def test_search_by_name_and_amount(cfg):
    app = _device(cfg)
    names = lambda q: [t["payee"] for t in app.get("/api/transactions", params={"q": q}).json()["transactions"]]
    assert names("lidl") == ["Lidl"]
    assert names("45.20") == ["Lidl"]
    assert names(">100") == ["Jane Example"]


def test_trend_is_fixed_while_the_selected_month_moves(cfg):
    app = _device(cfg)
    this = date.today().strftime("%Y-%m")
    a = app.get("/api/overview", params={"month": this}).json()["trend"]
    prev_month = (date.today().replace(day=1) - __import__("datetime").timedelta(days=1)).strftime("%Y-%m")
    b = app.get("/api/overview", params={"month": prev_month}).json()["trend"]
    assert [t["month"] for t in a] == [t["month"] for t in b]
    assert a[-1]["month"] == this and a[-1]["partial"] is True


def test_rename_account_shows_in_app_not_to_agents(cfg):
    app = _device(cfg)
    import sqlite3 as _sq
    _c = _sq.connect(cfg.core.db_path)
    _c.execute("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
               " SELECT id, '2026-01-01', 'ITAV', 1000, 'RON' FROM accounts")
    _c.commit()
    assert app.post("/api/accounts/revolut_ron/name", json={"name": "Everyday"}, headers=H).status_code == 200
    accounts = app.get("/api/accounts").json()["balances"]["accounts"]
    assert any(a["name"] == "Everyday" and a["alias"] == "revolut_ron" for a in accounts)
    assert _ids(app)["Lidl"]["account_name"] == "Everyday"
    import sqlite3
    clean = sqlite3.connect(cfg.core.db_path).execute("SELECT DISTINCT account_alias FROM transactions_clean").fetchall()
    assert clean == [("revolut_ron",)]
    assert app.post("/api/accounts/nope/name", json={"name": "x"}, headers=H).status_code == 404


def test_app_start_applies_pending_migrations(tmp_path):
    """The app reads through read-only connections; starting it must bring the schema up to date."""
    import sqlite3 as _sq
    from bankhub.db import _migrations
    db = tmp_path / "bankhub.db"
    old = _sq.connect(db)
    for number, sql in _migrations():
        if number <= 5:
            old.executescript(sql)
    old.execute("PRAGMA user_version = 5")
    old.commit()
    old.close()
    core = Config(data_dir=tmp_path, app_id=None, key_path=tmp_path / "k.pem",
                  redirect_url="https://enablebanking.com/", country="RO")
    create_app(WebConfig(core=core, admin_token=TOKEN, base_url="http://testserver", cookie_path="/", port=0, admin_port=0))
    new = _sq.connect(db)
    cols = [r[1] for r in new.execute("PRAGMA table_info(accounts)")]
    assert {"display_name", "group_id", "source", "backfill_until"} <= set(cols)
    tables = {r[0] for r in new.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"account_groups", "card_statements", "card_plans", "statement_formats", "transaction_splits", "card_repayments", "trips", "trip_payments"} <= tables
    assert "raw_id" in [r[1] for r in new.execute("PRAGMA table_info(transactions_clean)")]


def test_suggestions_keep_the_product():
    cases = {"Google*cloud Vcpv4x": "google*cloud", "Google Cloud V3nlhx": "google cloud",
             "Google *google Play Ap": "google *google play", "Google Google*one 01m": "google google*one",
             "Ep*example.ro": "example.ro", "Netflix*ab12": "netflix"}
    for raw, want in cases.items():
        assert suggest_pattern(raw) == want and want in raw.lower()
    assert rules_edit.rule_name("google *google play") == "Google Play"


def test_a_narrower_match_makes_its_own_rule_ahead_of_a_broad_one(cfg, conn, rules):
    store(conn, "rev-ron", [tx("120", date.today().strftime("%Y-%m-04"), name="Google*cloud Ab12cd"),
                            tx("30", date.today().strftime("%Y-%m-05"), name="Google Play Apps")])
    ledger.rebuild(conn, rules)
    app = _device(cfg)
    rules_edit.add(cfg.core.rules_path, patterns=["google"], category="subscriptions", subcategory=None, name="Google")
    cloud = next(t for t in app.get("/api/transactions").json()["transactions"] if "cloud" in (t["description"] or "").lower())
    info = app.get(f"/api/transactions/{cloud['id']}/payee_rule").json()
    assert info["pattern"] == "google*cloud" and info["existing"]["patterns"] == ["google"]
    assert info["preview"]["count"] == 1
    assert app.get("/api/rules/preview", params={"pattern": "google"}).json()["count"] == 2
    r = app.post(f"/api/transactions/{cloud['id']}/category", headers=H,
                 json={"scope": "payee", "category": "dev", "pattern": "google*cloud"})
    assert r.status_code == 200 and r.json()["rule"]["name"] == "Google Cloud"
    cats = {t["description"]: t["category"] for t in app.get("/api/transactions").json()["transactions"]}
    assert cats["Google*cloud Ab12cd"] == "dev" and cats["Google Play Apps"] == "subscriptions"
    names = [r["name"] for r in app.get("/api/rules").json()["rules"]]
    assert "Google Cloud" in names and "Google" in names              # the broad rule is untouched


def test_groups_create_edit_and_remove(cfg):
    app = _device(cfg)
    body = {"name": "Alex", "behaviour": "supported", "category": "kids", "subcategory": "allowance",
            "accounts": ["revolut_ron"]}
    r = app.post("/api/groups", json=body, headers=H)
    assert r.status_code == 200
    gid = r.json()["id"]
    d = app.get("/api/accounts").json()
    assert d["groups"][0]["name"] == "Alex" and d["groups"][0]["accounts"] == ["revolut_ron"]
    assert {t["kind"] for t in app.get("/api/transactions").json()["transactions"]} == {"dependent"}
    assert app.post("/api/groups", json=body, headers=H).status_code == 400            # same name
    assert app.post("/api/groups", json={**body, "name": "B", "behaviour": "shared"}, headers=H).status_code == 400
    assert app.post(f"/api/groups/{gid}", json={**body, "category": "Not Valid"}, headers=H).status_code == 400
    assert app.delete(f"/api/groups/{gid}").status_code == 403                          # needs the custom header
    assert app.delete(f"/api/groups/{gid}", headers=H).status_code == 200
    assert app.get("/api/accounts").json()["groups"] == []
    assert "dependent" not in {t["kind"] for t in app.get("/api/transactions").json()["transactions"]}


def test_activity_filters_by_account(cfg):
    app = _device(cfg)
    rows = app.get("/api/transactions", params={"account": "revolut_ron"}).json()
    assert rows["total"] == 2 and {t["account_alias"] for t in rows["transactions"]} == {"revolut_ron"}
    assert app.get("/api/transactions", params={"account": "nope"}).json()["total"] == 0


def test_group_payee_names_round_trip(cfg):
    app = _device(cfg)
    body = {"name": "Partner", "behaviour": "supported", "category": "family", "subcategory": "household",
            "accounts": [], "payees": ["Jane  Example", ""], "ignored": []}
    assert app.post("/api/groups", json=body, headers=H).status_code == 200
    g = app.get("/api/accounts").json()["groups"][0]
    assert g["payees"] == ["Jane Example"]
    assert [f["name"] for f in g["found"]] == ["Jane Example"]            # her transfer now counts for the group
    assert _ids(app)["Jane Example"]["category"] == "family"


def test_statement_upload_shows_a_card_and_refuses_junk(cfg, monkeypatch):
    from bankhub import statements
    from statement_fixture import statement
    real = statements.statement_text
    monkeypatch.setattr(statements, "statement_text", lambda data: statement("RO00TEST0000000000000001")
                        if data.startswith(b"%PDF-") else real(data))
    app = _device(cfg)
    junk = app.post("/api/statements", content=b"hello", headers={**H, "Content-Type": "application/pdf"})
    assert junk.status_code == 400 and "does not look like a statement" in junk.json()["detail"]
    r = app.post("/api/statements", content=b"%PDF-1.4 fake", headers={**H, "Content-Type": "application/pdf"})
    assert r.status_code == 200 and r.json()["new"] == 7 and r.json()["warnings"] == []
    assert app.post("/api/statements", content=b"%PDF-1.4 fake", headers={"Content-Type": "application/pdf"}).status_code == 403
    d = app.get("/api/accounts").json()
    card = d["cards"][0]
    assert (card["owed_ron"], card["limit_ron"], card["due_date"], len(card["plans"])) == (9849.84, 10000.0, "2026-11-19", 2)
    assert d["balances"]["card_owed_ron"] == 9849.84
    assert d["health"]["statements"][0]["period_end"] == "2026-10-25"


def test_csv_preview_and_import_remember_the_mapping(cfg):
    app = _device(cfg)
    csv = "Date,Description,Debit,Credit\n2026-10-01,Coffee,3.50,\n2026-10-02,Salary,,2000.00\n2026-10-03,Rent,800.00,\n"
    pre = app.post("/api/statements/csv/preview", json={"account": "revolut_ron", "csv": csv}, headers=H).json()
    assert pre["guess"]["debit"] == 2 and pre["guess"]["credit"] == 3 and pre["saved"] is None
    assert app.post("/api/statements/csv/preview", json={"account": "nope", "csv": csv}, headers=H).status_code == 404
    r = app.post("/api/statements/csv", json={"account": "revolut_ron", "csv": csv, "mapping": pre["guess"]}, headers=H)
    assert r.status_code == 200 and r.json()["new"] == 3 and r.json()["account"]
    again = app.post("/api/statements/csv", json={"account": "revolut_ron", "csv": csv, "mapping": pre["guess"]}, headers=H).json()
    assert again["new"] == 0 and again["already_had"] == 3
    assert app.post("/api/statements/csv/preview", json={"account": "revolut_ron", "csv": csv}, headers=H).json()["saved"]["debit"] == 2
    bad = app.post("/api/statements/csv", json={"account": "revolut_ron", "csv": csv, "mapping": {**pre["guess"], "date": None}}, headers=H)
    assert bad.status_code == 400
    assert app.post("/api/statements/csv", json={"account": "revolut_ron", "csv": csv, "mapping": pre["guess"]}).status_code == 403


def test_exports_are_the_owners_data_and_need_a_device(cfg):
    import csv as _csv, io as _io, json as _json
    app = _device(cfg)
    r = app.get("/api/export.csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    rows = list(_csv.DictReader(_io.StringIO(r.text.lstrip("﻿"))))
    assert {row["payee"] for row in rows} >= {"Lidl", "Jane Example"} and rows[0]["account_alias"] == "revolut_ron"
    everything = _json.loads(app.get("/api/export.json").text)
    assert everything["format"] == "bankhub-export-1" and len(everything["transactions"]) == len(rows)
    assert not any(k in everything for k in ("devices", "tokens", "consents"))
    fresh = TestClient(create_app(cfg))
    assert fresh.get("/api/export.csv").status_code == 401 and fresh.get("/api/export.json").status_code == 401


def test_week_summary_and_its_settings_through_the_api(cfg):
    app = _device(cfg)
    w = app.get("/api/week").json()
    assert set(w["summary"]) >= {"start", "end", "spent_ron", "usual_ron", "worth_a_look", "coming_up", "month"}
    st = app.post("/api/alerts/settings", json={"weekly_day": 4, "weekly_hour": 18, "card_due": False}, headers=H).json()
    assert (st["weekly_day"], st["weekly_hour"], st["card_due"]) == (4, 18, False)


def test_problems_name_a_silent_bank_old_backups_and_an_old_card_statement(cfg):
    from datetime import datetime, timezone
    from bankhub.web.data import problems
    now = datetime(2026, 11, 22, 12, tzinfo=timezone.utc)
    h = {"accounts": [{"institution": "BRD", "last_ok": "2026-11-19T06:00:00+00:00"},
                      {"institution": "BRD", "last_ok": "2026-11-18T06:00:00+00:00"},
                      {"institution": "ING", "last_ok": "2026-11-22T06:00:00+00:00"}],
         "backup_local": "2026-11-17T03:00:00+00:00",
         "statements": [{"name": "Card", "period_end": "2026-09-25"}, {"name": "Other card", "period_end": "2026-10-25"}]}
    assert problems(h, now) == ["BRD has not synced since 2026-11-19", "The last backup is from 2026-11-17",
                                "Card: the latest statement ended 2026-09-25"]
    app = _device(cfg)
    assert isinstance(app.get("/api/status").json()["problems"], list)
    d = app.get("/api/accounts").json()
    assert d["version"] and "problems" in d


def test_assistant_settings_switch_pair_and_disconnect(cfg):
    from bankhub import mcp_auth
    app = _device(cfg)
    assert app.get("/api/assistant").json()["url"] is None           # not set up: the card says so
    cfg.mcp_url = "https://ai.example.org"
    app = _device(cfg)
    st = app.get("/api/assistant").json()
    assert st == {"enabled": False, "url": "https://ai.example.org/mcp", "clients": [], "calls": []}
    assert app.post("/api/assistant/pairing", headers=H).status_code == 409
    assert app.post("/api/assistant", json={"enabled": True}).status_code == 403     # the header is required
    assert app.post("/api/assistant", json={"enabled": True}, headers=H).json()["enabled"] is True
    code = app.post("/api/assistant/pairing", headers=H).json()["code"]
    assert len(code) == 9 and code[4] == "-"
    # A client registered by the endpoint shows up here, and can be disconnected.
    store = mcp_auth.Store(cfg.core.data_dir / "web.db")
    with store._conn() as c:
        c.execute("INSERT INTO mcp_clients(client_id, info, created_at) VALUES ('c1', '{\"client_name\": \"Claude\"}', 1)")
    store.log("c1", "get_net_worth")
    st = app.get("/api/assistant").json()
    assert st["clients"][0]["name"] == "Claude" and st["calls"][0]["tool"] == "get_net_worth"
    assert app.post("/api/assistant/clients/c1/disconnect", headers=H).json()["clients"] == []
    assert app.post("/api/assistant/clients/c1/disconnect", headers=H).status_code == 404


def test_pending_payments_count_in_the_month_and_are_shown_apart(cfg, conn, rules):
    today = date.today()
    store(conn, "rev-ron", [tx("30", today.strftime("%Y-%m-04"), name="Lidl", status="PDNG")])
    ledger.rebuild(conn, rules)
    d = _device(cfg).get(f"/api/overview?month={today:%Y-%m}").json()
    assert d["pending_ron"] == 30.0
    assert d["spent_ron"] == 275.2       # 45.20 and 200 booked, plus 30 pending


def test_blocked_payments_can_be_hidden_everywhere_from_settings(cfg, conn, rules):
    today = date.today()
    store(conn, "rev-ron", [tx("30", today.strftime("%Y-%m-04"), name="Lidl", status="PDNG")])
    ledger.rebuild(conn, rules)
    app = _device(cfg)
    month = f"/api/overview?month={today:%Y-%m}"
    assert app.get(month).json()["pending_ron"] == 30.0 and app.get("/api/transactions").json()["total"] == 3
    assert app.post("/api/alerts/settings", json={"show_pending": False}, headers=H).json()["show_pending"] is False
    d = app.get(month).json()
    assert (d["pending_ron"], d["spent_ron"], d["pending_shown"]) == (0, 245.2, False)
    assert app.get("/api/transactions").json()["total"] == 2
    # The setting is kept: a restarted app starts with it.
    assert _device(cfg).get(month).json()["pending_shown"] is False
    app.post("/api/alerts/settings", json={"show_pending": True}, headers=H)
    assert app.get(month).json()["spent_ron"] == 275.2


def test_months_can_run_from_payday_to_payday(cfg, conn, rules):
    today = date.today()
    first = today.replace(day=1)
    payday = first.replace(day=2)                     # a salary early in this calendar month
    store(conn, "rev-ron", [tx("5000", payday.isoformat(), debit=False, name="Employer SA")])
    ledger.rebuild(conn, rules)
    conn.execute("UPDATE transactions_clean SET kind = 'income', subcategory = 'salary' WHERE amount_ron = 5000")
    conn.commit()
    app = _device(cfg)
    month = f"/api/overview?month={today:%Y-%m}"
    d = app.get(month).json()
    assert (d["period"]["start"], d["period"]["payday"], d["current_month"]) == (first.isoformat(), False, f"{today:%Y-%m}")
    assert app.post("/api/alerts/settings", json={"payday_months": True}, headers=H).json()["payday_months"] is True
    d = app.get("/api/overview").json()               # no month: the one in progress
    assert d["period"]["payday"] is True and d["period"]["start"] <= today.isoformat() <= d["period"]["end"]
    assert d["current_month"] == d["month"]
    # A payday on the 2nd starts the month of that calendar month, so Lidl on the 2nd is in it, not in the one before.
    lidl = app.get(f"/api/transactions?month={d['month']}&q=Lidl").json()
    assert lidl["total"] == (1 if today.day >= 2 else 0)
    app.post("/api/alerts/settings", json={"payday_months": False}, headers=H)
    assert app.get(month).json()["period"]["payday"] is False


def test_a_shop_gets_a_clean_name_and_a_person_none():
    from bankhub.web.data import looks_like_a_person, suggest_name
    assert suggest_name("Payu*example.ro") == "example.ro"
    assert suggest_name("CORNER SHOP NORD Bucuresti ROM") == "Corner Shop Nord"
    assert suggest_name("Drogerie 330") == "Drogerie"
    assert suggest_name("Bistro Exemplu Srl") == "Bistro Exemplu"
    assert suggest_name("LA PIAZZA ESEMPIO ITA Orig: 12.00 EUR Curs: 5.0000 RON/EUR") == "La Piazza Esempio"
    assert looks_like_a_person("Dl Example Person") and not looks_like_a_person("Bistro Exemplu Srl")


def test_sort_offers_a_name_for_shops_only(cfg, conn, rules):
    today = date.today()
    store(conn, "rev-ron", [tx("12", today.strftime("%Y-%m-05"), name="Zarvex Exemplu Srl"),
                            tx("30", today.strftime("%Y-%m-06"), name="Some Body", iban="RO49AAAA1B31007593840000")])
    ledger.rebuild(conn, rules)
    items = {i["example"]: i for i in _device(cfg).get("/api/inbox").json()["items"]}
    assert items["Zarvex Exemplu Srl"]["name"] == "Zarvex Exemplu"
    assert all(i["name"] is None for i in items.values() if i["bank_transfer"])


def test_split_a_payment_into_parts(cfg):
    app = _device(cfg)
    lidl = _ids(app)["Lidl"]
    body = {"parts": [{"amount": 20, "category": "home", "subcategory": "improvements", "note": "paint"},
                      {"amount": 15.2, "category": "education", "note": None}]}
    assert app.put(f"/api/transactions/{lidl['id']}/split", json=body, headers=H).status_code == 200
    rows = [t for t in app.get("/api/transactions").json()["transactions"] if t["raw_id"] == lidl["id"]]
    got = sorted((t["amount"], t["category"], t["note"], t["is_part"]) for t in rows)
    assert got == [(-20.0, "home", "paint", 1), (-15.2, "education", None, 1), (-10.0, "groceries", None, 0)]
    # A part opens the split of the payment it came from.
    part = next(t for t in rows if t["is_part"])
    split = app.get(f"/api/transactions/{part['id']}/split").json()
    assert split["id"] == lidl["id"] and split["total"] == 45.2 and len(split["parts"]) == 2
    # The notes are the owner's own: they never reach the redacted ledger the MCP server reads.
    from bankhub import db, ledger
    with db.connect_readonly(cfg.core.db_path) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(transactions_clean)")]
        assert "note" not in cols and set(cols) >= set(ledger.CLEAN_COLUMNS)
        assert conn.execute("SELECT round(sum(amount), 2) FROM transactions_clean WHERE raw_id = ?",
                            (lidl["id"],)).fetchone()[0] == -45.2       # nothing counted twice
    too_much = {"parts": [{"amount": 50, "category": "home"}]}
    assert app.put(f"/api/transactions/{lidl['id']}/split", json=too_much, headers=H).status_code == 400
    # Taking every part away gives the payment back whole.
    assert app.put(f"/api/transactions/{lidl['id']}/split", json={"parts": []}, headers=H).status_code == 200
    assert _ids(app)["Lidl"]["amount"] == -45.2 and _ids(app)["Lidl"]["parts"] == 0


def test_a_payment_split_whole_shows_only_its_parts(cfg):
    app = _device(cfg)
    lidl = _ids(app)["Lidl"]
    body = {"parts": [{"amount": 45.2, "category": "home"}]}
    app.put(f"/api/transactions/{lidl['id']}/split", json=body, headers=H)
    rows = [t for t in app.get("/api/transactions").json()["transactions"] if t["raw_id"] == lidl["id"]]
    assert [(t["amount"], t["category"], t["is_part"]) for t in rows] == [(-45.2, "home", 1)]


def test_categories_have_colour_groups_the_owner_can_change(cfg):
    app = _device(cfg)
    o = app.get("/api/overview").json()
    assert [g["id"] for g in o["colour_groups"]][:2] == ["home", "food"]
    assert o["category_groups"]["groceries"] == "food"
    r = app.put("/api/category_groups", json={"category": "groceries", "group": "home"}, headers=H)
    assert r.status_code == 200 and r.json()["category_groups"]["groceries"] == "home"
    assert "category_groups" in rules_edit.load(cfg.core.rules_path)
    # Back to the default leaves nothing behind in the owner's rules file.
    app.put("/api/category_groups", json={"category": "groceries", "group": "food"}, headers=H)
    assert "category_groups" not in rules_edit.load(cfg.core.rules_path)
    assert app.put("/api/category_groups", json={"category": "groceries", "group": "red"}, headers=H).status_code == 400
    assert app.get("/api/rules").json()["category_groups"]["groceries"] == "food"


def test_a_trip_holds_the_payments_in_its_dates_and_the_owner_can_change_them(cfg):
    app = _device(cfg)
    day = date.today().strftime("%Y-%m-")
    r = app.post("/api/trips", json={"name": "Mountain day", "start": day + "01", "end": day + "02"}, headers=H)
    assert r.status_code == 200
    trip = r.json()["trips"][0]
    # Money out in the dates counts; money in from a person does not.
    assert (trip["name"], trip["total_ron"], trip["payments"]) == ("Mountain day", 45.2, 1)
    assert trip["by_category"] == {"groceries": 45.2} and trip["by_group"] == {"food": 45.2}
    lidl = _ids(app)["Lidl"]
    assert lidl["trips"] == [{"id": trip["id"], "name": "Mountain day"}]
    assert [t["payee"] for t in app.get(f"/api/transactions?trip={trip['id']}").json()["transactions"]] == ["Lidl"]
    # Taken out by hand, then back to automatic.
    url = f"/api/trips/{trip['id']}/payments/{lidl['id']}"
    assert app.put(url, json={"included": False}, headers=H).json()["trips"] == []
    assert app.get("/api/trips").json()["trips"][0]["total_ron"] == 0
    assert app.put(url, json={"included": None}, headers=H).json()["trips"][0]["id"] == trip["id"]
    # Moved: a trip that does not cover the date takes a payment added by hand.
    later = app.post("/api/trips", json={"name": "Later", "start": "2099-01-01", "end": "2099-01-07"}, headers=H).json()["id"]
    app.put(f"/api/trips/{later}/payments/{lidl['id']}", json={"included": True}, headers=H)
    assert {t["name"] for t in _ids(app)["Lidl"]["trips"]} == {"Mountain day", "Later"}
    bad = {"name": "x", "start": day + "05", "end": day + "01"}
    assert app.post("/api/trips", json=bad, headers=H).status_code == 400
    assert app.put(f"/api/trips/{later}", json={"name": "Ski week", "start": "2099-01-01", "end": "2099-01-08"},
                   headers=H).status_code == 200
    assert app.delete(f"/api/trips/{later}", headers=H).status_code == 200
    assert [t["name"] for t in app.get("/api/trips").json()["trips"]] == ["Mountain day"]
    from bankhub import db
    with db.connect_readonly(cfg.core.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM trip_payments WHERE trip_id = ?", (later,)).fetchone()[0] == 0
    assert "Mountain day" in app.get("/api/export.csv").text


def test_month_shows_its_trips_and_in_the_month_in_progress_the_ones_to_come(cfg):
    from datetime import timedelta
    app = _device(cfg)
    today = date.today()
    soon = (today + timedelta(days=40)).isoformat()
    app.post("/api/trips", json={"name": "Ahead", "start": soon, "end": soon}, headers=H)
    app.post("/api/trips", json={"name": "Long ago", "start": "2020-01-01", "end": "2020-01-02"}, headers=H)
    now = app.get("/api/overview").json()
    assert [t["name"] for t in now["trips"]] == ["Ahead"] and now["trips_total"] == 2
    # A past month shows only its own.
    assert app.get("/api/overview?month=2020-01").json()["trips"][0]["name"] == "Long ago"
    assert "category_groups" in app.get("/api/trips").json()
