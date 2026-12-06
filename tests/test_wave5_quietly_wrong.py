"""Unit and integration tests for Wave 5A "Quietly Wrong" Detectors."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from local_cpa.guardrails import (
    detect_cross_account_duplicates,
    detect_missing_recurring_deposits,
    detect_vendor_alias_clusters,
    evaluate_personal_card_batch,
    merge_vendor_aliases,
    run_quietly_wrong_checks,
)
from local_cpa.review import approve_transactions, post_ready_transactions, upsert_vendor
from local_cpa.smb_intake import import_bank_csv
from local_cpa.tax_1099 import compute_1099_nec_worksheet
from local_cpa.workspaces import add_bank_account, create_workspace, open_workspace_ledger_ro


class TestWave5QuietlyWrongDetectors(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.slug = "wave5-client"
        create_workspace(
            self.slug,
            display_name="Wave 5 Test LLC",
            template="schedule-c-cash",
            data_dir=self.data_dir,
        )
        self.checking = add_bank_account(
            self.slug,
            account_code="1010",
            institution="Chase Checking",
            last4="1111",
            kind="checking",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )
        self.amex = add_bank_account(
            self.slug,
            account_code="2110",
            institution="Amex Business",
            last4="2222",
            kind="credit_card",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _get_txn_ids(self) -> list[dict]:
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            return [
                dict(r)
                for r in con.execute(
                    "SELECT id, bank_account_id, txn_date, norm_payee, signed_cents FROM bank_txns ORDER BY id ASC"
                ).fetchall()
            ]
        finally:
            con.close()

    def test_vendor_alias_clustering_merge_and_1099_rollup(self) -> None:
        """Two $1,200 payments to ACME LLC and ACME CONSULTING split the $2,000 TY26 1099-NEC threshold;
        clustering flags them and 1-click merge rolls them up to $2,400 on the 1099-NEC worksheet."""
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-02-10,ACH DEBIT ACME LLC,-1200.00\n"
            "2026-03-15,ACH DEBIT ACME CONSULTING,-1200.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_q1.csv",
            opening_balance_cents=500000,
            closing_balance_cents=260000,
            data_dir=self.data_dir,
        )

        # Also import AMZN MKTP + AMAZON.COM on credit card to verify non-1099 alias clustering
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-02-12,AMZN MKTP US #1234,-150.00\n"
            "2026-03-18,AMAZON.COM*AB12,-200.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.amex["id"],
            cc_csv,
            filename="amex_q1.csv",
            opening_balance_cents=0,
            closing_balance_cents=35000,
            data_dir=self.data_dir,
        )

        # Approve & post the two ACME checking payments to 6110 Contract Labor (track_1099 = 1)
        txns = self._get_txn_ids()
        acme_ids = [t["id"] for t in txns if "ACME" in t["norm_payee"]]
        self.assertEqual(len(acme_ids), 2)
        approve_transactions(
            self.slug,
            acme_ids,
            target_account_code="6110",
            data_dir=self.data_dir,
        )
        post_ready_transactions(self.slug, data_dir=self.data_dir)

        # Before merge: 1099-NEC worksheet has 0 reportable vendors (both unmapped at $1,200 < $2,000)
        ws_before = compute_1099_nec_worksheet(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(ws_before["summary"]["requires_1099_nec_count"], 0)
        self.assertEqual(len(ws_before["unmapped_payees"]), 2)
        self.assertTrue(all(not u["exceeds_threshold"] for u in ws_before["unmapped_payees"]))

        # Cluster detector flags ACME (splits_1099_threshold=True) and AMAZON (card rail)
        clusters_res = detect_vendor_alias_clusters(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(clusters_res["splits_1099_count"], 1)
        acme_cluster = next(
            (c for c in clusters_res["clusters"] if "ACME LLC" in c["aliases"]), None
        )
        self.assertIsNotNone(acme_cluster)
        assert acme_cluster is not None
        self.assertIn("ACME CONSULTING", acme_cluster["aliases"])
        self.assertTrue(acme_cluster["splits_1099_threshold"])
        self.assertEqual(acme_cluster["combined_reportable_rail_cents"], 240000)
        self.assertEqual(acme_cluster["max_individual_reportable_rail_cents"], 120000)
        self.assertEqual(acme_cluster["severity"], "high")

        amzn_cluster = next(
            (c for c in clusters_res["clusters"] if any("AMZN" in a for a in c["aliases"])), None
        )
        self.assertIsNotNone(amzn_cluster)
        assert amzn_cluster is not None
        self.assertFalse(amzn_cluster["splits_1099_threshold"])

        # 1-click merge ACME CONSULTING into ACME LLC
        merge_res = merge_vendor_aliases(
            self.slug,
            "ACME LLC",
            ["ACME CONSULTING"],
            actor="cpa_jane",
            data_dir=self.data_dir,
        )
        self.assertEqual(merge_res["canonical_payee"], "ACME LLC")
        self.assertIn("ACME LLC", merge_res["all_aliases"])
        self.assertIn("ACME CONSULTING", merge_res["all_aliases"])

        # After merge: 1099-NEC worksheet rolls both up to $2,400 under ACME LLC (>= $2,000)
        ws_after = compute_1099_nec_worksheet(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(ws_after["summary"]["requires_1099_nec_count"], 1)
        self.assertEqual(len(ws_after["reportable_vendors"]), 1)
        acme_row = ws_after["reportable_vendors"][0]
        self.assertEqual(acme_row["vendor_name"], "ACME LLC")
        self.assertEqual(acme_row["reportable_rail_cents"], 240000)
        self.assertTrue(acme_row["requires_1099_nec"])
        self.assertEqual(acme_row["entry_count"], 2)

        # Re-running cluster detector no longer flags the merged ACME cluster
        clusters_after = detect_vendor_alias_clusters(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(clusters_after["splits_1099_count"], 0)
        self.assertFalse(any("ACME LLC" in c["aliases"] for c in clusters_after["clusters"]))

    def test_1099_rollup_when_previously_separate_vendors_are_merged(self) -> None:
        """If two posted JEs were linked to two distinct vendor rows, merge_vendor_aliases rolls them up in 1099-NEC."""
        v1 = upsert_vendor(
            self.slug,
            name="APEX DESIGN LLC",
            tax_classification="single_member_llc",
            w9_status="missing",
            data_dir=self.data_dir,
        )
        v2 = upsert_vendor(
            self.slug,
            name="APEX DESIGN SERVICES",
            tax_classification="single_member_llc",
            w9_status="missing",
            data_dir=self.data_dir,
        )
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-04-01,APEX DESIGN LLC,-1100.00\n"
            "2026-05-01,APEX DESIGN SERVICES,-1100.00\n"
        ).encode("utf-8")
        import_bank_csv(self.slug, self.checking["id"], chk_csv, filename="apex.csv", data_dir=self.data_dir)
        txns = self._get_txn_ids()
        for t in txns:
            vid = v1["id"] if "LLC" in t["norm_payee"] else v2["id"]
            approve_transactions(
                self.slug,
                [t["id"]],
                target_account_code="6110",
                vendor_id=vid,
                data_dir=self.data_dir,
            )
        post_ready_transactions(self.slug, data_dir=self.data_dir)

        ws_before = compute_1099_nec_worksheet(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(ws_before["summary"]["requires_1099_nec_count"], 0)

        merge_vendor_aliases(
            self.slug,
            "APEX DESIGN LLC",
            ["APEX DESIGN SERVICES"],
            data_dir=self.data_dir,
        )
        ws_after = compute_1099_nec_worksheet(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(ws_after["summary"]["requires_1099_nec_count"], 1)
        self.assertEqual(ws_after["reportable_vendors"][0]["vendor_name"], "APEX DESIGN LLC")
        self.assertEqual(ws_after["reportable_vendors"][0]["reportable_rail_cents"], 220000)

    def test_personal_card_heuristic_on_import_preserves_tie_out(self) -> None:
        """Credit-card batch with >50% personal/consumer charges emits non-blocking warning while tying out to $0.00."""
        # Direct unit checks on threshold & min_rows
        self.assertIsNone(
            evaluate_personal_card_batch(
                [
                    {"raw_description": "WHOLE FOODS", "signed_cents": -5000},
                    {"raw_description": "NETFLIX", "signed_cents": -1599},
                    {"raw_description": "PELOTON", "signed_cents": -4400},
                ]
            )
        )  # < 4 rows -> None
        self.assertIsNone(
            evaluate_personal_card_batch(
                [
                    {"raw_description": "WHOLE FOODS", "signed_cents": -5000},
                    {"raw_description": "NETFLIX", "signed_cents": -1599},
                    {"raw_description": "GITHUB", "signed_cents": -2000},
                    {"raw_description": "ADOBE", "signed_cents": -5499},
                ]
            )
        )  # exactly 50% (not strictly > 50%) -> None

        personal_cc_csv = (
            "Date,Description,Amount\n"
            "2026-03-02,WHOLE FOODS MARKET,-142.50\n"
            "2026-03-04,NETFLIX.COM,-15.99\n"
            "2026-03-08,PELOTON MEMBERSHIP,-44.00\n"
            "2026-03-11,TARGET STORE #1042,-87.51\n"
            "2026-03-15,GITHUB INC,-20.00\n"
        ).encode("utf-8")
        # Credit card: closing = opening - sum(signed_cents) = 0 - (-31000) = 31000
        res = import_bank_csv(
            self.slug,
            self.amex["id"],
            personal_cc_csv,
            filename="personal_cc.csv",
            opening_balance_cents=0,
            closing_balance_cents=31000,
            data_dir=self.data_dir,
        )
        self.assertTrue(res["reconciled_tie_out"])
        self.assertEqual(res["variance_cents"], 0)
        self.assertEqual(res["rows_inserted"], 5)
        warn = res["personal_card_warning"]
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertEqual(warn["warning_code"], "possible_personal_card")
        self.assertEqual(warn["matched_rows"], 4)
        self.assertEqual(warn["evaluated_rows"], 5)
        self.assertEqual(warn["personal_ratio_bps"], 8000)

        # Business card batch should NOT trigger warning
        biz_cc_csv = (
            "Date,Description,Amount\n"
            "2026-04-01,AMAZON WEB SERVICES,-120.00\n"
            "2026-04-02,GITHUB INC,-20.00\n"
            "2026-04-05,ADOBE CREATIVE,-54.99\n"
            "2026-04-09,STAPLES OFFICE,-45.01\n"
        ).encode("utf-8")
        biz_res = import_bank_csv(
            self.slug,
            self.amex["id"],
            biz_cc_csv,
            filename="biz_cc.csv",
            opening_balance_cents=31000,
            closing_balance_cents=55000,
            data_dir=self.data_dir,
        )
        self.assertTrue(biz_res["reconciled_tie_out"])
        self.assertIsNone(biz_res["personal_card_warning"])

        # Checking account with personal charges should NOT attach personal_card_warning
        chk_res = import_bank_csv(
            self.slug,
            self.checking["id"],
            personal_cc_csv,
            filename="personal_chk.csv",
            data_dir=self.data_dir,
        )
        self.assertIsNone(chk_res["personal_card_warning"])

    def test_cross_account_duplicate_expense_detector(self) -> None:
        """Flags identical outflows to same vendor across Amex + Checking within ±5 days; ignores >5 days & transfers."""
        amex_csv = (
            "Date,Description,Amount\n"
            "2026-03-10,ADOBE CREATIVE CLOUD,-450.00\n"
            "2026-03-01,STAPLES OFFICE,-200.00\n"
            "2026-03-20,AMEX E-PAYMENT THANK YOU,1000.00\n"
        ).encode("utf-8")
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-03-13,ACH DEBIT ADOBE CREATIVE CLOUD,-450.00\n"
            "2026-03-12,STAPLES OFFICE,-200.00\n"
            "2026-03-20,AMEX E-PAYMENT,-1000.00\n"
            "2026-03-25,VERIZON WIRELESS,-85.00\n"
            "2026-03-25,VERIZON WIRELESS,-85.00\n"
        ).encode("utf-8")
        import_bank_csv(self.slug, self.amex["id"], amex_csv, filename="amex_dup.csv", data_dir=self.data_dir)
        import_bank_csv(self.slug, self.checking["id"], chk_csv, filename="chk_dup.csv", data_dir=self.data_dir)

        dups = detect_cross_account_duplicates(self.slug, window_days=5, data_dir=self.data_dir)
        self.assertEqual(len(dups), 1)
        f = dups[0]
        self.assertEqual(f["finding_type"], "cross_account_duplicate_expense")
        self.assertEqual(f["amount_cents"], 45000)
        self.assertEqual(f["days_apart"], 3)
        self.assertNotEqual(f["txn_a"]["bank_account_id"], f["txn_b"]["bank_account_id"])
        self.assertIn("ADOBE", f["canonical_vendor"])

    def test_missing_recurring_deposit_detector(self) -> None:
        """Flags a 3-month recurring client retainer missing in month 4, while ignoring transfers & owner contributions."""
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-01-05,ACH CREDIT HORIZON RETAINER,3500.00\n"
            "2026-01-06,ACH CREDIT STEADY CLIENT,1000.00\n"
            "2026-01-07,OWNER CONTRIBUTION,2000.00\n"
            "2026-01-08,ONLINE TRANSFER FROM SAVINGS,500.00\n"
            "2026-02-05,ACH CREDIT HORIZON RETAINER,3500.00\n"
            "2026-02-06,ACH CREDIT STEADY CLIENT,1000.00\n"
            "2026-02-07,OWNER CONTRIBUTION,2000.00\n"
            "2026-02-08,ONLINE TRANSFER FROM SAVINGS,500.00\n"
            "2026-03-05,ACH CREDIT HORIZON RETAINER,3500.00\n"
            "2026-03-06,ACH CREDIT STEADY CLIENT,1000.00\n"
            "2026-03-07,OWNER CONTRIBUTION,2000.00\n"
            "2026-03-08,ONLINE TRANSFER FROM SAVINGS,500.00\n"
            "2026-04-06,ACH CREDIT STEADY CLIENT,1000.00\n"
        ).encode("utf-8")
        import_bank_csv(self.slug, self.checking["id"], chk_csv, filename="deposits.csv", data_dir=self.data_dir)

        findings = detect_missing_recurring_deposits(self.slug, data_dir=self.data_dir)
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f["finding_type"], "missing_recurring_deposit")
        self.assertEqual(f["norm_payee"], "HORIZON RETAINER")
        self.assertEqual(f["as_of_month"], "2026-04")
        self.assertEqual(f["consecutive_prior_months"], 3)
        self.assertEqual(f["prior_months"], ["2026-01", "2026-02", "2026-03"])
        self.assertEqual(f["avg_monthly_cents"], 350000)
        self.assertIn("HORIZON RETAINER", f["ask_client_prompt"])
        self.assertIn("2026-04", f["ask_client_prompt"])

    def test_run_quietly_wrong_checks_aggregator(self) -> None:
        """Unified aggregator combines alias clusters, cross-account duplicates, and missing recurring deposits."""
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-01-05,ACH CREDIT RETAINER ALPHA,2500.00\n"
            "2026-02-05,ACH CREDIT RETAINER ALPHA,2500.00\n"
            "2026-03-05,ACH CREDIT RETAINER ALPHA,2500.00\n"
            "2026-04-02,ACH DEBIT ACME LLC,-1200.00\n"
            "2026-04-04,ACH DEBIT ACME CONSULTING,-1200.00\n"
            "2026-04-12,ACH DEBIT FIGMA INC,-300.00\n"
        ).encode("utf-8")
        amex_csv = (
            "Date,Description,Amount\n"
            "2026-04-10,FIGMA INC,-300.00\n"
        ).encode("utf-8")
        import_bank_csv(self.slug, self.checking["id"], chk_csv, filename="agg_chk.csv", data_dir=self.data_dir)
        import_bank_csv(self.slug, self.amex["id"], amex_csv, filename="agg_amex.csv", data_dir=self.data_dir)

        report = run_quietly_wrong_checks(self.slug, data_dir=self.data_dir)
        self.assertEqual(report["summary"]["vendor_alias_cluster_count"], 1)
        self.assertEqual(report["summary"]["splits_1099_threshold_count"], 1)
        self.assertEqual(report["summary"]["cross_account_duplicate_count"], 1)
        self.assertEqual(report["summary"]["missing_recurring_deposit_count"], 1)
        self.assertEqual(report["summary"]["total_findings"], 3)


if __name__ == "__main__":
    unittest.main()
