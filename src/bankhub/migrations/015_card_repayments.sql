-- Payments to a credit card added from statements, made since its latest statement: the card's own figure
-- only changes with the next statement, so until then these bring down what is owed on it. Rebuilt with the
-- ledger; it holds no names or account numbers, only which card a payment went to.
CREATE TABLE card_repayments (
    clean_id        INTEGER PRIMARY KEY,
    card_account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE
);
