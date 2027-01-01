"""Detect money moving between my own accounts, so it is not counted as spending or income."""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from .fx import RateTable
from .rules import Rules

MAX_DAYS_APART = 3
AMOUNT_TOLERANCE = 0.02   # Revolut converts at its own rate and may charge a fee


@dataclass
class TransferResult:
    internal_ids: set[int]
    pairs: list[tuple[int, int, str, float]]   # debit_id, credit_id, method, confidence
    to_dependent: dict[int, int] = field(default_factory=dict)     # my payment -> group it went to
    from_dependent: dict[int, int] = field(default_factory=dict)   # my receipt -> group it came from
    dependent_accounts: dict[int, int] = field(default_factory=dict)   # account -> its group


def detect(conn: sqlite3.Connection, rules: Rules, rates: RateTable) -> TransferResult:
    rows = conn.execute(
        """SELECT t.id, t.account_id, a.institution, t.entry_reference, t.booking_date, t.amount_minor,
                  t.currency, t.counterparty_iban, t.counterparty_has_account, t.remittance, t.bank_code,
                  t.counterparty_name, t.status
           FROM transactions_raw t JOIN accounts a ON a.id = t.account_id
           WHERE t.status IN ('BOOK', 'PDNG')""").fetchall()
    # Pairing waits for settled payments; the one-sided rules below also read blocked ones, which count in
    # Month as soon as they arrive (a card top-up of Revolut is a move between own accounts while still blocked).
    everything, rows = rows, [r for r in rows if r["status"] == "BOOK"]
    own_ibans: set[str] = set()
    dep_ibans: dict[str, int] = {}
    dependent: dict[int, int] = {}
    for acc_id, ibans, group in conn.execute("SELECT id, own_ibans, group_id FROM accounts"):
        if group is not None:
            dependent[acc_id] = group
            dep_ibans.update({i: group for i in json.loads(ibans or "[]")})
        else:
            own_ibans.update(json.loads(ibans or "[]"))
    rejected = {(r[0], r[1]) for r in conn.execute("SELECT debit_id, credit_id FROM transfer_pairs WHERE confirmed=-1")}

    internal: set[int] = set()
    pairs: list[tuple[int, int, str, float]] = []

    # 1. Same entry reference on two of my accounts, opposite directions (Revolut pocket moves).
    by_ref: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in rows:
        if r["entry_reference"]:
            by_ref.setdefault((r["institution"], r["entry_reference"]), []).append(r)
    for group in by_ref.values():
        debits = [r for r in group if r["amount_minor"] < 0]
        credits = [r for r in group if r["amount_minor"] > 0]
        if len(debits) == 1 and len(credits) == 1 and debits[0]["account_id"] != credits[0]["account_id"]:
            pairs.append((debits[0]["id"], credits[0]["id"], "same_reference", 1.0))
            internal.update((debits[0]["id"], credits[0]["id"]))

    # 2. One-sided rules: the counterparty is one of my IBANs, or a known own-account description.
    for r in everything:
        code_rule = rules.match_bank_code(r["bank_code"], r["amount_minor"] < 0)
        if code_rule and code_rule.internal:
            internal.add(r["id"])
        elif r["counterparty_iban"] and r["counterparty_iban"].replace(" ", "") in own_ibans:
            internal.add(r["id"])
        elif not r["counterparty_has_account"] and any(
                rules.is_own_account_move(r["institution"], text) for text in (r["remittance"], r["counterparty_name"]) if text):
            internal.add(r["id"])

    # 3. Amount matching across institutions (e.g. ING -> Revolut top-up).
    # A payment the bank itself labels as interest, tax, a fee, cash or payroll is never a move between my accounts,
    # even when a credit of about the same size turns up elsewhere the next day.
    def named_by_bank(r) -> bool:
        rule = rules.match_bank_code(r["bank_code"], r["amount_minor"] < 0)
        return bool(rule and rule.category)

    candidates = [r for r in rows if r["id"] not in internal and not named_by_bank(r)]
    debits = [r for r in candidates if r["amount_minor"] < 0]
    credits = [r for r in candidates if r["amount_minor"] > 0]
    used: set[int] = set()
    for d in sorted(debits, key=lambda r: r["booking_date"]):
        d_ron = rates.to_ron(-d["amount_minor"] / 100, d["currency"], d["booking_date"])
        if d_ron is None:
            continue
        d_day = date.fromisoformat(d["booking_date"])
        best = None
        for c in credits:
            if c["id"] in used or c["institution"] == d["institution"] or (d["id"], c["id"]) in rejected:
                continue
            days = (date.fromisoformat(c["booking_date"]) - d_day).days
            if not 0 <= days <= MAX_DAYS_APART:
                continue
            c_ron = rates.to_ron(c["amount_minor"] / 100, c["currency"], c["booking_date"])
            if c_ron is None or abs(c_ron - d_ron) > AMOUNT_TOLERANCE * d_ron:
                continue
            score = days + abs(c_ron - d_ron) / d_ron
            if best is None or score < best[0]:
                best = (score, c)
        if best:
            c = best[1]
            used.add(c["id"])
            pairs.append((d["id"], c["id"], "amount_match", 0.7))
            internal.update((d["id"], c["id"]))

    chosen: dict[str, int] = {}
    ignored: set[tuple[str, int]] = set()
    for gid, payees, never in conn.execute("SELECT id, payees, ignored FROM account_groups"):
        chosen.update({_norm(n): gid for n in json.loads(payees or "[]")})
        ignored.update((_norm(n), gid) for n in json.loads(never or "[]"))
    to_dep, from_dep = _dependent_transfers(rows, pairs, internal, dependent, dep_ibans, rejected, chosen, ignored)

    # Manual decisions win.
    for debit_id, credit_id in conn.execute("SELECT debit_id, credit_id FROM transfer_pairs WHERE confirmed=1 AND method='manual'"):
        internal.update((debit_id, credit_id))
    for raw_id, flag in conn.execute("SELECT raw_id, is_internal_transfer FROM transaction_overrides"
                                     " WHERE is_internal_transfer IS NOT NULL"):
        (internal.add if flag else internal.discard)(raw_id)
    internal -= set(to_dep) | set(from_dep)
    return TransferResult(internal, pairs, to_dep, from_dep, dependent)


