from datetime import date

from bankhub import ledger, queries, redaction, sync

from conftest import session, store, tx

PERSON = "Jane Example"
PERSON_IBAN = "RO49AAAA1B31007593840000"


def _setup(conn):
    sync.register_session(conn, session("Revolut", [("rev-ron", "RON", "CACC"), ("rev-sav", "RON", "SVGS")]))
    sync.register_session(conn, session("ING", [("ing-ron", "RON", "CACC")], session_id="sess-2"))
    pocket = "11111111-1111-4111-8111-111111111111"
    store(conn, "rev-ron", [
        tx("45.20", "2026-10-03", name="Lidl Bucuresti"),
        tx("38.00", "2026-10-04", name="Small Bistro SRL"),
        tx("12.00", "2026-10-05", name="Obscure Trading SRL"),
        tx("200", "2026-10-06", name=PERSON, iban=PERSON_IBAN, text=f"rent for {PERSON}, thanks"),
        tx("500", "2026-10-07", text="To RON Savings"),                      # pocket move, one-sided
        tx("300", "2026-10-08", ref=pocket, text="To RON Holiday"),          # pocket move, paired
        tx("1000", "2026-10-11", debit=False, name="ING top-up", text="Top-up"),
        *[tx(p, d, name="Netflix.com") for p, d in
          [("49.99", "2026-06-27"), ("49.99", "2026-07-27"), ("49.99", "2026-08-27"),
           ("49.99", "2026-09-27"), ("59.20", "2026-10-27")]],
    ])
    store(conn, "rev-sav", [tx("300", "2026-10-08", debit=False, ref=pocket, text="To RON Holiday")])
    store(conn, "ing-ron", [tx("1000", "2026-10-10", name="Own Name", text="Transfer to Revolut")])


def test_clean_layer_classification(conn, rules):
    _setup(conn)
    stats = ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    rows = {(r["booking_date"], r["amount"]): dict(r) for r in conn.execute("SELECT * FROM transactions_clean")}

    assert rows[("2026-10-03", -45.2)]["merchant"] == "Lidl"
    assert rows[("2026-10-03", -45.2)]["category"] == "groceries"
    # Keyword rule: categorized, never named.
    assert rows[("2026-10-04", -38.0)]["merchant"] == "unnamed_merchant"
    assert rows[("2026-10-04", -38.0)]["category"] == "restaurants"
    assert rows[("2026-10-05", -12.0)]["merchant"] == "unknown_merchant"
    assert rows[("2026-10-05", -12.0)]["category"] == "uncategorized"
    person = rows[("2026-10-06", -200.0)]
    assert (person["merchant"], person["counterparty_type"]) == ("individual", "individual")
    assert rows[("2026-10-07", -500.0)]["is_internal_transfer"] == 1
    assert rows[("2026-10-08", -300.0)]["is_internal_transfer"] == 1
    assert rows[("2026-10-08", 300.0)]["is_internal_transfer"] == 1
    # ING -> Revolut top-up matched by amount across institutions.
    assert rows[("2026-10-10", -1000.0)]["is_internal_transfer"] == 1
    assert rows[("2026-10-11", 1000.0)]["is_internal_transfer"] == 1
    assert stats["transfer_pairs"] == 2


def test_clean_layer_has_only_allowlisted_columns(conn):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(transactions_clean)")]
    assert tuple(cols) == ledger.CLEAN_COLUMNS


def test_no_names_or_ibans_reach_the_clean_layer(conn, rules):
    _setup(conn)
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    dump = " ".join(str(v) for r in conn.execute("SELECT * FROM transactions_clean") for v in tuple(r))
    dump += " ".join(str(v) for r in conn.execute("SELECT * FROM recurring_series") for v in tuple(r))
    for secret in (PERSON, "Jane", PERSON_IBAN, "rent for", "Small Bistro", "Obscure", "Own Name"):
        assert secret not in dump
    assert redaction.scan(conn, rules) == []


def test_spending_excludes_own_transfers(conn, rules):
    _setup(conn)
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    # Lidl 45.20 + bistro 38 + obscure 12 + person 200 + Netflix 59.20; no pocket moves, no top-up.
    assert s["total_outflow_ron"] == 354.4
    assert s["total_inflow_ron"] == 0
    assert s["internal_transfers_excluded"]["transactions"] == 5


