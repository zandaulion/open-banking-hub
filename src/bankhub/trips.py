"""Trips: what a stretch of days away cost, whatever the categories.

A trip is a date range. Its payments are the money out (and refunds) booked in the range, leaving out
regular payments (rent and subscriptions are not the trip) and transfers between own accounts. The owner
can add a payment from outside the range or take one out; each payment keeps its own category.

Reads only the redacted ledger plus the two trip tables. `summaries(named=False)` leaves out the names the
owner gave their trips, for the MCP server.
"""
from __future__ import annotations

import sqlite3

from .category_groups import DEFAULTS, OTHER

KINDS = ("spending", "refund", "one_off")


def _status(pending: bool) -> str:
    return "c.status IN ('booked', 'pending')" if pending else "c.status = 'booked'"


def member_ids(conn: sqlite3.Connection, trip: sqlite3.Row, *, pending: bool = True) -> list[int]:
    """Clean ids of the trip's payments, oldest first."""
    hand = {r["clean_id"]: r["included"] for r in conn.execute(
        "SELECT clean_id, included FROM trip_payments WHERE trip_id = ?", (trip["id"],))}
    auto = [r[0] for r in conn.execute(
        f"""SELECT c.id FROM transactions_clean c
            WHERE c.booking_date BETWEEN ? AND ? AND {_status(pending)} AND c.kind IN {KINDS}
              AND c.is_recurring = 0 AND c.is_internal_transfer = 0
            ORDER BY c.booking_date, c.id""", (trip["start_date"], trip["end_date"]))]
    ids = [i for i in auto if hand.get(i, 1)]
    added = [i for i, inc in hand.items() if inc and i not in set(auto)]
    if added:
        q = ",".join("?" * len(added))
        ids += [r[0] for r in conn.execute(
            f"SELECT c.id FROM transactions_clean c WHERE c.id IN ({q}) AND {_status(pending)}", added)]
    return ids


def summary(conn: sqlite3.Connection, trip: sqlite3.Row, *, pending: bool = True, groups: dict | None = None) -> dict:
    ids = member_ids(conn, trip, pending=pending)
    cats: dict[str, float] = {}
    n = 0
    if ids:
        q = ",".join("?" * len(ids))
        for r in conn.execute(f"""SELECT category, sum(amount_ron) s, sum(amount_ron < 0) n FROM transactions_clean
                                   WHERE id IN ({q}) GROUP BY category""", ids):
            cats[r["category"]] = round(-(r["s"] or 0), 2)
            n += r["n"] or 0
    by_group: dict[str, float] = {}
    for c, v in cats.items():
        g = (groups or {}).get(c) or DEFAULTS.get(c) or OTHER
        by_group[g] = round(by_group.get(g, 0) + v, 2)
    # A card added from statements shows its payments only with its next statement.
    waiting = conn.execute(
        """SELECT count(*) FROM accounts a WHERE a.active = 1 AND a.source = 'statement' AND a.cash_account_type = 'CARD'
             AND coalesce((SELECT max(period_end) FROM card_statements s WHERE s.account_id = a.id), '') < ?""",
        (trip["end_date"],)).fetchone()[0]
    return {"id": trip["id"], "start": trip["start_date"], "end": trip["end_date"],
            "total_ron": round(sum(cats.values()), 2), "payments": n,
            "by_category": dict(sorted(cats.items(), key=lambda kv: -kv[1])), "by_group": by_group,
            "card_payments_to_come": bool(waiting)}


def summaries(conn: sqlite3.Connection, *, named: bool = True, pending: bool = True, groups: dict | None = None) -> list[dict]:
    """Every trip, oldest first. named=False (the MCP server) does not even read the names: "trip 1", "trip 2"."""
    cols = "id, start_date, end_date" + (", name" if named else "")
    out = []
    for i, t in enumerate(conn.execute(f"SELECT {cols} FROM trips ORDER BY start_date, id").fetchall(), 1):
        s = summary(conn, t, pending=pending, groups=groups)
        s["name"] = t["name"] if named else f"trip {i}"
        out.append(s)
    return out


def labels(conn: sqlite3.Connection, *, pending: bool = True) -> dict[int, list[dict]]:
    """Clean id -> the trips it belongs to ({id, name}), for the owner's app."""
    out: dict[int, list[dict]] = {}
    for t in conn.execute("SELECT id, name, start_date, end_date FROM trips ORDER BY start_date, id").fetchall():
        for i in member_ids(conn, t, pending=pending):
            out.setdefault(i, []).append({"id": t["id"], "name": t["name"]})
    return out
