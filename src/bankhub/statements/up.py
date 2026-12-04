"""Up România meal voucher cards (Up Dejun): the transaction report exported from Up Mobil (.xlsx).

The card has no open banking, so the report is its only source: it gets an account of its own. The report has a
summary (opening balance, debits, credits, closing balance, the period) above a table of operations, newest
first: "Tranzactie <shop>" for a purchase and "Alimentare <employer> ..." for a top-up. The holder's name in
the first row is never read.
"""

import re
from decimal import Decimal, InvalidOperation

from .base import AccountLine, AccountStatement, Reader, StatementError, iso, register, warn_unless

HEADER = ("Data operatiune", "Suma operatiune", "Tip operatiune")


def _cents(text: str) -> int | None:
    s = (text or "").strip().replace(" ", "")
    if "," in s and "." in s:            # 1.234,56 written as text
        s = s.replace(".", "").replace(",", ".")
    s = s.replace(",", ".")
    try:
        return int((Decimal(s) * 100).quantize(Decimal(1)))
    except InvalidOperation:
        return None


def _summary(rows: list[list[str]]) -> dict[str, str]:
    """Label cells ("Sold initial:") and the value beside them, from the rows above the table."""
    out = {}
    for cells in rows:
        for i in range(0, len(cells) - 1, 2):
            if cells[i].endswith(":"):
                out[cells[i].rstrip(":").strip().lower()] = cells[i + 1]
    return out


def _line(day: str, amount: int, text: str) -> AccountLine:
    kind, _, rest = text.partition(" ")
    kind = kind.lower()
    if kind == "tranzactie":
        return AccountLine(date=day, value_date=day, amount_minor=amount, text=text, counterparty=rest.strip() or None,
                           code="Up purchase")
    if kind == "alimentare":
        # The top-up names the employer: kept in the description (owner-only), not as a payee.
        return AccountLine(date=day, value_date=day, amount_minor=amount, text=text, code="Up top-up")
    return AccountLine(date=day, value_date=day, amount_minor=amount, text=text, code=f"Up {kind}")


def parse_up(text: str) -> AccountStatement:
    rows = [line.split("\t") for line in text.splitlines()]
    head = next((i for i, cells in enumerate(rows) if tuple(c.strip() for c in cells[1:4]) == HEADER), None)
    if head is None:
        raise StatementError("The Up report has no table of operations.")
    info = _summary(rows[:head])
    client = info.get("numar client")
    period = re.fullmatch(r"(\d{2}\.\d{2}\.\d{4})\s*-\s*(\d{2}\.\d{2}\.\d{4})", info.get("perioada", "").strip())
    if not client or not period:
        raise StatementError("The Up report has no client number or period.")
    product = info.get("tip produs", "").strip()
    st = AccountStatement(bank="Up", currency="RON", period_start=iso(period[1], "%d.%m.%Y"),
                          period_end=iso(period[2], "%d.%m.%Y"), standalone=True, holder=f"up:{client.strip()}:{product}",
                          name=product if re.fullmatch(r"[\w .-]{2,30}", product) else "Up meal card",
                          start_minor=_cents(info.get("sold initial", "")), end_minor=_cents(info.get("sold final", "")))
    for cells in rows[head + 1:]:
        if len(cells) < 4 or not cells[1].strip():
            continue
        amount = _cents(cells[2])
        if amount is None or not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", cells[1].strip()):
            raise StatementError("A line of the Up report could not be read.")
        if amount:
            st.lines.append(_line(iso(cells[1].strip(), "%d.%m.%Y"), amount, cells[3].strip()))
    st.lines.reverse()                   # the report lists the newest first
    debits = sum(-ln.amount_minor for ln in st.lines if ln.amount_minor < 0)
    credits = sum(ln.amount_minor for ln in st.lines if ln.amount_minor > 0)
    total_out, total_in = _cents(info.get("debit", "")), _cents(info.get("credit", ""))
    warn_unless(st, total_out is None or abs(total_out) == debits,
                "The purchases read from this report do not add up to its debit total.")
    warn_unless(st, total_in is None or total_in == credits,
                "The top-ups read from this report do not add up to its credit total.")
    warn_unless(st, st.start_minor is None or st.end_minor is None or st.start_minor - debits + credits == st.end_minor,
                "The operations read from this report do not take its opening balance to its closing balance.")
    warn_unless(st, bool(st.lines), "No operations were found in this report.")
    return st


register(Reader(id="up-ro", bank="Up", kind="account", label="Up România meal card report (Up Mobil, Excel)",
                detect=lambda text: "UP ROMANIA" in text[:2000].upper() and "Data operatiune\tSuma operatiune" in text[:5000],
                parse=parse_up))