def test_recurring_subscription_with_price_change(conn, rules):
    _setup(conn)
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    r = queries.recurring_payments(conn)
    netflix = [s for s in r["series"] if s["merchant"] == "Netflix"]
    assert len(netflix) == 1
    s = netflix[0]
    assert s["cadence"] == "monthly" and s["status"] == "active"
    assert s["next_expected"] == "2026-11-26"
    assert s["price_change_pct"] == 18.4


def test_rejected_pair_counts_as_spending_again(conn, rules):
    _setup(conn)
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    d, c = conn.execute("SELECT debit_id, credit_id FROM transfer_pairs WHERE method='amount_match'").fetchone()
    conn.execute("UPDATE transfer_pairs SET confirmed=-1 WHERE debit_id=? AND credit_id=?", (d, c))
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    flags = conn.execute("SELECT is_internal_transfer FROM transactions_clean WHERE id IN (?,?)", (d, c)).fetchall()
    assert [f[0] for f in flags] == [0, 0]


def _kinds(conn):
    return {(r["booking_date"], r["amount"]): dict(r) for r in conn.execute("SELECT * FROM transactions_clean")}


def test_one_offs_auto_and_manual(conn, rules):
    sync.register_session(conn, session("Revolut", [("rev-ron", "RON", "CACC")]))
    store(conn, "rev-ron", [tx("75000", "2026-10-02", name="Notary Office", iban=PERSON_IBAN),
                            tx("120", "2026-10-03", name="Lidl"),
                            tx("900", "2026-10-04", name="Furniture Shop SRL")])
    ledger.rebuild(conn, rules, today=date(2026, 11, 5), one_off_ron=50_000)
    rows = _kinds(conn)
    big = rows[("2026-10-02", -75000.0)]
    assert (big["kind"], big["is_one_off"], big["category"]) == ("one_off", 1, "transfers_out")
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert s["total_outflow_ron"] == 1020.0 and len(s["one_offs"]) == 1
    # By hand: the small one becomes a one-off, the big one is forced back into the totals.
    shop = rows[("2026-10-04", -900.0)]["id"]
    conn.execute("INSERT INTO transaction_overrides(raw_id, one_off, updated_at) VALUES (?,1,'x')", (shop,))
    conn.execute("INSERT INTO transaction_overrides(raw_id, one_off, updated_at) VALUES (?,0,'x')", (big["id"],))
    ledger.rebuild(conn, rules, today=date(2026, 11, 5), one_off_ron=50_000)
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert s["total_outflow_ron"] == 75120.0 and [o["amount_ron"] for o in s["one_offs"]] == [-900.0]


def test_refund_reduces_its_category_and_people_money_is_other_in(conn, rules):
    sync.register_session(conn, session("Revolut", [("rev-ron", "RON", "CACC")]))
    store(conn, "rev-ron", [tx("300", "2026-10-02", name="eMAG"),
                            tx("100", "2026-10-09", debit=False, name="eMAG", text="Refund from eMAG"),
                            tx("50", "2026-10-10", debit=False, name=PERSON, iban=PERSON_IBAN)])
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert s["total_outflow_ron"] == 200.0
    assert [(g["name"], g["outflow_ron"]) for g in s["groups"]] == [("shopping", 200.0)]
    assert (s["income_ron"], s["other_money_in_ron"]) == (0, 50.0)


def test_regular_money_in_from_one_payer_is_income(conn, rules):
    sync.register_session(conn, session("BRD", [("brd-ron", "RON", "CACC")]))
    store(conn, "brd-ron", [tx(a, d, debit=False, name="Employer SRL", iban=PERSON_IBAN)
                            for a, d in [("9000", "2026-07-10"), ("9000", "2026-08-10"), ("9100", "2026-09-10"),
                                         ("9100", "2026-10-09")]])
    ledger.rebuild(conn, rules, today=date(2026, 11, 2))
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert (s["income_ron"], s["other_money_in_ron"]) == (9100.0, 0)
    income = queries.recurring_payments(conn, today=date(2026, 11, 2))["income"]
    assert len(income) == 1 and income[0]["merchant"].startswith("regular income")   # payer never named
    assert "Employer" not in str(income)


