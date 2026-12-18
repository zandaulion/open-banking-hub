# Design

```mermaid
flowchart LR
    EB["Enable Banking (PSD2, read-only)"] --> SYNC["bankhub sync"]
    BNR["BNR exchange rates"] --> SYNC
    SYNC --> RAW["transactions_raw (never exposed)"]
    RAW --> LEDGER["rebuild: transfers, categories, kinds, recurring"]
    LEDGER --> CLEAN["transactions_clean (redacted)"]
    CLEAN --> MCP["MCP server (read-only)"]
    CLEAN --> CLI["CLI reports"]
    RAW --> APP["Owner's app (names visible)"]
    CLEAN --> APP
```

## Principles

- **Read-only.** Only account-information endpoints are used; there is no payment code path.
- **Self-hosted.** Data, keys and settings stay in one private directory on your machine.
- **Two audiences, two views.**
  - The owner's app shows real names and descriptions, to registered devices only.
  - AI assistants get the redacted ledger only: an allowlist of columns, merchants named only
    when they match a rule, people never named, descriptions never included.
- **Nothing is counted twice.** Moves between your own accounts are detected and kept out of
  spending and income.
- **Deterministic.** Syncing and categorization use rules, not language models.

## Data flow

1. **Sync** fetches balances and transactions per account. On the first sync after a consent it
   asks for the longest history available. Afterwards it fetches the last few days, with an
   overlap to catch late bookings. Pending (blocked) card payments count as soon as they arrive, unless
   the owner hides them in Settings, and are replaced once they settle. A daily
   request budget per account stays within PSD2 limits. Banks that truncate long lists are
   fetched in date windows (see [BANKS.md](BANKS.md)).
2. **Normalize** turns each bank's payload into canonical fields: signed amount in minor units,
   currency, dates, counterparty name and IBAN, whether the counterparty has an account (a
   transfer) or not (a card payment), description, and the bank's transaction type. Some banks
   need their own reader.
3. **Rebuild** (after every sync, or `bankhub rebuild`) recomputes the derived tables from the raw
   ones: own transfers, categories, kinds, one-offs and recurring series. It sends no bank
   requests, so it can be rerun freely after rule changes.

## Own transfers

In this order:

- **Same reference on two of your accounts** with opposite directions (Revolut pockets).
- **One-sided rules:** the counterparty IBAN is one of yours, the description or payee matches an
  `own_account_patterns` rule (pocket moves, card top-ups), or the bank's transaction type is
  marked `internal` (term deposits).
- **Amount matching across banks:** opposite directions, 0–3 days apart, within ±2% after
  conversion to RON at the BNR rate (Revolut converts at its own rate and charges fees). You can
  confirm or reject these.

## Categories and kinds

Every transaction has a **category** (groceries, utilities, loans…) and a **kind**:

