"""
Track M2 Unit Tests: Stateful CSV Intake, Exact Integer-Cent Tie-Outs,
Statement Continuity, Within-Batch Repeats vs. Cross-Batch Dedupe,
Transfer Pairing, Guardrail Engine, and Open US Merchant Pack.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from local_cpa.guardrails import (
    detect_guardrails,
    is_auto_approve_blocked,
    load_merchant_pack,
    lookup_merchant_pack,
    normalize_payee,
)
from local_cpa.ledger import SCHEDULE_C_ACCOUNTS, _utc_now_iso
from local_cpa.smb_intake import (
    apply_waterfall_suggestions,
    compute_txn_fingerprint,
    import_bank_csv,
    list_import_batches,
    pair_transfers,
)
from local_cpa.workspaces import (
    _firm_db_for,
    add_bank_account,
    create_workspace,
    open_firm_db,
    open_workspace_ledger,
    open_workspace_ledger_ro,
)


class TestMerchantPack(unittest.TestCase):
    def test_pack_size_schema_and_valid_schedule_c_codes(self) -> None:
        pack = load_merchant_pack()
        self.assertGreaterEqual(len(pack), 120, f"Expected >= 120 merchants, got {len(pack)}")

        valid_codes = {code for code, _, _, _ in SCHEDULE_C_ACCOUNTS}
        seen_patterns: set[str] = set()
        for entry in pack:
            self.assertIn("pattern", entry)
            self.assertIn("match_type", entry)
            self.assertIn("account_code", entry)
            self.assertIn("merchant_name", entry)
            self.assertIn("note", entry)
            self.assertIn("is_tpso", entry)
            self.assertIn(entry["match_type"], ("startswith", "contains"))
            self.assertIn(entry["account_code"], valid_codes, f"Invalid account_code in {entry}")
            self.assertIsInstance(entry["is_tpso"], bool)
            self.assertNotIn(entry["pattern"], seen_patterns, f"Duplicate pattern: {entry['pattern']}")
            seen_patterns.add(entry["pattern"])

    def test_ubiquitous_merchant_mappings_and_specificity(self) -> None:
        cases = [
            ("META ADS 12345", "6080"),
            ("GOOGLE ADS 892-111", "6080"),
            ("LINKEDIN ADS", "6080"),
            ("MAILCHIMP", "6080"),
            ("SHELL57444 AUSTIN TX", "6090"),
            ("CHEVRON STATION", "6090"),
            ("EXXONMOBIL", "6090"),
            ("BP OIL", "6090"),
            ("LOVE'S TRAVEL STOP", "6090"),
            ("AUTOZONE", "6090"),
            ("O'REILLY AUTO PARTS", "6090"),
            ("JIFFY LUBE", "6090"),
            ("HISCOX INSURANCE", "6150"),
            ("NEXT INSURANCE", "6150"),
            ("THE HARTFORD", "6150"),
            ("STAPLES", "6180"),
            ("OFFICE DEPOT", "6180"),
            ("FEDEX OFFICE PRINT", "6180"),
            ("UNITED RENTALS", "6201"),
            ("SUNBELT RENTALS", "6201"),
            ("U-HAUL MOVING", "6201"),
            ("REGUS MANAGEMENT", "6202"),
            ("WEWORK", "6202"),
            ("THE HOME DEPOT AUSTIN TX", "6220"),
            ("FERGUSON ENTERPRISES", "6220"),
            ("GRAINGER", "6220"),
            ("ULINE SHIP SUPPLIES", "6220"),
            ("SHERWIN-WILLIAMS", "6220"),
            ("HARBOR FREIGHT TOOLS", "6220"),
            ("DELTA AIR LINES", "6241"),
            ("UNITED AIRLINES", "6241"),
            ("UBER TRIP HELP.UBER.COM", "6241"),
            ("MARRIOTT COURTYARD", "6241"),
            ("HILTON HOTELS", "6241"),
            ("AMTRAK", "6241"),
            ("STARBUCKS COFFEE", "6242"),
            ("CHIPOTLE MEXICAN GRILL", "6242"),
            ("UBER EATS SAN FRANCISCO", "6242"),
            ("DOORDASH", "6242"),
            ("VERIZON WIRELESS", "6250"),
            ("AT&T FIBER", "6250"),
            ("COMCAST BUSINESS", "6250"),
            ("PG&E UTILITY", "6250"),
            ("WASTE MANAGEMENT", "6250"),
            ("ADOBE CREATIVE CLOUD", "6271"),
            ("GOOGLE WORKSPACE", "6271"),
            ("AMAZON WEB SERVICES", "6271"),
            ("GITHUB INC", "6271"),
            ("OPENAI CHATGPT", "6271"),
            ("ANTHROPIC CLAUDE.AI", "6271"),
            ("SHOPIFY SUBSCRIPTION", "6271"),
            ("1PASSWORD", "6271"),
            ("DOCUSIGN", "6271"),
            ("USPS PO", "6273"),
            ("UPS STORE", "6273"),
            ("FEDEX EXPRESS", "6273"),
            ("PIRATE SHIP", "6273"),
            ("AICPA DUES", "6274"),
            ("NAEA MEMBERSHIP", "6274"),
            ("STATE BAR OF CALIFORNIA", "6274"),
        ]
        for payee, expected_code in cases:
            hit = lookup_merchant_pack(payee)
            self.assertIsNotNone(hit, f"Expected merchant pack match for {payee!r}")
            assert hit is not None
            self.assertEqual(
                hit["account_code"],
                expected_code,
                f"Wrong account_code for {payee!r}: got {hit['account_code']} ({hit['merchant_name']}), want {expected_code}",
            )

        # Anti-false-positive boundary checks (short patterns must not match inside unrelated words)
        for non_match in ("UPSTART LENDING", "TRAVIS CONSULTING", "LAWSUIT SETTLEMENT", "SEASHELL BOUTIQUE", "HUBERT DESIGN"):
            self.assertIsNone(
                lookup_merchant_pack(non_match),
                f"Unexpected false positive for {non_match!r}: {lookup_merchant_pack(non_match)}",
            )


class TestGuardrails(unittest.TestCase):
    def test_normalize_payee_strips_pos_noise_dates_cards_stores_phones(self) -> None:
        self.assertEqual(
            normalize_payee("PURCHASE AUTHORIZED ON 03/14 HOME DEPOT #0612 AUSTIN TX XXXX4321"),
            "HOME DEPOT AUSTIN TX",
        )
        self.assertEqual(
            normalize_payee("SQ *BLUE BOTTLE COFFEE STORE 0412 800-555-1212"),
            "BLUE BOTTLE COFFEE",
        )
        self.assertEqual(
            normalize_payee("CHECKCARD 0415 STARBUCKS #1234 SEATTLE WA"),
            "STARBUCKS SEATTLE WA",
        )
        self.assertEqual(
            normalize_payee("POS DEBIT TST* JOE'S TACOS 01/15/2026"),
            "JOE'S TACOS",
        )
        self.assertEqual(
            normalize_payee("ACH DEBIT GUSTO PAY 2026-01-31"),
            "GUSTO PAY",
        )
        self.assertEqual(
            normalize_payee("PAYPAL *ADOBE CREATIVE 888-555-0199"),
            "ADOBE CREATIVE",
        )

    def test_auto_approve_blocklist(self) -> None:
        blocked_samples = [
            ("AMZN MKTP US", "AMZN MKTP US*1A2B3C"),
            ("AMAZON.COM", "AMAZON.COM*9988"),
            ("COSTCO WHSE", "COSTCO WHSE #0412"),
            ("WALMART", "WM SUPERCENTER #1234"),
            ("TARGET", "TARGET T-1042"),
            ("SAM'S CLUB", "SAM'S CLUB #4421"),
            ("VENMO PAYMENT", "VENMO PAYMENT"),
            ("ZELLE TO JOHN DOE", "ZELLE TO JOHN DOE"),
            ("CASH APP", "CASH APP*JANE"),
            ("CHECK", "CHECK #1042"),
            ("ATM WITHDRAWAL", "ATM WITHDRAWAL CHASE"),
            ("GUSTO PAY", "ACH DEBIT GUSTO PAY 1234"),
            ("ADP PAYROLL FEES", "ADP PAYROLL FEES"),
            ("PAYCHEX", "PAYCHEX TPS"),
            ("RIPPLING", "RIPPLING PAYROLL"),
            ("SBA EIDL LOAN", "SBA EIDL LOAN PMT"),
            ("BLUEVINE", "BLUEVINE LINE"),
            ("IRS USATAXPYMT", "IRS USATAXPYMT"),
            ("EFTPS", "EFTPS FEDERAL TAX"),
            ("FRANCHISE TAX BOARD", "CA FRANCHISE TAX BOARD"),
            ("CHASE AUTOPAY", "CHASE CREDIT CRD AUTOPAY"),
            ("AMEX EPAYMENT", "AMEX EPAYMENT ACH PMT"),
            ("ONLINE TRANSFER TO SAV", "ONLINE TRANSFER TO SAV"),
            ("PAYMENT THANK YOU", "PAYMENT THANK YOU - WEB"),
            ("STRIPE PAYOUT", "STRIPE TRANSFER"),
            ("SHOPIFY PAYOUT", "SHOPIFY PAYOUT"),
            ("SQUARE INC", "SQUARE INC DEPOSIT"),
            ("TOAST DEPOSIT", "TOAST PAYOUT"),
        ]
        for norm, raw in blocked_samples:
            blocked, reason = is_auto_approve_blocked(norm, raw)
            self.assertTrue(blocked, f"Expected blocked=True for {norm!r} / {raw!r}")
            self.assertTrue(len(reason) > 0)

        allowed_samples = [
            ("STARBUCKS SEATTLE WA", "CHECKCARD 0415 STARBUCKS #1234 SEATTLE WA"),
            ("BLUE BOTTLE COFFEE", "SQ *BLUE BOTTLE COFFEE"),
            ("JOE'S TACOS", "TST* JOE'S TACOS"),
            ("AMAZON WEB SERVICES", "AMAZON WEB SERVICES"),
            ("HOME DEPOT AUSTIN TX", "HOME DEPOT #0612 AUSTIN TX"),
            ("ADOBE CREATIVE CLOUD", "ADOBE CREATIVE CLOUD"),
        ]
        for norm, raw in allowed_samples:
            blocked, _ = is_auto_approve_blocked(norm, raw)
            self.assertFalse(blocked, f"Unexpected block for {norm!r} / {raw!r}")

    def test_detect_guardrails_all_seven_rules(self) -> None:
        # 1. Transfer / card payment
        g_xfer = detect_guardrails("CHASE CREDIT CRD AUTOPAY", "CHASE CREDIT CRD AUTOPAY", -600_00, "checking")
        self.assertIn("transfer_or_card_payment", g_xfer["flags"])
        self.assertEqual(g_xfer["suggested_account_code"], "1099")
        self.assertTrue(g_xfer["auto_approve_blocked"])
        self.assertFalse(g_xfer["de_minimis_flag"])

        # 2. Net processor deposit (positive inflow)
        g_proc = detect_guardrails("STRIPE TRANSFER", "STRIPE TRANSFER", 971_00, "checking")
        self.assertIn("net_processor_deposit", g_proc["flags"])
        self.assertIn("1099_k_gross_up_check", g_proc["flags"])
        self.assertEqual(g_proc["suggested_account_code"], "4010")
        self.assertTrue(g_proc["auto_approve_blocked"])
        self.assertIn("1099-K", g_proc["explanation"])

        # 3. Tax authority outflow
        g_tax = detect_guardrails("IRS USATAXPYMT", "IRS USATAXPYMT", -3500_00, "checking")
        self.assertIn("tax_payment_equity", g_tax["flags"])
        self.assertEqual(g_tax["suggested_account_code"], "3300")
        self.assertTrue(g_tax["auto_approve_blocked"])
        self.assertFalse(g_tax["de_minimis_flag"], "Tax outflows must not trigger de minimis asset flag")

        # 4. Payroll split required
        g_pay = detect_guardrails("ACH DEBIT GUSTO PAY", "GUSTO PAY", -4200_00, "checking")
        self.assertIn("payroll_split_required", g_pay["flags"])
        self.assertIsNone(g_pay["suggested_account_code"])
        self.assertTrue(g_pay["auto_approve_blocked"])
        self.assertFalse(g_pay["de_minimis_flag"], "Payroll outflows must not trigger de minimis asset flag")

        # 5. Loan principal/interest split
        g_loan = detect_guardrails("SBA EIDL LOAN PMT", "SBA EIDL LOAN PMT", -1200_00, "checking")
        self.assertIn("loan_principal_interest_split", g_loan["flags"])
        self.assertTrue(g_loan["auto_approve_blocked"])
        self.assertIn("2500", g_loan["explanation"])
        self.assertIn("6162", g_loan["explanation"])

        # 6. Ambiguous retailer / P2P
        g_amb = detect_guardrails("AMZN MKTP US*1234", "AMZN MKTP US", -149_99, "credit_card")
        self.assertIn("ambiguous_payee_review_required", g_amb["flags"])
        self.assertTrue(g_amb["auto_approve_blocked"])

        # 7. De minimis > $2,500 capitalization review (Treas. Reg. § 1.263(a)-1(f))
        g_dm_hit = detect_guardrails("HOME DEPOT #0612", "HOME DEPOT", -2500_01, "credit_card")
        self.assertIn("de_minimis_2500_review", g_dm_hit["flags"])
        self.assertTrue(g_dm_hit["de_minimis_flag"])
        self.assertIn("1.263(a)-1(f)", g_dm_hit["explanation"])

        g_dm_miss = detect_guardrails("HOME DEPOT #0612", "HOME DEPOT", -2500_00, "credit_card")
        self.assertNotIn("de_minimis_2500_review", g_dm_miss["flags"])
        self.assertFalse(g_dm_miss["de_minimis_flag"])

        # Transfer >= $2,500 must NOT trigger de minimis flag
        g_xfer_big = detect_guardrails("AMEX EPAYMENT", "AMEX EPAYMENT", -5000_00, "checking")
        self.assertIn("transfer_or_card_payment", g_xfer_big["flags"])
        self.assertFalse(g_xfer_big["de_minimis_flag"])


class TestSmbIntake(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.slug = "apex-plumbing"
        create_workspace(
            self.slug,
            "Apex Plumbing & Drain LLC",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.checking = add_bank_account(
            self.slug,
            account_code="1010",
            institution="Chase",
            last4="1001",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=10000_00,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        self.cc_pos_out = add_bank_account(
            self.slug,
            account_code="2110",
            institution="Amex",
            last4="2002",
            kind="credit_card",
            sign_convention="positive_outflow",
            opening_balance_cents=1000_00,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        self.cc_split = add_bank_account(
            self.slug,
            account_code="2120",
            account_name="Capital One Spark Card",
            institution="Capital One",
            last4="3003",
            kind="credit_card",
            sign_convention="split_dr_cr",
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_checking_tie_out_and_mismatch(self) -> None:
        csv_data = (
            "Date,Description,Amount\n"
            "2026-01-05,STRIPE TRANSFER,971.00\n"
            "2026-01-08,HOME DEPOT #0612,-425.50\n"
            "2026-01-12,VERIZON WIRELESS,-89.99\n"
        ).encode("utf-8")
        # Opening 10000.00 + 971.00 - 425.50 - 89.99 = 10455.51
        res = import_bank_csv(
            self.slug,
            self.checking["id"],
            csv_data,
            filename="jan_checking.csv",
            opening_balance_cents=10000_00,
            closing_balance_cents=10455_51,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        self.assertTrue(res["reconciled_tie_out"])
        self.assertEqual(res["variance_cents"], 0)
        self.assertEqual(res["computed_closing_cents"], 10455_51)
        self.assertEqual(res["rows_in_csv"], 3)
        self.assertEqual(res["rows_inserted"], 3)
        self.assertEqual(res["continuity_status"], "first_statement")
        self.assertFalse(res["source_document"]["deduplicated"])

        # Mismatched closing balance on Feb statement
        feb_csv = (
            "Date,Description,Amount\n"
            "2026-02-04,ADOBE CREATIVE CLOUD,-59.99\n"
        ).encode("utf-8")
        res_bad = import_bank_csv(
            self.slug,
            self.checking["id"],
            feb_csv,
            filename="feb_checking.csv",
            opening_balance_cents=10455_51,
            closing_balance_cents=10400_00,  # should be 10395.52 -> variance +448 cents
            period_start="2026-02-01",
            period_end="2026-02-28",
            data_dir=self.data_dir,
        )
        self.assertFalse(res_bad["reconciled_tie_out"])
        self.assertEqual(res_bad["computed_closing_cents"], 10395_52)
        self.assertEqual(res_bad["variance_cents"], 448)
        self.assertEqual(res_bad["continuity_status"], "continuous")

    def test_credit_card_positive_outflow_and_split_dr_cr_tie_outs(self) -> None:
        # Credit card positive_outflow: Opening $1,000 owed + $400 charges - $600 payment = $800 closing owed
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-01-06,HOME DEPOT #0612,250.00\n"
            "2026-01-10,STARBUCKS #0112,150.00\n"
            "2026-01-22,PAYMENT THANK YOU,-600.00\n"
        ).encode("utf-8")
        res = import_bank_csv(
            self.slug,
            self.cc_pos_out["id"],
            cc_csv,
            filename="jan_amex.csv",
            opening_balance_cents=1000_00,
            closing_balance_cents=800_00,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        self.assertTrue(res["reconciled_tie_out"])
        self.assertEqual(res["variance_cents"], 0)
        self.assertEqual(res["computed_closing_cents"], 800_00)
        self.assertEqual(res["total_signed_cents"], 200_00)  # -25000 - 15000 + 60000 = +20000

        # Verify universal cash-flow signs in bank_txns
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            txns = con.execute(
                "SELECT raw_description, signed_cents FROM bank_txns WHERE batch_id = ? ORDER BY row_num",
                (res["batch_id"],),
            ).fetchall()
            self.assertEqual(txns[0]["signed_cents"], -250_00)
            self.assertEqual(txns[1]["signed_cents"], -150_00)
            self.assertEqual(txns[2]["signed_cents"], 600_00)
        finally:
            con.close()

        # Credit card split_dr_cr: Opening $500 owed + $142.50 charge - $300.00 payment = $342.50 closing owed
        split_csv = (
            "Date,Description,Debit,Credit\n"
            "2026-01-07,FERGUSON ENTERPRISES,142.50,\n"
            "2026-01-20,ONLINE PAYMENT THANK YOU,,300.00\n"
        ).encode("utf-8")
        res_split = import_bank_csv(
            self.slug,
            self.cc_split["id"],
            split_csv,
            filename="jan_spark.csv",
            opening_balance_cents=500_00,
            closing_balance_cents=342_50,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        self.assertTrue(res_split["reconciled_tie_out"])
        self.assertEqual(res_split["variance_cents"], 0)
        self.assertEqual(res_split["computed_closing_cents"], 342_50)

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            txns = con.execute(
                "SELECT signed_cents FROM bank_txns WHERE batch_id = ? ORDER BY row_num",
                (res_split["batch_id"],),
            ).fetchall()
            self.assertEqual([t["signed_cents"] for t in txns], [-142_50, 300_00])
        finally:
            con.close()

    def test_statement_continuity_gap_overlap_and_balance_mismatch(self) -> None:
        jan = b"Date,Description,Amount\n2026-01-15,ADOBE,-50.00\n"
        r1 = import_bank_csv(
            self.slug,
            self.checking["id"],
            jan,
            filename="jan.csv",
            opening_balance_cents=10000_00,
            closing_balance_cents=9950_00,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        self.assertEqual(r1["continuity_status"], "first_statement")

        # Continuous Feb
        feb = b"Date,Description,Amount\n2026-02-15,ADOBE,-50.00\n"
        r2 = import_bank_csv(
            self.slug,
            self.checking["id"],
            feb,
            filename="feb.csv",
            opening_balance_cents=9950_00,
            closing_balance_cents=9900_00,
            period_start="2026-02-01",
            period_end="2026-02-28",
            data_dir=self.data_dir,
        )
        self.assertEqual(r2["continuity_status"], "continuous")

        # Date gap (skip March, import April with matching opening balance)
        apr = b"Date,Description,Amount\n2026-04-15,ADOBE,-50.00\n"
        r3 = import_bank_csv(
            self.slug,
            self.checking["id"],
            apr,
            filename="apr.csv",
            opening_balance_cents=9900_00,
            closing_balance_cents=9850_00,
            period_start="2026-04-01",
            period_end="2026-04-30",
            data_dir=self.data_dir,
        )
        self.assertEqual(r3["continuity_status"], "date_gap")

        # Balance mismatch (May opening != April closing)
        may = b"Date,Description,Amount\n2026-05-15,ADOBE,-50.00\n"
        r4 = import_bank_csv(
            self.slug,
            self.checking["id"],
            may,
            filename="may.csv",
            opening_balance_cents=9800_00,  # mismatch vs 9850_00
            closing_balance_cents=9750_00,
            period_start="2026-05-01",
            period_end="2026-05-31",
            data_dir=self.data_dir,
        )
        self.assertEqual(r4["continuity_status"], "balance_mismatch")

        # Date overlap (overlapping May)
        may_overlap = b"Date,Description,Amount\n2026-05-20,SLACK,-25.00\n"
        r5 = import_bank_csv(
            self.slug,
            self.checking["id"],
            may_overlap,
            filename="may_overlap.csv",
            opening_balance_cents=9750_00,
            closing_balance_cents=9725_00,
            period_start="2026-05-15",
            period_end="2026-06-15",
            data_dir=self.data_dir,
        )
        self.assertEqual(r5["continuity_status"], "date_overlap")

        batches = list_import_batches(self.slug, bank_account_id=self.checking["id"], data_dir=self.data_dir)
        self.assertEqual(len(batches), 5)
        self.assertEqual(
            [b["continuity_status"] for b in batches],
            ["first_statement", "continuous", "date_gap", "balance_mismatch", "date_overlap"],
        )

    def test_within_batch_repeats_vs_cross_batch_idempotency(self) -> None:
        # Two identical Uber charges on the same day -> duplicate_ordinal=1, 2; within_batch_repeat=0, 1
        csv_data = (
            "Date,Description,Amount\n"
            "2026-01-10,UBER TRIP,-20.00\n"
            "2026-01-10,UBER TRIP,-20.00\n"
            "2026-01-11,PARKMOBILE,-15.00\n"
        ).encode("utf-8")
        r1 = import_bank_csv(
            self.slug,
            self.checking["id"],
            csv_data,
            filename="jan_rides.csv",
            opening_balance_cents=1000_00,
            closing_balance_cents=945_00,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        # Same-day repeats MUST NOT block tie-out
        self.assertTrue(r1["reconciled_tie_out"])
        self.assertEqual(r1["variance_cents"], 0)
        self.assertEqual(r1["rows_in_csv"], 3)
        self.assertEqual(r1["rows_inserted"], 3)
        self.assertEqual(r1["within_batch_repeats"], 1)
        self.assertEqual(r1["cross_batch_duplicates_skipped"], 0)

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            uber_rows = con.execute(
                "SELECT duplicate_ordinal, within_batch_repeat, fingerprint "
                "FROM bank_txns WHERE raw_description = 'UBER TRIP' ORDER BY row_num"
            ).fetchall()
            self.assertEqual(len(uber_rows), 2)
            self.assertEqual(uber_rows[0]["duplicate_ordinal"], 1)
            self.assertEqual(uber_rows[0]["within_batch_repeat"], 0)
            self.assertEqual(uber_rows[1]["duplicate_ordinal"], 2)
            self.assertEqual(uber_rows[1]["within_batch_repeat"], 1)
            self.assertNotEqual(uber_rows[0]["fingerprint"], uber_rows[1]["fingerprint"])
            self.assertEqual(
                uber_rows[1]["fingerprint"],
                compute_txn_fingerprint(self.checking["id"], "2026-01-10", -20_00, "UBER TRIP", 2),
            )
        finally:
            con.close()

        # Re-importing the exact same CSV skips all 3 cross-batch duplicates while STILL validating tie-out!
        r2 = import_bank_csv(
            self.slug,
            self.checking["id"],
            csv_data,
            filename="jan_rides_reimport.csv",
            opening_balance_cents=1000_00,
            closing_balance_cents=945_00,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        self.assertTrue(r2["reconciled_tie_out"])
        self.assertEqual(r2["rows_in_csv"], 3)
        self.assertEqual(r2["rows_inserted"], 0)
        self.assertEqual(r2["cross_batch_duplicates_skipped"], 3)
        self.assertTrue(r2["source_document"]["deduplicated"])

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            total = con.execute("SELECT COUNT(*) FROM bank_txns").fetchone()[0]
            self.assertEqual(total, 3)
        finally:
            con.close()

    def test_transfer_pairing_within_4_days_across_accounts(self) -> None:
        # Checking pays $600 to Amex on Jan 20; also pays $450 on Jan 10 (5 days before Jan 15 -> should NOT pair)
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-01-20,AMEX EPAYMENT,-600.00\n"
            "2026-01-10,AMEX EPAYMENT,-450.00\n"
            "2026-01-12,REFUND SAME ACCOUNT,100.00\n"
            "2026-01-12,CHARGE SAME ACCOUNT,-100.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_xfer.csv",
            run_transfer_pairing=False,
            data_dir=self.data_dir,
        )

        # Amex positive_outflow receives -$600.00 (signed +60000) on Jan 22 (2 days apart)
        # and -$450.00 (signed +45000) on Jan 15 (5 days apart -> outside ±4d window)
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-01-22,PAYMENT THANK YOU,-600.00\n"
            "2026-01-15,PAYMENT THANK YOU,-450.00\n"
        ).encode("utf-8")
        res = import_bank_csv(
            self.slug,
            self.cc_pos_out["id"],
            cc_csv,
            filename="cc_xfer.csv",
            run_transfer_pairing=True,
            data_dir=self.data_dir,
        )

        pairing = res["transfer_pairing"]
        self.assertIsNotNone(pairing)
        assert pairing is not None
        self.assertEqual(pairing["paired_count"], 1)
        pair = pairing["pairs"][0]
        self.assertEqual(pair["amount_cents"], 600_00)
        self.assertEqual(pair["days_apart"], 2)
        self.assertEqual(pair["outflow_bank_account_id"], self.checking["id"])
        self.assertEqual(pair["inflow_bank_account_id"], self.cc_pos_out["id"])

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            r_out = con.execute(
                "SELECT paired_bank_txn_id, suggestion_source, reason FROM txn_review WHERE bank_txn_id = ?",
                (pair["outflow_txn_id"],),
            ).fetchone()
            r_in = con.execute(
                "SELECT paired_bank_txn_id, suggestion_source, reason FROM txn_review WHERE bank_txn_id = ?",
                (pair["inflow_txn_id"],),
            ).fetchone()
            self.assertEqual(r_out["paired_bank_txn_id"], pair["inflow_txn_id"])
            self.assertEqual(r_in["paired_bank_txn_id"], pair["outflow_txn_id"])
            self.assertEqual(r_out["suggestion_source"], "guardrail")
            self.assertIn("Paired transfer (±2d)", r_out["reason"])
            self.assertIn("Paired transfer (±2d)", r_in["reason"])

            events = con.execute(
                "SELECT bank_txn_id, action FROM review_events WHERE action = 'pair_transfer'"
            ).fetchall()
            self.assertEqual(len(events), 2)
        finally:
            con.close()

    def test_waterfall_rules_blocklist_history_guardrails_de_minimis_and_merchant_pack(self) -> None:
        now = _utc_now_iso()
        # Add client rules (including auto_approve=1 rules on BOTH normal & blocked payees!)
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                INSERT INTO rules(pattern, match_type, target_account_code, auto_approve, priority, active, created_at, updated_at)
                VALUES
                  ('VERIZON', 'startswith', '6250', 1, 10, 1, ?, ?),
                  ('AMAZON', 'contains', '6180', 1, 10, 1, ?, ?),
                  ('GUSTO', 'contains', '6260', 1, 10, 1, ?, ?),
                  ('STRIPE', 'contains', '4010', 1, 10, 1, ?, ?)
                """,
                (now, now, now, now, now, now, now, now),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        # Add a firm-wide auto_approve rule for ADOBE
        fcon = open_firm_db(_firm_db_for(self.data_dir))
        try:
            fcon.execute("BEGIN IMMEDIATE")
            fcon.execute(
                """
                INSERT INTO firm_rules(pattern, match_type, target_account_code, auto_approve, priority, active, created_at, updated_at)
                VALUES ('ADOBE', 'startswith', '6271', 1, 20, 1, ?, ?)
                """,
                (now, now),
            )
            fcon.execute("COMMIT")
        finally:
            fcon.close()

        # Batch 1: seed 2 transactions for an unfamiliar local supplier so we can mark them posted/ready for history test
        seed_csv = (
            "Date,Description,Amount\n"
            "2026-01-02,METRO PIPE SUPPLY,-310.00\n"
            "2026-01-03,METRO PIPE SUPPLY,-220.00\n"
        ).encode("utf-8")
        seed_res = import_bank_csv(
            self.slug,
            self.checking["id"],
            seed_csv,
            filename="seed.csv",
            run_transfer_pairing=False,
            data_dir=self.data_dir,
        )
        # Approve both METRO PIPE SUPPLY rows to 'ready' with account 6220
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                UPDATE txn_review
                SET status = 'ready', target_account_code = '6220', suggestion_source = 'manual'
                WHERE bank_txn_id IN (SELECT id FROM bank_txns WHERE batch_id = ?)
                """,
                (seed_res["batch_id"],),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        # Batch 2: exercise every waterfall tier + blocklist + de minimis flag
        csv_data = (
            "Date,Description,Amount\n"
            "2026-01-10,VERIZON WIRELESS,-95.00\n"
            "2026-01-11,ADOBE CREATIVE CLOUD,-59.99\n"
            "2026-01-12,AMAZON.COM*9988,-180.00\n"
            "2026-01-13,ACH DEBIT GUSTO PAY,-3200.00\n"
            "2026-01-14,STRIPE TRANSFER,971.00\n"
            "2026-01-15,METRO PIPE SUPPLY,-440.00\n"
            "2026-01-16,IRS USATAXPYMT,-1500.00\n"
            "2026-01-17,HOME DEPOT #0612,-3800.00\n"
            "2026-01-18,UNKNOWN LOCAL CO,-75.00\n"
        ).encode("utf-8")
        res = import_bank_csv(
            self.slug,
            self.checking["id"],
            csv_data,
            filename="jan_waterfall.csv",
            run_transfer_pairing=False,
            data_dir=self.data_dir,
        )

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            rows = {
                r["raw_description"]: dict(r)
                for r in con.execute(
                    """
                    SELECT bt.raw_description, bt.norm_payee, tr.status, tr.target_account_code,
                           tr.suggestion_source, tr.confidence, tr.guardrail_flags_json,
                           tr.de_minimis_flag, tr.reason
                    FROM bank_txns bt
                    JOIN txn_review tr ON tr.bank_txn_id = bt.id
                    WHERE bt.batch_id = ?
                    """,
                    (res["batch_id"],),
                ).fetchall()
            }

            # 1. Client rule auto-approved normal payee
            self.assertEqual(rows["VERIZON WIRELESS"]["status"], "ready")
            self.assertEqual(rows["VERIZON WIRELESS"]["target_account_code"], "6250")
            self.assertEqual(rows["VERIZON WIRELESS"]["suggestion_source"], "client_rule")

            # Verify client rule hit_count incremented
            verizon_hits = con.execute(
                "SELECT hit_count FROM rules WHERE pattern = 'VERIZON'"
            ).fetchone()["hit_count"]
            self.assertEqual(verizon_hits, 1)

            # 2. Firm rule auto-approved normal payee
            self.assertEqual(rows["ADOBE CREATIVE CLOUD"]["status"], "ready")
            self.assertEqual(rows["ADOBE CREATIVE CLOUD"]["target_account_code"], "6271")
            self.assertEqual(rows["ADOBE CREATIVE CLOUD"]["suggestion_source"], "firm_rule")

            # 3. Blocked payees (AMAZON / GUSTO / STRIPE) MUST NEVER be status='ready' even with auto_approve=1 rules!
            for blocked_desc in ("AMAZON.COM*9988", "ACH DEBIT GUSTO PAY", "STRIPE TRANSFER"):
                self.assertEqual(
                    rows[blocked_desc]["status"],
                    "needs_review",
                    f"{blocked_desc} must NEVER auto-approve to 'ready'!",
                )
                self.assertEqual(rows[blocked_desc]["suggestion_source"], "client_rule")
            self.assertIn("1099_k_gross_up_check", json.loads(rows["STRIPE TRANSFER"]["guardrail_flags_json"]))
            self.assertIn("payroll_split_required", json.loads(rows["ACH DEBIT GUSTO PAY"]["guardrail_flags_json"]))
            self.assertIn("ambiguous_payee_review_required", json.loads(rows["AMAZON.COM*9988"]["guardrail_flags_json"]))

            # 4. Client History (>= 2 prior ready/posted with 100% agreement)
            self.assertEqual(rows["METRO PIPE SUPPLY"]["status"], "needs_review")
            self.assertEqual(rows["METRO PIPE SUPPLY"]["target_account_code"], "6220")
            self.assertEqual(rows["METRO PIPE SUPPLY"]["suggestion_source"], "history")
            self.assertEqual(rows["METRO PIPE SUPPLY"]["confidence"], 0.95)

            # 5. Guardrail suggested account (IRS -> 3300)
            self.assertEqual(rows["IRS USATAXPYMT"]["status"], "needs_review")
            self.assertEqual(rows["IRS USATAXPYMT"]["target_account_code"], "3300")
            self.assertEqual(rows["IRS USATAXPYMT"]["suggestion_source"], "guardrail")

            # 6. Merchant pack + $2,500+ de minimis capitalization flag
            hd = rows["HOME DEPOT #0612"]
            self.assertEqual(hd["status"], "needs_review")
            self.assertEqual(hd["target_account_code"], "6220")
            self.assertEqual(hd["suggestion_source"], "merchant_pack")
            self.assertEqual(hd["confidence"], 0.85)
            self.assertEqual(hd["de_minimis_flag"], 1)
            self.assertIn("de_minimis_2500_review", json.loads(hd["guardrail_flags_json"]))

            # 7. Unmatched unfamiliar vendor stays 'none' for downstream LLM / manual coding
            unk = rows["UNKNOWN LOCAL CO"]
            self.assertEqual(unk["status"], "needs_review")
            self.assertIsNone(unk["target_account_code"])
            self.assertEqual(unk["suggestion_source"], "none")
        finally:
            con.close()

    def test_saved_column_map_preset_and_strict_parse_rejection(self) -> None:
        # Custom non-standard headers saved on first import, reused automatically on second
        custom_csv_1 = (
            "TxnDt,Narrative,Val\n"
            "2026-01-05,STAPLES #010,-45.00\n"
        ).encode("utf-8")
        r1 = import_bank_csv(
            self.slug,
            self.checking["id"],
            custom_csv_1,
            filename="custom1.csv",
            column_map={"date": "TxnDt", "description": "Narrative", "amount": "Val"},
            save_column_map=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(r1["rows_inserted"], 1)

        custom_csv_2 = (
            "TxnDt,Narrative,Val\n"
            "2026-01-06,USPS PO,-12.50\n"
        ).encode("utf-8")
        r2 = import_bank_csv(
            self.slug,
            self.checking["id"],
            custom_csv_2,
            filename="custom2.csv",
            column_map=None,
            data_dir=self.data_dir,
        )
        self.assertEqual(r2["rows_inserted"], 1)
        self.assertEqual(r2["column_map"], {"date": "TxnDt", "description": "Narrative", "amount": "Val"})

        # Strict parse rejection BEFORE mutating DB (invalid money format + invalid date)
        bad_csv = (
            "Date,Description,Amount\n"
            "2026-02-30,BAD DATE,-10.00\n"
            "2026-01-10,EURO MONEY,1.234,56\n"
        ).encode("utf-8")
        batches_before = len(list_import_batches(self.slug, data_dir=self.data_dir))
        with self.assertRaises(ValueError):
            import_bank_csv(
                self.slug,
                self.cc_pos_out["id"],
                bad_csv,
                filename="bad.csv",
                data_dir=self.data_dir,
            )
        batches_after = len(list_import_batches(self.slug, data_dir=self.data_dir))
        self.assertEqual(batches_before, batches_after)

        # Standalone apply_waterfall_suggestions call sanity check
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            wf = apply_waterfall_suggestions(con, firm_rules=[])
            self.assertGreaterEqual(wf["processed"], 2)
        finally:
            con.close()

    def test_13_audit_bank_csv_within_statement_repeat_vs_cross_batch_duplicate(self):
        from local_cpa.intake import audit_bank_csv

        repeat_csv = (
            "Date,Description,Amount\n"
            "2026-03-10,CITY PARKING METER,-15.00\n"
            "2026-03-10,CITY PARKING METER,-15.00\n"
            "2026-03-12,CLIENT DEPOSIT,500.00\n"
        )
        # Opening 1000 - 15 - 15 + 500 = 1470.00 -> ties out to $0.00, so same-day repeat does NOT deadlock!
        res = audit_bank_csv(repeat_csv, opening_balance="1000.00", closing_balance="1470.00")
        self.assertTrue(res["tie_out"]["reconciled"])
        self.assertTrue(res["ready_for_draft_posting"])
        self.assertEqual([t["duplicate_ordinal"] for t in res["sample_transactions"]], [1, 2, 1])
        dup_excs = [e for e in res["exceptions"] if e["type"] == "possible_duplicate"]
        self.assertEqual(len(dup_excs), 1)
        self.assertTrue(dup_excs[0]["within_statement_repeat"])
        self.assertEqual(dup_excs[0]["duplicate_ordinal"], 2)

        # Cross-batch duplicate against known_fingerprints MUST still block ready_for_draft_posting!
        known = [res["sample_transactions"][0]["fingerprint"]]
        res_cross = audit_bank_csv(
            repeat_csv,
            opening_balance="1000.00",
            closing_balance="1470.00",
            known_fingerprints=known,
        )
        self.assertFalse(res_cross["ready_for_draft_posting"])
        self.assertIn("cross_batch_duplicate", {e["type"] for e in res_cross["exceptions"]})


if __name__ == "__main__":
    unittest.main()