def test_card_top_up_is_an_own_transfer(conn, rules):
    sync.register_session(conn, session("Revolut", [("rev-ron", "RON", "CACC")]))
    store(conn, "rev-ron", [tx("500", "2026-10-02", debit=False, text="Top-Up by *1234")])
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    row = next(iter(_kinds(conn).values()))
    assert (row["is_internal_transfer"], row["kind"]) == (1, "internal")


def test_childs_account_allowance_and_exclusion(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("kid", "RON", "CACC")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour, category, subcategory) VALUES (1, 'Kid', 'supported', 'kids', 'allowance')")
    conn.execute("UPDATE accounts SET group_id=1, own_ibans='[]' WHERE uid='kid'")
    kid_id = {"other": {"identification": "kid-revolut-id"}}
    store(conn, "me", [
        tx("50", "2026-10-03", name="KID EXAMPLE", other=kid_id["other"], text="To KID EXAMPLE"),   # matched by amount
        tx("20", "2026-10-20", name="KID EXAMPLE", other=kid_id["other"], text="To KID EXAMPLE"),   # learned name
        tx("40", "2026-10-25", debit=False, name="KID EXAMPLE", other=kid_id["other"], text="half of the bike"),
        tx("100", "2026-10-05", name="Lidl"),
    ])
    store(conn, "kid", [
        tx("50", "2026-10-03", debit=False, name="ME EXAMPLE", text="From ME EXAMPLE"),
        tx("30", "2026-10-04", name="Lidl"),
        tx("40", "2026-10-25", name="ME EXAMPLE", other={"identification": "me-id"}, text="half of the bike"),
    ])
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    rows = {(r["account_alias"], r["booking_date"], r["amount"]): dict(r) for r in conn.execute("SELECT * FROM transactions_clean")}
    me = lambda d, a: rows[("revolut_ron", d, a)]
    assert (me("2026-10-03", -50.0)["category"], me("2026-10-03", -50.0)["subcategory"]) == ("kids", "allowance")
    assert me("2026-10-20", -20.0)["category"] == "kids"                     # no matching credit: known by name
    assert (me("2026-10-25", 40.0)["kind"], me("2026-10-25", 40.0)["subcategory"]) == ("other_in", "returned")
    assert all(r["kind"] == "dependent" and r["is_internal_transfer"] == 0
               for k, r in rows.items() if k[0] == "revolut_ron_2")
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert s["total_outflow_ron"] == 170.0          # 100 Lidl + 50 + 20 allowance; the kid's own Lidl is not counted
    assert s["other_money_in_ron"] == 40.0
    assert "KID" not in str(s) and "EXAMPLE" not in str(s)
    conn.executemany("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                     " SELECT id, '2026-11-01', 'ITAV', ?, 'RON' FROM accounts WHERE uid=?", [(100000, "me"), (5000, "kid")])
    b = queries.balances(conn)
    assert (b["total_ron"], b["dependent_total_ron"]) == (1000.0, 50.0)


def _two_people(conn, rules, **alpha):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("a", "RON", "CACC"), ("b", "RON", "CACC")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour) VALUES (1, 'Alpha', 'supported')")
    for col, value in alpha.items():
        conn.execute(f"UPDATE account_groups SET {col}=? WHERE id=1", (value,))
    conn.execute("INSERT INTO account_groups(id, name, behaviour, category, subcategory) VALUES (2, 'Beta', 'supported', 'kids', 'allowance')")
    conn.execute("UPDATE accounts SET group_id=1, own_ibans='[]' WHERE uid='a'")
    conn.execute("UPDATE accounts SET group_id=2, own_ibans='[]' WHERE uid='b'")
    store(conn, "me", [tx("60", "2026-10-03", name="PERSON ALPHA", other={"identification": "alpha-id"}, text="To PERSON ALPHA"),
                       tx("25", "2026-10-08", debit=False, name="PERSON ALPHA", other={"identification": "alpha-id"}, text="back"),
                       tx("70", "2026-10-04", name="PERSON BETA", other={"identification": "beta-id"}, text="To PERSON BETA"),
                       tx("30", "2026-10-20", name="PERSON BETA", other={"identification": "beta-id"}, text="To PERSON BETA")])
    store(conn, "a", [tx("60", "2026-10-03", debit=False, name="ME", text="From ME"),
                      tx("25", "2026-10-08", name="ME", text="back")])
    store(conn, "b", [tx("70", "2026-10-04", debit=False, name="ME", text="From ME"),
                      tx("30", "2026-10-20", debit=False, name="ME", text="From ME")])
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    return {(r["booking_date"], r["amount"]): dict(r) for r in
            conn.execute("SELECT * FROM transactions_clean WHERE account_alias='revolut_ron'")}


