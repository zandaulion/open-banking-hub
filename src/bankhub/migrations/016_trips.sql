-- Trips: a date range the owner names ("Weekend away", "Ski week"). Payments in the range belong to it, except
-- regular payments and transfers between own accounts; the owner can add a payment from outside the range
-- (accommodation booked weeks before) or take one out. Names are the owner's own words and stay in the
-- owner's app: the MCP server only sees a trip's dates and totals.
CREATE TABLE trips (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date   TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE trip_payments (
    trip_id  INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    clean_id INTEGER NOT NULL,           -- a payment, or a part of a split payment (minus the split's id)
    included INTEGER NOT NULL,           -- 1: added by hand, 0: taken out by hand
    PRIMARY KEY (trip_id, clean_id)
);