def _norm(name: str | None) -> str:
    return " ".join((name or "").lower().split())


def _dependent_transfers(rows, pairs, internal, dependent, dep_ibans, rejected, chosen=None, ignored=frozenset()):
    """Money between my accounts and a group's accounts (a child, a business...). Not own transfers:
    how they count depends on the group. Found by shared reference, the group account's IBAN, matching
    amounts, and then by the names seen in those. Returns {my transaction: group} for each direction."""
    to_dep: dict[int, int] = {}
    from_dep: dict[int, int] = {}
    chosen = chosen or {}
    if not dependent and not chosen:
        return to_dep, from_dep
    by_id = {r["id"]: r for r in rows}

    def mark(own_row, group):
        (to_dep if own_row["amount_minor"] < 0 else from_dep)[own_row["id"]] = group

    def found():
        return set(to_dep) | set(from_dep)

    for d_id, c_id, method, _ in list(pairs):
        d, c = by_id.get(d_id), by_id.get(c_id)
        if not d or not c:
            continue
        d_dep, c_dep = d["account_id"] in dependent, c["account_id"] in dependent
        if d_dep != c_dep:
            mark(c if d_dep else d, dependent[d["account_id"] if d_dep else c["account_id"]])
    for r in rows:
        iban = (r["counterparty_iban"] or "").replace(" ", "")
        if r["account_id"] not in dependent and iban in dep_ibans:
            mark(r, dep_ibans[iban])
    # Same amount, same currency, opposite directions, within two days (child accounts often have no IBAN).
    # A group's rows already paired (a move between its own pockets) are not candidates.
    paired = {i for d_id, c_id, _, _ in pairs for i in (d_id, c_id)}
    dep_rows = [r for r in rows if r["account_id"] in dependent and r["id"] not in paired]
    # Only transfers to a named person: a card payment of the same amount is chance, never the group.
    own_rows = [r for r in rows if r["account_id"] not in dependent and r["id"] not in found()
                and r["counterparty_has_account"] and r["counterparty_name"]]
    used: set[int] = set()
    hits = []
    for o in sorted(own_rows, key=lambda r: r["booking_date"]):
        o_day = date.fromisoformat(o["booking_date"])
        for k in dep_rows:
            if k["id"] in used or k["amount_minor"] != -o["amount_minor"] or k["currency"] != o["currency"]:
                continue
            pair = (o["id"], k["id"]) if o["amount_minor"] < 0 else (k["id"], o["id"])
            if pair in rejected or abs((date.fromisoformat(k["booking_date"]) - o_day).days) > 2:
                continue
            used.add(k["id"])
            hits.append((o, dependent[k["account_id"]], pair))
            break
    # A matching amount can still be chance (50 RON to someone else the day a child spent 50 RON), so it
    # only teaches a name: one that most transfers to it match, twice at least. The name then decides.
    total: dict[str, int] = {}
    for r in rows:
        if r["account_id"] not in dependent and r["counterparty_has_account"] and r["counterparty_name"]:
            total[_norm(r["counterparty_name"])] = total.get(_norm(r["counterparty_name"]), 0) + 1
    matched: dict[str, int] = {}
    for o, _, _ in hits:
        if o["counterparty_has_account"] and o["counterparty_name"]:
            matched[_norm(o["counterparty_name"])] = matched.get(_norm(o["counterparty_name"]), 0) + 1
    trusted = {n for n, m in matched.items() if m >= 2 and 2 * m >= total[n]}
    strong = found()
    for o, group, pair in hits:
        if _norm(o["counterparty_name"]) in trusted and (_norm(o["counterparty_name"]), group) not in ignored:
            pairs.append((*pair, "dependent", 0.8))
            mark(o, group)
    # Names from reliable matches (e.g. "To KID EXAMPLE") cover the rest.
    # The owner's own list for each group comes first.
    names: dict[str, int] = dict(chosen)
    for i in found():
        name = by_id[i]["counterparty_name"]
        if name and by_id[i]["counterparty_has_account"] and (i in strong or _norm(name) in trusted):
            group = to_dep.get(i) or from_dep.get(i)
            if (_norm(name), group) not in ignored:
                names.setdefault(_norm(name), group)
    for r in rows:
        if r["account_id"] not in dependent and r["id"] not in found() and r["counterparty_has_account"] \
                and _norm(r["counterparty_name"]) in names:
            mark(r, names[_norm(r["counterparty_name"])])
    # A name the owner took out of a group stays out, however it was found.
    for d in (to_dep, from_dep):
        for i in [i for i, g in d.items() if (_norm(by_id[i]["counterparty_name"]), g) in ignored]:
            del d[i]
    return to_dep, from_dep


def store_pairs(conn: sqlite3.Connection, pairs: list[tuple[int, int, str, float]]) -> None:
    """Keeps manual decisions; replaces automatic pairs."""
    conn.execute("DELETE FROM transfer_pairs WHERE confirmed=0")
    conn.executemany(
        "INSERT OR IGNORE INTO transfer_pairs(debit_id, credit_id, method, confidence) VALUES (?,?,?,?)", pairs)
