"""
Tests for Top-8 Real-World US Bank & Payment Processor CSV Formats (`csv_formats.py`, `smb_intake.py`, `intake.py`):
  1. Chase Business Checking (trailing commas, Check or Slip #) & Chase Ink Credit Card (negative Sale / positive Payment)
  2. Bank of America Business Checking (`stmt.csv` 6-line summary preamble + blank-amount Beginning/Ending balance rows) & Card
  3. American Express Business Card (`Card Member` + `Account #`, positive_outflow sign override, multiline descriptions)
  4. Wells Fargo Headerless 5-Column CSV (`"MM/DD/YYYY","±Amount","*","Check#","Description"`)
  5. Capital One Spark Card (`Debit`/`Credit` split) & Checking (unsigned `Transaction Amount` + `Transaction Type`)
  6. Citibank Business Card (`Status=Pending` filtering + negative numbers in `Credit` column)
  7. Mercury (`Date (UTC)`, `Status` Failed/Cancelled/Pending filtering, `Bank Description` fallback) & Relay ISO timestamps
  8. Stripe Balance History (`Created (UTC)`, `Net`, `[Gross, Fee]` 1099-K annotation) & PayPal Activity (`Gross`/`Fee`/`Net`, `Status`)
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from local_cpa.intake import audit_bank_csv
from local_cpa.review import get_review_queue
from local_cpa.smb_intake import import_bank_csv, list_bank_csv_presets
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace


class TestTop8RealWorldBankCsvFormats(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ddir = Path(self.tmp.name)
        self.slug = "bank-formats-2026"
        create_workspace(self.slug, "Bank Format Test LLC", tax_year=2026, data_dir=self.ddir)
        self.checking = add_bank_account(
            self.slug,
            account_code="1010",
            account_name="Primary Checking",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=1_000_000,
            opening_date="2026-01-01",
            data_dir=self.ddir,
        )
        # Deliberately create two credit card accounts with opposite default sign conventions
        # to prove format auto-detection prevents flipped signs on Chase/BofA vs. Amex!
        self.card_pos_out = add_bank_account(
            self.slug,
            account_code="2110",
            account_name="Card Default PosOut",
            kind="credit_card",
            sign_convention="positive_outflow",
            opening_balance_cents=100_000,
            opening_date="2026-01-01",
            data_dir=self.ddir,
        )
        self.card_pos_in = add_bank_account(
            self.slug,
            account_code="2120",
            account_name="Card Default PosIn",
            kind="credit_card",
            sign_convention="positive_inflow",
            opening_balance_cents=100_000,
            opening_date="2026-01-01",
            data_dir=self.ddir,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_presets_catalog(self) -> None:
        presets = list_bank_csv_presets()
        ids = [p["id"] for p in presets]
        self.assertEqual(
            ids,
            ["auto", "chase", "bofa", "amex", "wells_fargo", "capital_one", "citi", "mercury_relay", "stripe_paypal"],
        )

    def test_1_chase_checking_trailing_commas_and_chase_ink_card_sign(self) -> None:
        # Real Chase Business Checking CSV has trailing commas on data rows + Check or Slip #
        chase_chk = (
            "Details,Posting Date,Description,Amount,Type,Balance,Check or Slip #\n"
            "CREDIT,01/05/2026,\"ORIG CO NAME:STRIPE           DESCR:TRANSFER\",5000.00,ACH_CREDIT,15000.00,,\n"
            "DEBIT,01/10/2026,\"THE HOME DEPOT #0612\",-250.25,DEBIT_CARD,14749.75,,\n"
            "CHECK,01/15/2026,\"VENDOR PAYMENT\",-1200.00,CHECK_PAID,13549.75,1084,\n"
        ).encode("utf-8")
        # Opening $10,000 + $5,000 - $250.25 - $1,200.00 = $13,549.75
        r_chk = import_bank_csv(
            self.slug,
            self.checking["id"],
            chase_chk,
            filename="Chase4821_Activity_20260131.CSV",
            opening_balance_cents=1_000_000,
            closing_balance_cents=1_354_975,
            data_dir=self.ddir,
        )
        self.assertEqual(r_chk["detected_format"], "chase_checking")
        self.assertTrue(r_chk["reconciled_tie_out"])
        self.assertEqual(r_chk["variance_cents"], 0)
        q = get_review_queue(self.slug, bank_account_id=self.checking["id"], data_dir=self.ddir)
        all_descs = [t["raw_description"] for g in q["groups"] for t in g["transactions"]]
        self.assertTrue(any("CHECK #1084" in d for d in all_descs), f"Expected CHECK #1084 in {all_descs}")

        # Real Chase Ink Credit Card CSV uses negative Sale (-120.00) and positive Payment (+500.00),
        # even if the user created their card account with `positive_outflow`!
        chase_card = (
            "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
            "01/08/2026,01/09/2026,ADOBE CREATIVE CLOUD,Software,Sale,-59.99,\n"
            "01/18/2026,01/18/2026,AUTOMATIC PAYMENT - THANK YOU,,Payment,500.00,\n"
        ).encode("utf-8")
        # Card liability opening $1,000.00 + $59.99 charge - $500.00 payment = $559.99 closing liability
        r_card = import_bank_csv(
            self.slug,
            self.card_pos_out["id"],
            chase_card,
            filename="ChaseInk_Jan2026.CSV",
            opening_balance_cents=100_000,
            closing_balance_cents=55_999,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(r_card["detected_format"], "chase_card")
        self.assertEqual(r_card["effective_sign_convention"], "positive_inflow")
        self.assertTrue(r_card["reconciled_tie_out"])

    def test_2_bank_of_america_preamble_summary_rows_and_card(self) -> None:
        bofa_chk = (
            "Description,,Summary Amt.\n"
            "Beginning balance as of 02/01/2026,,\"13,549.75\"\n"
            "Total credits,,\"4,000.00\"\n"
            "Total debits,,\"-750.00\"\n"
            "Ending balance as of 02/28/2026,,\"16,799.75\"\n"
            "\n"
            "Date,Description,Amount,Running Bal.\n"
            "02/01/2026,Beginning balance as of 02/01/2026,,\"13,549.75\"\n"
            "02/06/2026,SQUARE INC DES:PAYOUT,4000.00,\"17,549.75\"\n"
            "02/14/2026,VERIZON WIRELESS,-750.00,\"16,799.75\"\n"
            "02/28/2026,Ending balance as of 02/28/2026,,\"16,799.75\"\n"
        ).encode("utf-8")
        res = import_bank_csv(
            self.slug,
            self.checking["id"],
            bofa_chk,
            filename="stmt.csv",
            opening_balance_cents=1_354_975,
            closing_balance_cents=1_679_975,
            data_dir=self.ddir,
        )
        self.assertEqual(res["detected_format"], "bofa_checking")
        self.assertGreater(res["preamble_lines_stripped"], 0)
        self.assertEqual(res["skipped_non_posted_rows"], 2)
        self.assertEqual(res["rows_inserted"], 2)
        self.assertTrue(res["reconciled_tie_out"])

        # Also verify standalone `audit_bank_csv` handles BofA `stmt.csv` cleanly
        aud = audit_bank_csv(bofa_chk.decode("utf-8"), opening_balance="13549.75", closing_balance="16799.75")
        self.assertTrue(aud["tie_out"]["reconciled"])
        self.assertEqual(aud["rows_parsed"], 2)

        # BofA Credit Card (`Posted Date,Reference Number,Payee,Address,Amount`)
        bofa_card = (
            "Posted Date,Reference Number,Payee,Address,Amount\n"
            "02/10/2026,2449215,STAPLES #0142,AUSTIN TX,-85.00\n"
            "02/20/2026,7712001,ONLINE PAYMENT FROM CHK,,200.00\n"
        ).encode("utf-8")
        # Opening $1,000 + $85 - $200 = $885.00
        r_bcard = import_bank_csv(
            self.slug,
            self.card_pos_out["id"],
            bofa_card,
            filename="BofACard_Feb2026.csv",
            opening_balance_cents=100_000,
            closing_balance_cents=88_500,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(r_bcard["detected_format"], "bofa_card")
        self.assertTrue(r_bcard["reconciled_tie_out"])

    def test_3_amex_business_card_multiline_and_positive_outflow_override(self) -> None:
        # Even if card account was created with `positive_inflow`, Amex headers force `positive_outflow`
        amex_csv = (
            "Date,Description,Card Member,Account #,Amount\n"
            "03/04/2026,\"DELTA AIR LINES\nATLANTA GA\",ALEX RIVERA,-71004,420.50\n"
            "03/15/2026,AUTOPAY PAYMENT - THANK YOU,ALEX RIVERA,-71004,-1000.00\n"
        ).encode("utf-8")
        # Liability opening $1,000.00 + $420.50 charge - $1,000.00 payment = $420.50
        res = import_bank_csv(
            self.slug,
            self.card_pos_in["id"],
            amex_csv,
            filename="activity.csv",
            opening_balance_cents=100_000,
            closing_balance_cents=42_050,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(res["detected_format"], "amex")
        self.assertEqual(res["effective_sign_convention"], "positive_outflow")
        self.assertTrue(res["reconciled_tie_out"])

    def test_4_wells_fargo_headerless_five_column_csv(self) -> None:
        wf_csv = (
            "\"03/02/2026\",\"3200.00\",\"*\",\"\",\"STRIPE TRANSFER 9921\"\n"
            "\"03/09/2026\",\"-140.00\",\"*\",\"\",\"GRAINGER INDUSTRIAL\"\n"
            "\"03/18/2026\",\"-850.00\",\"*\",\"2045\",\"CHECK\"\n"
        ).encode("utf-8")
        # Opening $16,799.75 + $3,200 - $140 - $850 = $19,009.75
        res = import_bank_csv(
            self.slug,
            self.checking["id"],
            wf_csv,
            filename="Checking1.csv",
            opening_balance_cents=1_679_975,
            closing_balance_cents=1_900_975,
            data_dir=self.ddir,
        )
        self.assertEqual(res["detected_format"], "wells_fargo")
        self.assertEqual(res["rows_inserted"], 3)
        self.assertTrue(res["reconciled_tie_out"])

        aud = audit_bank_csv(wf_csv.decode("utf-8"), opening_balance="16799.75", closing_balance="19009.75")
        self.assertTrue(aud["tie_out"]["reconciled"])

    def test_5_capital_one_spark_checking_unsigned_type_and_card_split(self) -> None:
        cap1_chk = (
            "Account Number,Transaction Description,Transaction Date,Transaction Type,Transaction Amount,Balance\n"
            "4821,CLIENT WIRE DEPOSIT,04/03/2026,Credit,6000.00,25009.75\n"
            "4821,GUSTO PAYROLL ACH,04/15/2026,Debit,2150.00,22859.75\n"
        ).encode("utf-8")
        res_chk = import_bank_csv(
            self.slug,
            self.checking["id"],
            cap1_chk,
            filename="cap1_checking.csv",
            opening_balance_cents=1_900_975,
            closing_balance_cents=2_285_975,
            data_dir=self.ddir,
        )
        self.assertEqual(res_chk["detected_format"], "capital_one_checking")
        self.assertTrue(res_chk["reconciled_tie_out"])

        cap1_card = (
            "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
            "2026-04-05,2026-04-06,9012,SHELL OIL 57444,Gas/Automotive,68.40,\n"
            "2026-04-20,2026-04-20,9012,CAPITAL ONE AUTOPAY PMT,Payment/Credit,,420.50\n"
        ).encode("utf-8")
        # Opening $420.50 + $68.40 - $420.50 = $68.40
        res_card = import_bank_csv(
            self.slug,
            self.card_pos_out["id"],
            cap1_card,
            filename="cap1_card.csv",
            opening_balance_cents=42_050,
            closing_balance_cents=6_840,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(res_card["detected_format"], "capital_one_card")
        self.assertTrue(res_card["reconciled_tie_out"])

    def test_6_citibank_pending_filter_and_negative_credit_column(self) -> None:
        citi_csv = (
            "Status,Date,Description,Debit,Credit,Member Name\n"
            "Cleared,05/03/2026,ULINE SHIP SUPPLIES,210.00,,ALEX RIVERA\n"
            "Cleared,05/12/2026,ONLINE PAYMENT THANK YOU,,-300.00,ALEX RIVERA\n"
            "Pending,05/29/2026,MARRIOTT HOTEL AUTH,499.00,,ALEX RIVERA\n"
        ).encode("utf-8")
        # Pending $499 is excluded -> Opening $68.40 + $210.00 - $300.00 = -$21.60 (-2160 cents)
        res = import_bank_csv(
            self.slug,
            self.card_pos_out["id"],
            citi_csv,
            filename="Citi_May2026.csv",
            opening_balance_cents=6_840,
            closing_balance_cents=-2_160,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(res["detected_format"], "citi")
        self.assertEqual(res["skipped_non_posted_rows"], 1)
        self.assertEqual(res["rows_inserted"], 2)
        self.assertTrue(res["reconciled_tie_out"])

    def test_7_mercury_and_relay_utc_timestamps_and_failed_status_filter(self) -> None:
        mercury_csv = (
            "Date (UTC),Description,Amount,Status,Source Account,Bank Description,Reference\n"
            "05-04-2026,,4500.00,Sent,Mercury Checking,STRIPE TRANSFER ACH,ref1\n"
            "05-10-2026,Google Workspace,-28.00,Sent,Mercury Checking,GOOGLE *GSUITE,ref2\n"
            "05-11-2026,Rejected Wire,-9000.00,Failed,Mercury Checking,WIRE OUT,ref3\n"
            "05-12-2026,Cancelled ACH,-500.00,Cancelled,Mercury Checking,ACH OUT,ref4\n"
        ).encode("utf-8")
        # Failed (-9000) & Cancelled (-500) skipped -> Opening $22,859.75 + $4,500 - $28 = $27,331.75
        res_m = import_bank_csv(
            self.slug,
            self.checking["id"],
            mercury_csv,
            filename="mercury_may2026.csv",
            opening_balance_cents=2_285_975,
            closing_balance_cents=2_733_175,
            data_dir=self.ddir,
        )
        self.assertEqual(res_m["detected_format"], "mercury")
        self.assertEqual(res_m["skipped_non_posted_rows"], 2)
        self.assertTrue(res_m["reconciled_tie_out"])

        relay_csv = (
            "Date,Payee,Account,Reference,Note,Amount,Balance\n"
            "2026-06-02T15:30:00Z,FERGUSON ENTERPRISES,Operating,INV-91,Pipe order,-631.75,26700.00\n"
        ).encode("utf-8")
        res_r = import_bank_csv(
            self.slug,
            self.checking["id"],
            relay_csv,
            filename="relay_jun2026.csv",
            opening_balance_cents=2_733_175,
            closing_balance_cents=2_670_000,
            data_dir=self.ddir,
        )
        self.assertEqual(res_r["detected_format"], "relay")
        self.assertTrue(res_r["reconciled_tie_out"])

    def test_8_stripe_and_paypal_net_tieout_and_gross_fee_annotation(self) -> None:
        stripe_acct = add_bank_account(
            self.slug,
            account_code="1020",
            account_name="Stripe Clearing",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=0,
            opening_date="2026-01-01",
            data_dir=self.ddir,
        )
        stripe_csv = (
            "id,Type,Source,Amount,Fee,Net,Currency,Created (UTC),Available On (UTC),Description\n"
            "txn_1,charge,ch_1,1000.00,29.30,970.70,usd,2026-06-10 18:42,2026-06-12 00:00,Invoice #401\n"
            "txn_2,payout,po_1,-970.70,0.00,-970.70,usd,2026-06-12 04:15,2026-06-12 04:15,STRIPE PAYOUT\n"
        ).encode("utf-8")
        res_s = import_bank_csv(
            self.slug,
            stripe_acct["id"],
            stripe_csv,
            filename="stripe_balance_history.csv",
            opening_balance_cents=0,
            closing_balance_cents=0,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(res_s["detected_format"], "stripe")
        self.assertTrue(res_s["reconciled_tie_out"])
        q_s = get_review_queue(self.slug, bank_account_id=stripe_acct["id"], data_dir=self.ddir)
        s_descs = [t["raw_description"] for g in q_s["groups"] for t in g["transactions"]]
        self.assertTrue(any("Gross $1,000.00, Fee $29.30" in d for d in s_descs), f"Got {s_descs}")

        paypal_csv = (
            "\"Date\",\"Time\",\"TimeZone\",\"Name\",\"Type\",\"Status\",\"Currency\",\"Gross\",\"Fee\",\"Net\",\"Balance\"\n"
            "\"06/15/2026\",\"11:20:05\",\"PDT\",\"Acme Drain Customer\",\"Express Checkout Payment\",\"Completed\",\"USD\",\"500.00\",\"-17.94\",\"482.06\",\"482.06\"\n"
            "\"06/16/2026\",\"09:10:00\",\"PDT\",\"Unverified Buyer\",\"Express Checkout Payment\",\"Pending\",\"USD\",\"200.00\",\"-7.48\",\"192.52\",\"482.06\"\n"
        ).encode("utf-8")
        res_p = import_bank_csv(
            self.slug,
            stripe_acct["id"],
            paypal_csv,
            filename="PayPal_Download.CSV",
            opening_balance_cents=0,
            closing_balance_cents=48_206,
            run_transfer_pairing=False,
            data_dir=self.ddir,
        )
        self.assertEqual(res_p["detected_format"], "paypal")
        self.assertEqual(res_p["skipped_non_posted_rows"], 1)
        self.assertTrue(res_p["reconciled_tie_out"])

    def test_http_presets_endpoint_and_preset_query_param(self) -> None:
        srv = create_server(
            host="127.0.0.1",
            port=0,
            ledger_path=self.ddir / "legacy.sqlite",
            rag_path=self.ddir / "rag.sqlite",
            data_dir=self.ddir,
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            req = urllib.request.Request(
                base + "/api/smb/csv-presets",
                headers={"X-LocalCPA-Token": srv.session_token},
            )
            with opener.open(req, timeout=10) as r:
                presets_body = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(presets_body["presets"]), 9)

            wf_bytes = b'"07/01/2026","1500.00","*","","CLIENT DEPOSIT"\n'
            req_imp = urllib.request.Request(
                base
                + f"/api/smb/import-csv?slug={self.slug}&bank_account_id={self.checking['id']}"
                + "&csv_preset=wells_fargo&opening_cents=2670000&closing_cents=2820000",
                data=wf_bytes,
                headers={
                    "Content-Type": "text/csv",
                    "X-LocalCPA-Token": srv.session_token,
                },
            )
            with opener.open(req_imp, timeout=10) as r2:
                imp_res = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(imp_res["detected_format"], "wells_fargo")
            self.assertTrue(imp_res["reconciled_tie_out"])
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