def test_each_group_has_its_own_category(conn, rules):
    rows = _two_people(conn, rules, category="family", subcategory="parents", money_back="reduce")
    assert (rows[("2026-10-03", -60.0)]["category"], rows[("2026-10-03", -60.0)]["subcategory"]) == ("family", "parents")
    assert rows[("2026-10-08", 25.0)]["kind"] == "refund"            # money back reduces the group's category
    assert rows[("2026-10-04", -70.0)]["category"] == "kids"
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert s["total_outflow_ron"] == 135.0                           # 60 - 25 + 70 + 30
    groups = {g["group_id"]: g["n"] for g in conn.execute("SELECT group_id, count(*) AS n FROM transaction_groups GROUP BY 1")}
    assert groups == {1: 2, 2: 2}


def test_separate_group_is_a_transfer(conn, rules):
    rows = _two_people(conn, rules, behaviour="separate", sent_as="transfer")
    assert {rows[k]["kind"] for k in [("2026-10-03", -60.0), ("2026-10-08", 25.0)]} == {"internal"}
    s = queries.spending_summary(conn, date_from="2026-10-01", date_to="2026-10-31")
    assert s["total_outflow_ron"] == 100.0 and s["other_money_in_ron"] == 0


def test_a_move_between_a_groups_pockets_is_not_my_transfer(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("kid", "RON", "CACC"),
                                                    ("kid-pocket", "RON", "SVGS")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour) VALUES (1, 'Kid', 'supported')")
    conn.execute("UPDATE accounts SET group_id=1, own_ibans='[]' WHERE uid IN ('kid', 'kid-pocket')")
    store(conn, "me", [tx("12", "2026-08-09", name="Example Cafe")])
    store(conn, "kid", [tx("12", "2026-08-10", text="To RON Trips", ref="shared-1")])
    store(conn, "kid-pocket", [tx("12", "2026-08-10", debit=False, text="To RON Trips", ref="shared-1")])
    ledger.rebuild(conn, rules, today=date(2026, 9, 1))
    mine = conn.execute("SELECT kind, category FROM transactions_clean WHERE account_alias='revolut_ron'").fetchone()
    assert mine["kind"] == "spending" and mine["category"] != "family"


def test_a_chance_amount_match_does_not_put_someone_in_a_group(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("kid", "RON", "CACC")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour, category) VALUES (1, 'Kid', 'supported', 'kids')")
    conn.execute("UPDATE accounts SET group_id=1, own_ibans='[]' WHERE uid='kid'")
    partner = {"identification": "partner-id"}
    store(conn, "me", [tx("50", "2026-10-02", name="PARTNER EXAMPLE", other=partner)] +
          [tx(str(100 + i), f"2026-10-{10 + i}", name="PARTNER EXAMPLE", other=partner) for i in range(5)])
    store(conn, "kid", [tx("50", "2026-10-02", name="Lidl")])          # the child happened to spend 50 that day
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    cats = {r["category"] for r in conn.execute("SELECT category FROM transactions_clean WHERE account_alias='revolut_ron'")}
    assert "kids" not in cats
    assert conn.execute("SELECT count(*) FROM transaction_groups").fetchone()[0] == 0


