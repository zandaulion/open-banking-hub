# Open Banking Hub

[![Tests](https://github.com/zandaulion/open-banking-hub/actions/workflows/tests.yml/badge.svg)](https://github.com/zandaulion/open-banking-hub/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Bank Hub** is a self-hosted, read-only view of your own bank accounts. It pulls transactions from your banks
through the [Enable Banking](https://enablebanking.com) PSD2 API, keeps them in a SQLite file on
your own machine, and answers two questions well:

1. **Where did my money go?** Spending by category and payee, month by month, with transfers
   between your own accounts and very large one-off payments kept out of the totals.
2. **What am I paying regularly?** Subscriptions and bills, with the change from the previous
   bill, and your regular income.

It comes with an installable phone app (a PWA, for you only, on your private network) and a
read-only [MCP](https://modelcontextprotocol.io) server, so an AI assistant can answer questions
about your spending from a **redacted** view: categories, amounts and known merchants, never
people's names, IBANs or payment descriptions.

Website: **[zandaulion.github.io/open-banking-hub](https://zandaulion.github.io/open-banking-hub/)**
([in Romanian](https://zandaulion.github.io/open-banking-hub/romania/)).

Built and tested with Revolut, ING Romania and BRD; any bank Enable Banking supports should work,
with bank-specific quirks described in [docs/BANKS.md](docs/BANKS.md).

> Bank Hub only ever **reads** account data (PSD2 AISP). It contains no code that can make a
> payment. It is not affiliated with Enable Banking or any bank. Use at your own risk.

<table>
  <tr>
    <td align="center"><img src="docs/screenshots/month-light.png" alt="Month: spending, income, what is left and what is still to come, and a chart of every month with what was owed at each month end below zero" width="250"><br><strong>Month</strong></td>
    <td align="center"><img src="docs/screenshots/recurring-light.png" alt="Recurring: regular payments, month-over-month change and income" width="250"><br><strong>Recurring</strong></td>
    <td align="center"><img src="docs/screenshots/month-dark.png" alt="Month in dark mode" width="250"><br><strong>Dark mode</strong></td>
  </tr>
  <tr>
    <td align="center"><img src="docs/screenshots/payment-light.png" alt="A payment: its category for this payment or the payee, whether it counts, and its trip" width="250"><br><strong>A payment</strong></td>
    <td align="center"><img src="docs/screenshots/trips-light.png" alt="A trip: what a weekend away cost altogether, by category, with its payments" width="250"><br><strong>A trip</strong></td>
    <td align="center"><img src="docs/screenshots/accounts-light.png" alt="Accounts: balances, net worth, a credit card from its statements, a child's account in a group" width="250"><br><strong>Accounts</strong></td>
  </tr>
  <tr>
    <td align="center"><img src="docs/screenshots/card-light.png" alt="A credit card added from its statements: owed, limit, due date and instalment plans" width="250"><br><strong>Credit card</strong></td>
    <td align="center"><img src="docs/screenshots/csv-light.png" alt="Importing a CSV from any bank: the columns are guessed and confirmed once" width="250"><br><strong>CSV import</strong></td>
    <td align="center"><img src="docs/screenshots/settings-light.png" alt="Settings: banks and their health, adding data, groups, categories, notifications, export" width="250"><br><strong>Settings</strong></td>
  </tr>
</table>

On a laptop the same app uses the width: a sidebar, Month with the chart beside the figures, and
Activity as a table with the payment open beside it.

<p>
  <img src="docs/screenshots/desktop-month.png" alt="Month on a laptop: the figures beside a chart of every month, categories and payees side by side" width="49%">
  <img src="docs/screenshots/desktop-activity.png" alt="Activity on a laptop: payments as a table, the selected payment open in a side panel" width="49%">
</p>

All screenshots use made-up data from `bankhub demo`.

## Try it without a bank

```bash
uv sync
export BANKHUB_DATA_DIR=/tmp/bankhub-demo
uv run bankhub demo                      # a year of made-up transactions
uv run bankhub invite --label demo       # prints a link
uv run bankhub web                       # open the link on this machine
```

## What you need

- A Linux machine that stays on (a small VPS or a home server), with Python 3.11+ and
  [uv](https://docs.astral.sh/uv/).
- A private network to reach it from your phone. [Tailscale](https://tailscale.com) is the
  easiest; the app should **not** be exposed to the public internet.
- An [Enable Banking](https://enablebanking.com) account. Its *restricted production* mode is free
  for private individuals and gives access to the accounts you link yourself.

## Setup

### 1. Install

```bash
git clone https://github.com/zandaulion/open-banking-hub.git && cd open-banking-hub
uv sync
uv run bankhub init
```

`init` creates your private data directory (`~/.local/share/bankhub`, or `$BANKHUB_DATA_DIR`),
generates a signing key and prints its **public** key. Everything personal lives in that
directory: settings, key, database, rules and backups. It is never part of the repository.

### 2. Register with Enable Banking

In the [Control Panel](https://enablebanking.com/cp) → **API applications** → register a new
application:

- Environment: **Production**.
- Key: **provide your own public key**, and paste the one `init` printed.
- Redirect URLs: `https://enablebanking.com/` and `<your app address>/callback`
  (see step 4 for the address).
- Description, data-protection email, privacy-policy and terms URLs: required; for personal use
  any page you control will do.

Then **Link accounts** for every bank you want. In restricted mode the API only returns accounts
linked here, so a bank you skip will return zero accounts. Some banks need a specific order of
steps; see [docs/BANKS.md](docs/BANKS.md).

```bash
uv run bankhub init --app-id <application ID> --base-url https://<your-machine>.<your-tailnet>.ts.net:8446
```

### 3. Run it

**With Docker Compose**, using the published image `ghcr.io/zandaulion/open-banking-hub` (amd64 and
arm64; the data lives in a volume and the app is published on 127.0.0.1 only):

```bash
docker compose run --rm app bankhub init                    # prints the public key for step 2
docker compose run --rm app bankhub init --app-id <id> --base-url <your app address>
docker compose up -d                                        # the app, plus twice-daily sync and nightly backup
docker compose exec app bankhub invite --label phone
```

**With systemd** (no Docker):

The repository has systemd user units in `deploy/`. Copy them, replace `/path/to/...`, and enable:

```bash
cp deploy/bankhub-web.service deploy/bankhub-sync.{service,timer} \
   deploy/bankhub-backup.{service,timer} ~/.config/systemd/user/
# edit the paths in the copied files, then:
systemctl --user daemon-reload
systemctl --user enable --now bankhub-web.service bankhub-sync.timer bankhub-backup.timer
loginctl enable-linger "$USER"     # keep user services running after you log out
```

The app listens on `127.0.0.1:8041` only.

### 4. Publish it on your private network

With Tailscale, serve it on its own HTTPS port of your machine's tailnet name:

```bash
tailscale serve --bg --https=8446 http://127.0.0.1:8041
```

Your app address is then `https://<your-machine>.<your-tailnet>.ts.net:8446`, the value for
`--base-url` above. Other options, including Caddy under a sub-path, are in
[docs/DEPLOY.md](docs/DEPLOY.md).

### 5. Register your phone

```bash
uv run bankhub invite --label phone
```

Open the printed link on your phone (connected to your private network), tap **Activate this
device**, then add it to your home screen. Each invitation registers exactly one device and
expires after 7 days. `uv run bankhub devices` lists devices; `--revoke <id>` cuts one off.

### 6. Link your banks

In the app: **Accounts → Link or renew a bank**. You approve in your bank's own app and come back
to Bank Hub, which immediately imports as much history as the bank allows (often only available
right after approval). Consents last up to 180 days; Accounts warns before they expire.

From the terminal instead: `uv run bankhub auth start <bank>`, then
`uv run bankhub auth finish '<the address you land on>'`.

## Using it

- **Month**: spending so far vs the same days of last month, income and what is left, categories,
  top payees, one-offs, and a scrollable chart of every month. Categories are colour coded by group (Food,
  Home & bills, Getting around…), with a strip showing where the month's money went; Settings moves a
  category to another group. Blocked (pending) card payments count as soon as
  they arrive (it says how much is still blocked; Settings can hide them until they settle); tap Income or Other money in for the list. Under the chart, the
  weekly summary: last week against your usual week, what is worth a look and what is due. Below the chart's
  zero line, what you owed at each month end (overdraft in use and cards); for the month in progress, what is
  still to come (bills still due, card purchases not on a statement yet) and where you stand: what you owe now,
  and that plus what is still to come. Money left over that paid down last month's debt is drawn as
  "paid off debt", not as spare, and money left while a debt remains is grey, "not used for debt yet". Paid at the end of
  the month? Settings → Months can make a month run from one payday to the next.
- **Recurring**: subscriptions and bills with month-over-month change, what is still due this
  month, and regular income.
- **Activity**: every transaction; search by name or by amount (`38.68`, `>500`, `100-200`).
  Tap one to change its category, for that payment or for every payment to that payee, or to mark
  it as a one-off, or split it into parts (cash from an ATM spent on several things; what the parts do not
  cover stays as it was). Money a person pays back (a share of a meal you paid) can be given the category it was
  for, and then reduces that category.
- **Trips**: a day out or a holiday is a date range with a name. Everything paid in those days counts towards
  it, whatever the category, except regular payments and transfers between your own accounts. Start one from
  Month (+ New trip), from a day in Activity (+ trip on the day's header) or from a payment (Trip → New
  trip…, which also adds that payment: a booking paid weeks before). A payment can be moved to another trip or
  taken out the same way. Month shows the trip under way, the ones coming up with what is already paid ahead,
  and the month's past ones; All trips lists every one. Past trips work too: payments are looked up by date.
- **Accounts**: what you have: balances, net worth by month, credit cards and the groups' balances, with
  one line saying whether every bank is up to date. An overdraft is shown apart, never counted as yours. Tap an account to rename it or put it in a group.
- **Settings** (⚙ on Accounts, or the sidebar on a laptop): banks, their health and Sync now; adding
  statements and CSVs; groups; your categories; **notifications** for this phone (a large payment, a low
  balance, a late salary, a changed regular payment, a consent about to end, a sync or backup that stopped,
  a card payment due) and the weekly summary; the **AI assistant** connection for Claude on your phone;
  exporting your data. By default notifications say what
  happened, without amounts or payees on the lock screen. When something needs a look, Month shows a
  banner that leads here.
- **Your data** (Settings): download every transaction as CSV, or everything (accounts, groups, cards,
  rules) as JSON.
- **Groups**: someone else's money (a child's or a parent's accounts, a business, a person you send money
  to) goes in a group. Its own payments are shown but not counted, and what you send it counts the way you
  choose: spending in its own category, or a transfer.
- **Statements**: add a BRD statement (PDF), a CAMT.053 or OFX file, an Up meal card report (Excel), or a CSV from any bank. A credit card that open banking
  does not share is read from its statements, and an account's history fills in at once instead of over days
  (see [docs/BANKS.md](docs/BANKS.md#statements)).
- **On a laptop**: a sidebar and wide layouts: Month with the chart beside the figures, Activity and
  Recurring as tables, Accounts in three columns, and a payment or a payee opening in a side panel.
  ← and → change month, / searches.
- **Offline**: every screen keeps a copy on the phone, and on Wi-Fi the app saves all months,
  Recurring, Accounts and recent payments ahead of time. Without the server it shows that copy, with a
  banner saying when it was saved; changes wait for the server. Copies older than 14 days are deleted,
  and a revoked phone wipes its copy as soon as it reaches the server.
- **Sort**: unrecognised payees, biggest first. Give each a category, and choose whether its
  name may be shown to AI assistants (keep it off for people and small local shops).

Syncs run twice a day (`bankhub sync`), within the PSD2 limit of about four unattended requests
per account per day. Terminal reports: `bankhub report month`, `bankhub report recurring`.

### Ask an AI assistant

```bash
claude mcp add bankhub -- /path/to/open-banking-hub/.venv/bin/bankhub mcp
```

Tools: `get_sync_status`, `get_balances`, `query_transactions`, `get_spending_summary`,
`get_recurring_payments`, `get_net_worth`, `compare_periods`, `get_credit_cards`, `get_week_summary`, `get_owed`, `get_trips`. Ready-made prompts: *Monthly review*, *Subscription audit*, *Unusual spending*,
*Savings ideas*. The server opens the database read-only and reads only the redacted
tables. Check what an assistant can see with `bankhub inspect-redaction --samples 0`.
Trips reach it numbered and dated, never with their names, so ask by date: *"What did my trip on
12 March cost?"*

From the Claude app on your phone: `bankhub mcp-http` serves the same tools as a custom connector, with
OAuth and a one-time pairing code from Settings → AI assistant. It is the one part you publish, on its
own hostname; see [docs/DEPLOY.md](docs/DEPLOY.md#optional-ai-on-your-phone).

### Your own rules

Categories come from `src/bankhub/data/categories.yaml` (Romanian and international merchants).
Your own rules live in `<data dir>/categories.yaml`, are checked first, and are what the app's
Sort and Activity screens write to. Merchants listed there are shown by name; `category_rules`
set a category without ever naming the payee.

## Backups

`bankhub-backup.timer` takes a nightly, integrity-checked snapshot of everything in the data
directory (14 kept). For an encrypted off-site copy, `deploy/offsite-backup.sh` wraps
[restic](https://restic.net) over SFTP; see [docs/DEPLOY.md](docs/DEPLOY.md). Keep the restic
password somewhere other than the machine itself.

## Deploying with an AI agent

Point it at [AGENTS.md](AGENTS.md); the step-by-step procedure, including what to ask you and what
never to do, is in [.claude/skills/deploy/SKILL.md](.claude/skills/deploy/SKILL.md).

## Development

```bash
uv run pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

All test data is synthetic. A test refuses commits that contain real-looking IBANs, private
hostnames, email addresses or keys. The design is described in [docs/DESIGN.md](docs/DESIGN.md).

## License

[MIT](LICENSE). The PWA update helpers in `src/bankhub/web/static/` come from
[pwa-kit](https://github.com/zandaulion/pwa-kit), also MIT.
