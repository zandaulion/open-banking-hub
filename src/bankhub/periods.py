"""What "a month" means: a calendar month, or the time from one payday to the next.

With payday months (a Settings switch, off by default) a month starts on the day the salary lands and ends
the day before the next one, and it is named after the calendar month most of it falls in: a salary paid on
27 November starts "December", one paid early, on 20 December, starts "January". Salaries are the
transactions classified as income/salary. A small one (under half the usual salary: a meal allowance, an
expense refund) never starts a month, and one that lands less than MIN_GAP_DAYS after the last is a bonus or
a correction, not a new month. A month whose salary is not known (it has not arrived yet, or the history
starts before the first one) assumes the usual payday: the last working day (Monday to Friday) of the month
before for a salary paid near the end of the month, or the usual day of the month, moved back to a Friday
when it falls on a weekend.

Every month is still named YYYY-MM, so everything that takes a month keeps working; only its bounds change.
"""

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from statistics import median

MIN_GAP_DAYS = 20
SALARY = "kind = 'income' AND subcategory = 'salary' AND amount_ron > 0 AND status IN ('booked', 'pending')"


def shift(month: str, delta: int) -> str:
    y, m = int(month[:4]), int(month[5:7]) + delta
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def _first(month: str) -> date:
    return date.fromisoformat(month + "-01")


def _friday_or_before(d: date) -> date:
    return d - timedelta(days=max(0, d.weekday() - 4))


class Months:
    """Calendar months (payday=False) or payday months worked out from the salaries in the ledger."""

    def __init__(self, conn: sqlite3.Connection | None = None, payday: bool = False):
        self.payday = payday
        self.starts: dict[str, date] = {}         # month -> the day its salary landed
        self.usual_day: int | None = None          # None: the last working day of the month before
        if not payday or conn is None:
            return
        paid = conn.execute(f"SELECT booking_date, sum(amount_ron) FROM transactions_clean WHERE {SALARY}"
                            " GROUP BY booking_date ORDER BY booking_date").fetchall()
        biggest: dict[str, float] = {}
        for day, ron in paid:
            biggest[day[:7]] = max(biggest.get(day[:7], 0.0), ron or 0.0)
        floor = median(biggest.values()) / 2 if biggest else 0.0
        kept: list[date] = []
        for day, ron in paid:
            d = date.fromisoformat(day)
            if (ron or 0.0) >= floor and (not kept or (d - kept[-1]).days >= MIN_GAP_DAYS):
                kept.append(d)
        for d in kept:
            self.starts.setdefault(self.name(d + timedelta(days=15), calendar=True), d)
        days = [d.day for d in kept]
        if days and median(days) < 20:
            self.usual_day = int(median(days))

    def start(self, month: str) -> date:
        if not self.payday:
            return _first(month)
        if month in self.starts:
            return self.starts[month]
        if self.usual_day is None:
            return _friday_or_before(_first(month) - timedelta(days=1))
        first = _first(month)
        last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        return _friday_or_before(first.replace(day=min(self.usual_day, last.day)))

    def bounds(self, month: str) -> tuple[str, str]:
        start = self.start(month)
        end = max(start, self.start(shift(month, 1)) - timedelta(days=1))
        return start.isoformat(), end.isoformat()

    def name(self, day: date, calendar: bool = False) -> str:
        """The month a day belongs to."""
        month = day.strftime("%Y-%m")
        if calendar or not self.payday:
            return month
        if day >= self.start(shift(month, 1)):
            return shift(month, 1)
        if day < self.start(month):
            return shift(month, -1)
        return month

    def to_dict(self, month: str) -> dict:
        start, end = self.bounds(month)
        return {"month": month, "start": start, "end": end, "payday": self.payday,
                "salary_known": month in self.starts if self.payday else None}


def payday_setting(data_dir: Path) -> bool:
    """The owner's Settings choice, read from web.db (read-only) by processes that do not own it."""
    path = Path(data_dir) / "web.db"
    if not path.exists():
        return False
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as c:
            row = c.execute("SELECT value FROM alert_settings WHERE key = 'payday_months'").fetchone()
    except sqlite3.Error:
        return False
    return bool(row and json.loads(row[0]))