def test_a_card_payment_never_joins_a_group(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("kid", "RON", "CACC")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour, category) VALUES (1, 'Kid', 'supported', 'kids')")
    conn.execute("UPDATE accounts SET group_id=1, own_ibans='[]' WHERE uid='kid'")
    store(conn, "me", [tx("5", "2026-11-16", name="Lime*ride Ab12")])                  # a card payment
    store(conn, "kid", [tx("5", "2026-11-17", debit=False, name="ME EXAMPLE", text="From ME EXAMPLE")])
    ledger.rebuild(conn, rules, today=date(2026, 11, 20))
    row = conn.execute("SELECT kind, category FROM transactions_clean WHERE account_alias='revolut_ron'").fetchone()
    assert row["category"] != "kids"


def test_owner_names_decide_for_a_group(conn, rules):
    """A person with no linked account (a partner) is a group by name; a wrongly matched name is taken out."""
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour, category, subcategory, payees, ignored)"
                 " VALUES (1, 'Partner', 'supported', 'family', 'household', '[\"Partner  Example\"]', '[]')")
    other = {"identification": "x"}
    store(conn, "me", [tx("300", "2026-10-02", name="PARTNER EXAMPLE", other=other),
                       tx("40", "2026-10-03", name="Someone Else", other=other)])
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    cat = lambda amount: conn.execute("SELECT category, subcategory FROM transactions_clean WHERE amount=?", (amount,)).fetchone()
    assert tuple(cat(-300.0)) == ("family", "household") and cat(-40.0)["category"] != "family"
    conn.execute("UPDATE account_groups SET ignored='[\"partner example\"]'")
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    assert cat(-300.0)["category"] != "family"


def test_a_bank_labelled_charge_is_not_matched_to_a_similar_credit(conn, rules):
    sync.register_session(conn, session("BRD", [("brd", "RON", "CACC")]))
    sync.register_session(conn, session("Revolut", [("rev", "RON", "CACC")], session_id="sess-2"))
    store(conn, "brd", [tx("14.24", "2026-09-30", text="Plata dobanda limita credit|Automat|OP 123|Dl Example")])
    store(conn, "rev", [tx("14.14", "2026-10-01", debit=False, text="Payment from a friend")])
    store(conn, "brd", [tx("500", "2026-10-05", text="Utilizare POS comerciant|Card/Terminale|OP 1|Card nr....1234|Shop")])
    store(conn, "rev", [tx("500", "2026-10-06", debit=False, text="From someone")])      # an unlabelled pair still matches
    ledger.rebuild(conn, rules, today=date(2026, 11, 5))
    rows = {(r["account_alias"], abs(r["amount"])): r["is_internal_transfer"] for r in conn.execute("SELECT * FROM transactions_clean")}
    assert rows[("brd_ron", 14.24)] == 0 and rows[("revolut_ron", 14.14)] == 0