| Kind | Meaning | Counted as |
|---|---|---|
| `spending` | money out | spending |
| `refund` | a known merchant paying you back | reduces spending in that merchant's category |
| `income` | regular money in from one payer (salary), and interest | income |
| `other_in` | other money in (people paying you back, unknown) | other money in |
| `one_off` | at or above the one-off threshold, or marked by hand | kept out of totals, shown apart |
| `internal` | a move between your own accounts | nothing |
| `dependent` | a payment on an account in a group (someone else's money) | nothing (shown, not counted) |

Categories come from the first rule that matches, in this order:

1. the bank's transaction type (`bank_code_rules`);
2. known merchants;
3. labels such as cash, fees and interest;
4. keyword `category_rules`, which never name the payee.

Bank transfers are matched on the counterparty name only, never on the free-text message, which
can contain anyone's name. Merchants whose names are also first names are `card_only`. Your own
rules are checked before the packaged ones. Per-transaction overrides win over everything.

## Account groups

Accounts that hold someone else's money (a child's, a parent's, a business) go in a group. A group's own
payments are shown but not counted, and its balance is reported apart from your total. Money between a
group's accounts and yours is found by shared reference, IBAN, the same amount in opposite directions
within two days, and the counterparty names seen in those matches. How it counts depends on the group:

| Behaviour | Money you send | Money back |
|---|---|---|
| `supported` (someone I support) | spending, in the group's category | other money in, or a refund in that category |
| `separate` (kept separate) | a transfer (not counted), or spending | the same: a transfer, or other money in |

Group names stay in the owner's app (`account_groups`, `transaction_groups`); the redacted ledger carries
only the category.

## Statements

`bankhub/statements/` reads statements: a PDF (through `pdftotext -layout`) with a bank's own reader, or a
CSV from any bank with a column mapping the owner confirms (remembered per account). A reader registers
itself and follows the convention in CONTRIBUTING.md; every reader checks the lines it read against the
statement's own totals and reports a mismatch as a warning.

- **Current account:** only payments the account does not have yet are added (same amount within two
  days counts as already there), with a `stmt-` reference. When the sync later stores the bank's own record
  of a payment, it replaces the statement line, keeping any category the owner set.
- **Credit card the bank does not share:** an account of its own (`source = 'statement'`, a placeholder
  consent so the sync never touches it), with `card_statements` (owed, limit, due date) and `card_plans`
  (instalment plans). What is owed is a negative balance reported apart from the total. A repayment names
  the paying IBAN, so it is a transfer between own accounts. A payment sent to the card's IBAN after its
  latest statement is recorded in `card_repayments` by the rebuild and taken off what that statement says is
  owed, until the next statement includes it.

Statement files are never stored: only the lines and figures read from them.

## Net worth

Balances are fetched from the day a bank is linked, so earlier month-ends are worked back: the latest balance
minus the booked transactions since. That is only right while an account's history has no gaps, so the series
starts at the first month every busy account's history covers without an empty month (an account with
fewer than five payments in a typical month limits nothing). Accounts in a group are left out; a card counts
from its first statement, at what that statement says is owed. `queries.net_worth_history` reads only
the redacted ledger and balances, so it is safe to expose to agents.

## Export

`/api/export.csv` (every transaction as the owner sees it) and `/api/export.json` (accounts, balances,
transactions, groups, card statements, recurring payments, net worth and the owner's rules file). Both need
a registered device and contain names; neither contains keys, tokens, consents or devices.

## Recurring payments and income

Payments are grouped by payee and then by similar amounts. A group is recurring when most
intervals fit a cadence: weekly (6–8 days), monthly (26–34) or annual (350–380). Metered bills
(utilities, building fees) are monthly whatever the amount. The change shown is the latest bill
against the previous one: month-over-month, or year-over-year for annual payments. Regular money
in from one payer, at least 100 RON a month, is income.

## Privacy boundary

`transactions_clean` has a fixed set of columns, enforced by a test:

```
id, account_alias, booking_date, value_date, amount, currency, amount_ron, direction, status,
merchant, counterparty_type, category, subcategory, is_internal_transfer, is_recurring, kind,
is_one_off
```

`merchant` is a known merchant's name, or a label: `individual`, `unknown_merchant`,
`unnamed_merchant`, `own_account`, `cash_withdrawal`, `bank_fee`. `bankhub inspect-redaction`
scans the agent-facing tables for IBANs, card numbers, personal IDs, emails, phone numbers and
any raw counterparty name, and must print `PASS`.

The MCP server opens the database with `mode=ro` and calls only `bankhub.queries`, which reads
the redacted tables. No tool accepts SQL.

## The owner's app

FastAPI on loopback, a static PWA with no build step (self-updating service worker from pwa-kit),
and its own `web.db` for invitations and devices.

- **Devices:** a one-time code registers a device, which then holds a random token in an
  HttpOnly cookie. Only the token's hash is stored.
- **Requests:** writes need a custom header, and responses carry a strict CSP and are never
  cached.
- **Bank linking:** `/callback` accepts only a state that this device started in the last hour.
- **Import:** runs in the background, so the phone is not left waiting.
- **Screens:** Accounts shows what you have (balances, net worth, cards, groups); Settings holds what is set up
  once or used now and then (banks and health, adding data, groups, categories, notifications, export).
  `/api/status` lists what needs a look (a bank silent for two days, stopped backups, a card statement over 40
  days old) for the line on Accounts and the banner on Month.
- **Months:** a calendar month by default. With "Months start on payday" (Settings) a month runs from the day
  the salary lands to the day before the next one and keeps the name of the calendar month most of it falls
  in, so every API that takes `YYYY-MM` is unchanged; only its bounds move (`bankhub/periods.py`). Paydays are
  income › salary payments of at least half the usual salary, at least 20 days apart; a month whose salary has
  not arrived assumes the usual payday (the last working day, Monday to Friday, for an end-of-month salary;
  public holidays are not known, so the real payment wins once it lands). The overview says which month is in
  progress, because it can be the next calendar month. Card statements and net worth stay on their own dates.
- **Owed and still to come:** the monthly chart hangs what you owed at each month end below zero (the
  overdraft in use, from balances without the overdraft, plus card balances from their latest statement),
  worked back like net worth (`queries.owed_history`), so it starts where every account's history is complete.
  The month in progress adds what it has committed but not shown: regular payments whose next date falls in
  it and has not been paid, and an estimate of card purchases since the last statement at the card's usual
  daily rate (recurring card payments left out, so a subscription is not counted twice).
- **Category colours:** `bankhub/category_groups.py` puts each category in one of eight groups, or grey
  "other" for cash, transfers to people and unsorted payments. Colour follows the group, never the rank.
  The owner's moves live in their rules file under `category_groups`. The colours (`--g-*` in `style.css`,
  stepped separately for dark mode) passed the dataviz palette checks in stacking order; with eight hues
  some pairs are close for colour-blind eyes, so a colour never appears without its name.
