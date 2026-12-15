"""Payday months: invented salary dates, no real data."""

import json
import sqlite3
from datetime import date

from bankhub import periods, queries
from bankhub.periods import Months


def _ledger(salaries: list[tuple[str, float]]) -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE transactions_clean (booking_date TEXT, kind TEXT, subcategory TEXT, amount_ron REAL,"
              " status TEXT)")
    c.executemany("INSERT INTO transactions_clean VALUES (?, 'income', 'salary', ?, 'booked')", salaries)
    return c


# Paid on the last working day, early in December, with a small allowance and a second payment on the 1st.
END_OF_MONTH = [("2026-09-30", 5000), ("2026-10-30", 5000), ("2026-11-03", 120), ("2026-11-27", 5000),
                ("2026-12-01", 4800), ("2026-12-04", 120), ("2026-12-21", 5100)]


def test_calendar_months_are_the_default():
    ms = Months()
    for m in ("2026-02", "2024-02", "2026-12"):
        assert ms.bounds(m) == queries.month_bounds(m)
    assert ms.name(date(2026, 11, 30)) == "2026-11"


def test_a_month_runs_from_one_salary_to_the_next_and_is_named_after_most_of_it():
    ms = Months(_ledger(END_OF_MONTH), payday=True)
    assert ms.bounds("2026-11") == ("2026-10-30", "2026-11-26")
    assert ms.bounds("2026-12") == ("2026-11-27", "2026-12-20")      # the payment on the 1st starts nothing
    assert ms.start("2027-01") == date(2026, 12, 21)                   # paid early: January starts in December
    assert ms.name(date(2026, 11, 26)) == "2026-11"
    assert ms.name(date(2026, 11, 27)) == "2026-12"
    assert ms.name(date(2026, 12, 25)) == "2027-01"
    assert ms.to_dict("2026-12")["salary_known"] is True


def test_small_salary_payments_never_start_a_month():
    ms = Months(_ledger(END_OF_MONTH + [("2026-10-12", 80)]), payday=True)
    assert ms.bounds("2026-10") == ("2026-09-30", "2026-10-29")


def test_without_a_salary_the_last_working_day_is_assumed():
    ms = Months(_ledger(END_OF_MONTH), payday=True)
    assert ms.start("2027-02") == date(2027, 1, 29)         # 31 Jan 2027 is a Sunday: the Friday before
    assert ms.bounds("2027-01") == ("2026-12-21", "2027-01-28")
    assert ms.start("2026-06") == date(2026, 5, 29)         # before the history: 31 May 2026 is a Sunday
    assert ms.to_dict("2027-02")["salary_known"] is False
    assert Months(_ledger([]), payday=True).start("2026-04") == date(2026, 3, 31)


def test_a_mid_month_payday_is_kept_and_moved_off_weekends():
    ms = Months(_ledger([("2026-09-10", 3000), ("2026-10-09", 3000), ("2026-11-10", 3000), ("2026-12-10", 3000)]),
                payday=True)
    assert ms.bounds("2026-10") == ("2026-10-09", "2026-11-09")
    assert ms.start("2027-01") == date(2027, 1, 8)          # 10 Jan 2027 is a Sunday
    assert ms.name(date(2026, 12, 9)) == "2026-11"


def test_the_setting_is_read_from_the_apps_database(tmp_path):
    assert periods.payday_setting(tmp_path) is False
    with sqlite3.connect(tmp_path / "web.db") as c:
        c.execute("CREATE TABLE alert_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("INSERT INTO alert_settings VALUES ('payday_months', ?)", (json.dumps(True),))
    assert periods.payday_setting(tmp_path) is True