def test_net_worth_is_worked_back_from_the_latest_balance(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("kid", "RON", "CACC")]))
    conn.execute("INSERT INTO account_groups(id, name, behaviour) VALUES (1, 'Kid', 'supported')")
    conn.execute("UPDATE accounts SET group_id=1 WHERE uid='kid'")
    # Six payments a month from June, then October's and November's: a busy account with no gaps.
    store(conn, "me", [tx("10", f"2026-{m:02d}-{d:02d}") for m in range(6, 10) for d in range(1, 7)]
          + [tx("100", "2026-10-15"), tx("50", "2026-11-10", debit=False)] + [tx("1", f"2026-10-{d:02d}") for d in range(1, 6)])
    store(conn, "kid", [tx("5", "2026-10-03")])
    conn.executemany("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                     " SELECT id, '2026-11-20T06:00:00+00:00', 'ITAV', ?, 'RON' FROM accounts WHERE uid=?", [(100000, "me"), (9900, "kid")])
    ledger.rebuild(conn, rules, today=date(2026, 11, 20))
    nw = {p["month"]: p["net_worth_ron"] for p in queries.net_worth_history(conn, months=6, today=date(2026, 11, 20))["months"]}
    assert nw["2026-11"] == 1000.0
    assert nw["2026-10"] == 950.0                       # before November's +50
    assert nw["2026-09"] == 1055.0                      # before October's 100 and five 1s
    assert min(nw) == "2026-06"                         # the history covers every month from June


def test_net_worth_starts_after_a_gap_and_counts_a_card_from_its_first_statement(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC")]))
    store(conn, "me", [tx("10", f"2026-{m:02d}-{d:02d}") for m in (6, 7, 9, 10) for d in range(1, 7)])   # August is missing
    conn.execute("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                 " SELECT id, '2026-10-31T06:00:00+00:00', 'ITAV', 100000, 'RON' FROM accounts")
    from bankhub import statements
    from statement_fixture import statement
    statements.store_statement(conn, statements.parse_brd_card(statement("RO00TEST0000000000000001")))
    ledger.rebuild(conn, rules, today=date(2026, 10, 31))
    points = queries.net_worth_history(conn, months=6, today=date(2026, 10, 31))["months"]
    assert [p["month"] for p in points] == ["2026-09", "2026-10"]          # nothing across the gap
    assert points[-1]["cards_ron"] == -9849.84 and points[-1]["net_worth_ron"] == round(1000 - 9849.84, 2)
    assert points[0]["cards_ron"] == 0                                      # the card's first statement ends in October


def test_a_quiet_account_does_not_hold_net_worth_back(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC"), ("eur", "EUR", "CACC")]))
    store(conn, "me", [tx("10", f"2026-{m:02d}-{d:02d}") for m in range(6, 11) for d in range(1, 7)])
    store(conn, "eur", [tx("20", "2026-09-10", currency="EUR")])            # one payment, in September
    conn.execute("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                 " SELECT id, '2026-10-31T06:00:00+00:00', 'ITAV', 10000, currency FROM accounts")
    ledger.rebuild(conn, rules, today=date(2026, 10, 31))
    assert queries.net_worth_history(conn, months=6, today=date(2026, 10, 31))["from"] == "2026-06"


def test_a_balance_reported_with_and_without_the_overdraft_counts_only_own_money(conn, rules):
    sync.register_session(conn, session("BRD", [("cur", "RON", "CACC")]))
    store(conn, "cur", [tx("10", f"2026-11-{d:02d}") for d in range(1, 7)])
    old, new = "2026-11-19T06:00:00+00:00", "2026-11-20T06:00:00+00:00"
    # Each type twice, the second time plus a 5,000 overdraft; an older sync without it must not matter.
    conn.executemany("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                     " SELECT id, ?, ?, ?, 'RON' FROM accounts",
                     [(old, "XPCD", 90000), (new, "XPCD", 120000), (new, "XPCD", 620000),
                      (new, "OTHR", 100000), (new, "OTHR", 600000)])
    ledger.rebuild(conn, rules, today=date(2026, 11, 20))
    b = queries.balances(conn)
    assert b["total_ron"] == 1000.0 and b["accounts"][0]["overdraft"] == 5000.0
    nw = queries.net_worth_history(conn, months=1, today=date(2026, 11, 20))["months"]
    assert nw[-1]["net_worth_ron"] == 1000.0
    # Using the overdraft shows as money owed.
    conn.executemany("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                     " SELECT id, '2026-11-21T06:00:00+00:00', 'OTHR', ?, 'RON' FROM accounts", [(-20000,), (480000,)])
    assert queries.balances(conn)["total_ron"] == -200.0


def test_an_account_with_one_balance_has_no_overdraft(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC")]))
    conn.execute("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                 " SELECT id, '2026-11-20T06:00:00+00:00', 'ITAV', 100000, 'RON' FROM accounts")
    acc = queries.balances(conn)["accounts"][0]
    assert acc["amount"] == 1000.0 and "overdraft" not in acc


def test_owed_is_the_overdraft_in_use_plus_cards_at_each_month_end(conn, rules):
    sync.register_session(conn, session("BRD", [("cur", "RON", "CACC")]))
    store(conn, "cur", [tx("10", f"2026-{m:02d}-{d:02d}") for m in (10, 11) for d in range(1, 7)]
          + [tx("1000", "2026-11-10", debit=False)])
    conn.execute("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                 " SELECT id, '2026-11-20T06:00:00+00:00', 'OTHR', -20000, 'RON' FROM accounts")
    from bankhub import statements
    from statement_fixture import statement
    statements.store_statement(conn, statements.parse_brd_card(statement("RO00TEST0000000000000001")))
    store(conn, "cur", [tx("30", "2026-11-19", status="PDNG")])
    ledger.rebuild(conn, rules, today=date(2026, 11, 20))
    ends = {"2026-09": "2026-09-30", "2026-10": "2026-10-31", "2026-11": "2026-11-20"}
    owed = queries.owed_history(conn, ends, today=date(2026, 11, 20))
    assert owed["2026-09"] is None                                      # before the history is complete
    assert owed["2026-10"] == {"owed_ron": round(1140 + 9849.84, 2), "overdraft_ron": 1140.0, "cards_ron": 9849.84}
    assert owed["2026-11"]["overdraft_ron"] == 200.0
    # A blocked payment not in the balance yet counts when blocked payments are shown.
    assert queries.owed_history(conn, ends, pending=True, today=date(2026, 11, 20))["2026-11"]["overdraft_ron"] == 230.0


def test_the_month_in_progress_shows_bills_still_due_and_card_purchases_not_in_yet(conn, rules):
    from bankhub import statements
    from bankhub.web import data
    from statement_fixture import statement
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC")]))
    store(conn, "me", [tx("49.99", f"2026-{m:02d}-05", name="Netflix") for m in (7, 8, 9, 10)])
    statements.store_statement(conn, statements.parse_brd_card(statement("RO00TEST0000000000000001")))
    today = date(2026, 11, 3)
    ledger.rebuild(conn, rules, today=today)
    c = data.still_to_come(conn, data.periods.Months(), "2026-11", today)
    assert [b["merchant"] for b in c["bills"]] == ["Netflix"] and c["bills_ron"] == 49.99
    card = c["cards"][0]
    assert (card["since"], card["days"]) == ("2026-11-01", 3)           # the statement ended on 25 October
    assert card["estimate_ron"] > 0 and c["total_ron"] == round(c["bills_ron"] + card["estimate_ron"], 2)


def test_left_over_that_paid_down_the_debt_is_not_spare():
    from bankhub.web import data
    owed = lambda x: {"owed_ron": x, "overdraft_ron": x, "cards_ron": 0.0}
    trend = [{"income_ron": 100.0, "outflow_ron": 90.0, "committed_ron": 0.0, "owed": None},
             {"income_ron": 100.0, "outflow_ron": 120.0, "committed_ron": 0.0, "owed": owed(300.0)},
             {"income_ron": 200.0, "outflow_ron": 100.0, "committed_ron": 0.0, "owed": owed(220.0)},   # 80 of 100 went to debt
             {"income_ron": 200.0, "outflow_ron": 100.0, "committed_ron": 30.0, "owed": owed(50.0)},   # capped at what was left
             {"income_ron": 100.0, "outflow_ron": 50.0, "committed_ron": 0.0, "owed": owed(70.0)}]    # the debt grew
    data.paid_down(trend)
    assert [t["paid_down_ron"] for t in trend] == [0.0, 0.0, 80.0, 70.0, 0.0]


def test_money_from_a_person_given_a_spending_category_is_money_back(conn, rules):
    sync.register_session(conn, session("Revolut", [("me", "RON", "CACC")]))
    store(conn, "me", [tx("80", "2026-12-15", debit=False, name="Jane Example", iban="RO49AAAA1B31007593840000"),
                       tx("90", "2026-12-15", debit=False, name="John Example", iban="RO49AAAA1B31007593840000")])
    ledger.rebuild(conn, rules, today=date(2026, 12, 16))
    ids = {r["amount"]: r["id"] for r in conn.execute("SELECT id, amount FROM transactions_clean")}
    conn.executemany("INSERT INTO transaction_overrides(raw_id, category, subcategory, updated_at) VALUES (?, ?, NULL, '')",
                     [(ids[80.0], "restaurants"), (ids[90.0], "money_in")])
    ledger.rebuild(conn, rules, today=date(2026, 12, 16))
    got = {r["amount"]: (r["kind"], r["category"]) for r in conn.execute("SELECT amount, kind, category FROM transactions_clean")}
    assert got[80.0] == ("refund", "restaurants")       # nets against restaurants
    assert got[90.0] == ("other_in", "money_in")        # still just money in


def test_parts_are_carved_out_of_the_payment_and_never_from_money_in(conn, rules):
    sync.register_session(conn, session("BRD", [("cur", "RON", "CACC")]))
    store(conn, "cur", [tx("1000", "2026-12-16", text="ATM CASH WITHDRAWAL"), tx("300", "2026-12-16", debit=False, name="Jane Example")])
    ledger.rebuild(conn, rules, today=date(2026, 12, 17))
    atm, back = (r[0] for r in conn.execute("SELECT id FROM transactions_raw ORDER BY amount_minor"))
    conn.executemany("INSERT INTO transaction_splits(raw_id, position, amount_minor, category, subcategory, note, updated_at)"
                     " VALUES (?, ?, ?, ?, ?, ?, '')",
                     [(atm, 0, 40000, "home", "improvements", "paint"), (atm, 1, 30000, "education", "tutoring", None),
                      (back, 0, 10000, "home", None, None)])
    ledger.rebuild(conn, rules, today=date(2026, 12, 17))
    rows = conn.execute("SELECT raw_id, amount, amount_ron, category FROM transactions_clean ORDER BY raw_id, amount").fetchall()
    got = [(r["raw_id"] == atm, r["amount"], r["amount_ron"], r["category"]) for r in rows]
    assert sorted(got) == sorted([(True, -400.0, -400.0, "home"), (True, -300.0, -300.0, "education"),
                                  (True, -300.0, -300.0, "cash"), (False, 300.0, 300.0, "money_in")])


def test_a_card_repayment_since_the_statement_brings_down_what_is_owed(conn, rules):
    import json
    from bankhub import statements
    from statement_fixture import statement
    sync.register_session(conn, session("BRD", [("cur", "RON", "CACC")]))
    store(conn, "cur", [tx("10", f"2026-{m:02d}-{d:02d}") for m in (10, 11) for d in range(1, 7)])
    conn.execute("INSERT INTO balance_snapshots(account_id, fetched_at, balance_type, amount_minor, currency)"
                 " SELECT id, '2026-11-20T06:00:00+00:00', 'OTHR', 100000, 'RON' FROM accounts")
    statements.store_statement(conn, statements.parse_brd_card(statement("RO00TEST0000000000000001")))
    card_iban = json.loads(conn.execute("SELECT own_ibans FROM accounts WHERE source = 'statement'").fetchone()[0])[0]
    # Paid 3,000 to the card on 28 October, after its statement of 25 October.
    store(conn, "cur", [tx("3000", "2026-10-28", name="Card", iban=card_iban)])
    ledger.rebuild(conn, rules, today=date(2026, 11, 20))
    assert conn.execute("SELECT kind FROM transactions_clean WHERE round(amount) = -3000").fetchone()[0] == "internal"
    ends = {"2026-10": "2026-10-31", "before": "2026-10-27"}
    owed = queries.owed_history(conn, ends, today=date(2026, 11, 20))
    assert owed["before"]["cards_ron"] == 9849.84                   # the statement, before the payment
    assert owed["2026-10"]["cards_ron"] == round(9849.84 - 3000, 2)  # counted once, not twice


def test_a_blocked_move_between_own_accounts_is_left_out_while_still_blocked(conn, rules):
    from conftest import session, store, tx
    sync.register_session(conn, session("Revolut", [("rev-ron", "RON", "CACC")]))
    store(conn, "rev-ron", [tx("300", "2026-12-30", debit=False, text="Top-up by *1234", status="PDNG"),
                            tx("20", "2026-12-30", name="Lidl", status="PDNG")])
    ledger.rebuild(conn, rules)
    got = {r["merchant"] or r["kind"]: (r["kind"], r["is_internal_transfer"]) for r in conn.execute(
        "SELECT merchant, kind, is_internal_transfer FROM transactions_clean")}
    assert ("internal", 1) in got.values()
    assert sum(v[1] for v in got.values()) == 1