- **Splits:** `transaction_splits` holds parts the owner carved out of a payment (amount, category, note).
  The rebuild adds a clean row per part (id minus the split's id, `raw_id` pointing at the payment) and
  takes the parts off the payment's own row, so totals never count anything twice. Reports join raw rows
  on `raw_id`. Notes are never copied into `transactions_clean`, so the MCP server cannot read them.
- **Trips:** `trips` is a named date range; `trip_payments` holds the owner's changes (a clean id added from
  outside the range, or taken out). A trip's payments are worked out when asked (`bankhub/trips.py`): money
  out and refunds booked or blocked in the range, without regular payments or own transfers, plus and minus
  the owner's changes. Payments keep their categories, so a trip is a view across the month, not a category.
  A blocked payment's changes follow it when it settles, like its category and split. The MCP tool
  `get_trips` never reads the names: trips are "trip 1", "trip 2" with dates and totals.
- **Paid off debt:** a month's left-over and the smaller debt below the line are the same money, so the part
  of what was left that matches the drop in what was owed since the month before (`data.paid_down`, capped at
  what was left after what is still to come) is drawn apart as "paid off debt", not as "left over". The month
  in progress also says where you stand: what is owed now, and that plus what is still to come. What is left
  after that is green only in a month that ends owing nothing; while a debt remains it is grey, "not used
  for debt yet", since it is best spent on that debt.
- **Layouts:** one set of screens. Below 900 px it is the phone layout (bottom tabs, sheets). From 900 px a
  sidebar, cards in columns and per-screen grids (`main#view[data-layout]` in `style.css`); lists open their
  details in a side panel instead of a sheet. Charts are drawn to the width of their card (`fitPx`), so
  text keeps its size; crossing 900, 1200 or 1500 px redraws.

## Alerts

After every sync, `bankhub/web/alerts.py` checks:
- a payment at or above an amount, counting only transactions stored after alerts were turned on;
- the total of RON accounts below an amount;
- regular income marked missed;
- a regular payment whose amount changed;
- a consent ending within 14, 7, 3 or 0 days;
- a bank with no successful sync for two days;
- a local backup older than two days.

The **weekly summary** (`web/weekly.py`) is sent by the running app itself, which checks every five minutes
whether the chosen day and hour (Monday 08:00 by default, local time) have passed; one missed by more than
20 hours waits for the next week. It covers the seven days before it is sent: day-to-day spending (regular
payments shown apart) against the median of the eight weeks before, categories well above their usual week,
payments worth a look (perhaps charged twice, much bigger than usual for that payee, a new payee above 300 RON,
a new regular payment), and what is due in the coming week. Cards added from statements are left out of the
weekly figures, since their purchases arrive once a month, and an account that usually has payments every
week but none in the last days is named as probably incomplete. The notification says only "Your weekly
summary is ready" unless details are on; the summary itself is a card at the top of Month.

Each alert has a stable key and is sent once, as Web Push (VAPID key in `secrets/vapid.pem`), to every
registered device that turned notifications on. Only the push services of Chrome, Firefox, Edge and
Safari are accepted as endpoints. The text leaves out amounts and payees unless the owner turns
details on.

## Exchange rates

Daily rates from the National Bank of Romania (`curs.bnr.ro`), fetched per year and only when
foreign-currency transactions need them. Weekends and holidays use the last published rate.
