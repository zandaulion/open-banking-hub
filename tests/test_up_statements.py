import io
import json
import zipfile
from xml.sax.saxutils import escape

import pytest

from bankhub import ledger, queries, statements
from bankhub.statements import StatementError, statement_text, xlsx_text

from reader_conformance import check_reader

# An invented Up Mobil report in the real layout: a summary, then the operations, newest first.
LINES = [("12.11.2026", "-30.2", "Tranzactie MEGA IMAGE"),
         ("11.11.2026", "-30.2", "Tranzactie MEGA IMAGE"),        # the same lunch the day before: a real purchase
         ("03.11.2026", "400", "Alimentare EXAMPLE EMPLOYER SRL 2026 11"),
         ("20.10.2026", "-27", "Tranzactie CANTINA EXAMPLE")]


def report(lines=LINES, final="413.1", period="01.10.2026-30.11.2026", doctype=False) -> bytes:
    rows = [["Nume utilizator:", "JANE EXAMPLE", "Emitent:", "UP ROMANIA SRL"],
            ["Tip produs:", "Up Dejun", "Tip extras:", "Tranzactii"],
            ["Numar client:", 12345, "Perioada:", period],
            ["Sold initial:", 100.5], ["Debit:", 87.4], ["Credit:", 400], ["Sold final:", final],
            ["Nr. Crt.", "Data operatiune", "Suma operatiune", "Tip operatiune"]]
    rows += [[i + 1, day, amount, text] for i, (day, amount, text) in enumerate(lines)]
    strings: list[str] = []

    def cell(ref, value):
        if isinstance(value, str) and not value.lstrip("-").replace(".", "").isdigit():
            strings.append(value)
            return f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>'
        return f'<c r="{ref}"><v>{value}</v></c>'
    body = "".join(f'<row r="{r + 1}">' + "".join(cell(f"{'ABCD'[c]}{r + 1}", v) for c, v in enumerate(row)) + "</row>"
                   for r, row in enumerate(rows))
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns}><sheets><sheet name="Sheet1" sheetId="1"/></sheets></workbook>')
        z.writestr("xl/worksheets/sheet1.xml", ("<!DOCTYPE x>" if doctype else "") + f"<worksheet {ns}><sheetData>{body}</sheetData></worksheet>")
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>" + "".join(f"<si><t>{escape(s)}</t></si>" for s in strings) + "</sst>")
    return out.getvalue()


def test_the_up_reader_follows_the_reader_convention():
    check_reader("up-ro", xlsx_text(report()), xlsx_text(report(final="413.2")))


def test_an_up_report_is_read_oldest_first_with_shops_and_top_ups():
    st = statements.parse_statement(statement_text(report()))
    assert (st.period_start, st.period_end, st.start_minor, st.end_minor) == ("2026-10-01", "2026-11-30", 10050, 41310)
    assert [(ln.date, ln.amount_minor, ln.counterparty, ln.code) for ln in st.lines] == [
        ("2026-10-20", -2700, "CANTINA EXAMPLE", "Up purchase"), ("2026-11-03", 40000, None, "Up top-up"),
        ("2026-11-11", -3020, "MEGA IMAGE", "Up purchase"), ("2026-11-12", -3020, "MEGA IMAGE", "Up purchase")]
    assert st.standalone and st.name == "Up Dejun" and "JANE" not in repr(st)


def test_an_up_report_gets_its_own_account_and_counts_as_income_and_spending(conn, rules):
    result = statements.store(conn, statements.parse_statement(statement_text(report())))
    assert (result["account"], result["new"]) == ("Up Dejun", 4)
    ledger.rebuild(conn, rules)
    rows = {r["booking_date"]: dict(r) for r in conn.execute("SELECT * FROM transactions_clean WHERE account_alias='up_dejun'")}
    assert (rows["2026-11-03"]["kind"], rows["2026-11-03"]["subcategory"]) == ("income", "meal_vouchers")
    assert (rows["2026-11-12"]["merchant"], rows["2026-11-12"]["category"]) == ("Mega Image", "groceries")
    assert rows["2026-11-11"]["kind"] == "spending"                                   # both lunches are kept
    acc = next(a for a in queries.balances(conn)["accounts"] if a["account"] == "up_dejun")
    assert (acc["role"], acc["amount"]) == ("own", 413.1)
    assert "up_dejun" not in json.dumps(queries.credit_cards(conn))                 # not a credit card
    # The holder's name is never stored; the client number only as a hash.
    dump = json.dumps([list(r) for r in conn.execute("SELECT * FROM transactions_raw")] +
                      [list(r) for r in conn.execute("SELECT * FROM accounts")])
    assert "JANE" not in dump and "12345" not in dump


def test_importing_again_or_an_overlapping_report_adds_only_what_is_new(conn):
    statements.store(conn, statements.parse_statement(statement_text(report())))
    assert statements.store(conn, statements.parse_statement(statement_text(report())))["new"] == 0
    later = [("02.12.2026", "-15", "Tranzactie LIDL")] + LINES[:3]
    st = statements.parse_statement(statement_text(report(later, period="01.11.2026-04.12.2026", final="398.1")))
    assert statements.store(conn, st)["new"] == 1
    assert conn.execute("SELECT count(*) FROM accounts WHERE source='statement'").fetchone()[0] == 1


def test_workbooks_that_are_not_safe_or_not_excel_are_refused():
    with pytest.raises(StatementError, match="document type"):
        statement_text(report(doctype=True))
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("readme.txt", "hello")
    with pytest.raises(StatementError, match="Excel"):
        statement_text(other.getvalue())
    with pytest.raises(StatementError):
        statement_text(b"PK\x03\x04 not really a zip")
