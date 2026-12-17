-- A payment split by hand into parts (cash from an ATM spent on several things). The parts are the owner's
-- own input; whatever they do not cover stays with the payment as it was. Notes stay in the owner's app:
-- they are never copied into transactions_clean, so the MCP server cannot read them.
CREATE TABLE transaction_splits (
    id           INTEGER PRIMARY KEY,
    raw_id       INTEGER NOT NULL REFERENCES transactions_raw(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),   -- in the payment's currency
    category     TEXT NOT NULL,
    subcategory  TEXT,
    note         TEXT,
    updated_at   TEXT NOT NULL
);
CREATE INDEX transaction_splits_raw ON transaction_splits(raw_id);

-- Each clean row points at its bank payment: itself, or the payment a split part was carved from.
ALTER TABLE transactions_clean ADD COLUMN raw_id INTEGER;
UPDATE transactions_clean SET raw_id = id;
CREATE INDEX transactions_clean_raw ON transactions_clean(raw_id);
