"""
Wave E2 Audit Fix Tests:
  1. De minimis safe harbor strict > threshold_cents, AFS $5,000 ext_meta override,
     and blocking auto_approve=1 rules when de_minimis_flag == 1.
  2. 1099-K processor additions (Intuit Payments, Clover, Adyen, Braintree, Amazon Seller, Etsy),
     processor priority over generic ACH TRANSFER, tightened Toast POS pattern, and MORTGAGE loan pattern.
  3. pair_transfers safety: never overwrite status='ready' or non-empty splits_json rows.
  4. Form 1099-NEC vs. 1099-MISC tagging (form_type & form_box) in compute_1099_nec_worksheet().
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from local_cpa.guardrails import (
    detect_guardrails,
    has_transfer_signal,
    is_auto_approve_blocked,
)
from local_cpa.review import (
    approve_transactions,
    get_review_queue,
    post_ready_transactions,
    split_transaction,
    upsert_rule,
    upsert_vendor,
)
from local_cpa.smb_intake import import_bank_csv, pair_transfers
from local_cpa.tax_1099 import compute_1099_nec_worksheet
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    open_workspace_ledger_ro,
)


class TestWaveE2GuardrailsAnd1099Misc(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -------------------------------------------------------------------------
    # 1. De minimis safe harbor boundary, AFS override, and auto-approve guard
    # -------------------------------------------------------------------------

    def test_de_minimis_strict_boundary_and_afs_override(self) -> None:
        # Exact $2,500.00 is expensed under Treas. Reg. § 1.263(a)-1(f) (NOT flagged)
        g_exact = detect_guardrails("APPLE STORE #102", "APPLE STORE", -2500_00, "credit_card")
        self.assertFalse(g_exact["de_minimis_flag"])
        self.assertNotIn("de_minimis_2500_review", g_exact["flags"])

        # $2,500.01 IS flagged
        g_over = detect_guardrails("APPLE STORE #102", "APPLE STORE", -2500_01, "credit_card")
        self.assertTrue(g_over["de_minimis_flag"])
        self.assertIn("de_minimis_2500_review", g_over["flags"])
        self.assertIn("$2,500.00", g_over["explanation"])

        # AFS $5,000.00 override: $5,000.00 exact not flagged, $5,000.01 flagged
        g_afs_exact = detect_guardrails(
            "DELL COMPUTERS", "DELL COMPUTERS", -5000_00, "credit_card", threshold_cents=5000_00
        )
        self.assertFalse(g_afs_exact["de_minimis_flag"])
        self.assertNotIn("de_minimis_2500_review", g_afs_exact["flags"])

        g_afs_over = detect_guardrails(
            "DELL COMPUTERS", "DELL COMPUTERS", -5000_01, "credit_card", threshold_cents=5000_00
        )
        self.assertTrue(g_afs_over["de_minimis_flag"])
        self.assertIn("de_minimis_2500_review", g_afs_over["flags"])
        self.assertIn("$5,000.00", g_afs_over["explanation"])

    def test_auto_approve_rules_blocked_when_de_minimis_flag_set_and_afs_ext_meta_honored(self) -> None:
        slug = "dm-rule-test"
        create_workspace(slug, "De Minimis Test LLC", data_dir=self.data_dir)
        chk = add_bank_account(
            slug,
            account_code="1010",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=0,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )

        # Client auto_approve=1 rule for DELL COMPUTERS
        upsert_rule(
            slug,
            pattern="DELL COMPUTERS",
            match_type="contains",
            target_account_code="6180",
            auto_approve=True,
            data_dir=self.data_dir,
        )
        # Firm auto_approve=1 rule for LENOVO DIRECT
        upsert_rule(
            slug,
            pattern="LENOVO DIRECT",
            match_type="contains",
            target_account_code="6180",
            auto_approve=True,
            scope="firm",
            data_dir=self.data_dir,
        )

        csv_bytes = (
            b"Date,Description,Amount\n"
            b"2026-02-01,DELL COMPUTERS,-2500.00\n"
            b"2026-02-02,DELL COMPUTERS,-2500.01\n"
            b"2026-02-03,LENOVO DIRECT,-3200.00\n"
        )
        import_bank_csv(
            slug,
            chk["id"],
            csv_bytes,
            filename="feb.csv",
            opening_balance_cents=0,
            closing_balance_cents=-8200_01,
            data_dir=self.data_dir,
        )

        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            rows = {
                int(r["signed_cents"]): dict(r)
                for r in con.execute(
                    """
                    SELECT bt.signed_cents, bt.norm_payee, tr.status, tr.de_minimis_flag,
                           tr.target_account_code, tr.reason
                    FROM bank_txns bt
                    JOIN txn_review tr ON tr.bank_txn_id = bt.id
                    """
                ).fetchall()
            }
        finally:
            con.close()

        # Exact $2,500.00: de_minimis_flag == 0 -> auto-approved to ready
        self.assertEqual(rows[-2500_00]["de_minimis_flag"], 0)
        self.assertEqual(rows[-2500_00]["status"], "ready")

        # $2,500.01 with client auto_approve=1 rule: de_minimis_flag == 1 -> MUST stay needs_review
        self.assertEqual(rows[-2500_01]["de_minimis_flag"], 1)
        self.assertEqual(rows[-2500_01]["status"], "needs_review")
        self.assertEqual(rows[-2500_01]["target_account_code"], "6180")
        self.assertIn("de minimis", rows[-2500_01]["reason"].lower())

        # $3,200.00 with firm auto_approve=1 rule: de_minimis_flag == 1 -> MUST stay needs_review
        self.assertEqual(rows[-3200_00]["de_minimis_flag"], 1)
        self.assertEqual(rows[-3200_00]["status"], "needs_review")
        self.assertEqual(rows[-3200_00]["target_account_code"], "6180")

        # Now set workspace AFS $5,000 override in ext_meta and import a $4,500 & $5,000.01 batch
        wcon = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            wcon.execute(
                "INSERT OR REPLACE INTO ext_meta(key, value) VALUES ('de_minimis_threshold_cents', '500000')"
            )
            wcon.commit()
        finally:
            wcon.close()

        csv_mar = (
            b"Date,Description,Amount\n"
            b"2026-03-01,DELL COMPUTERS,-4500.00\n"
            b"2026-03-02,DELL COMPUTERS,-5000.01\n"
        )
        import_bank_csv(
            slug,
            chk["id"],
            csv_mar,
            filename="mar.csv",
            opening_balance_cents=-8200_01,
            closing_balance_cents=-17700_02,
            data_dir=self.data_dir,
        )
        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            mar_rows = {
                int(r["signed_cents"]): dict(r)
                for r in con.execute(
                    """
                    SELECT bt.signed_cents, tr.status, tr.de_minimis_flag
                    FROM bank_txns bt
                    JOIN txn_review tr ON tr.bank_txn_id = bt.id
                    WHERE bt.txn_date >= '2026-03-01'
                    """
                ).fetchall()
            }
        finally:
            con.close()

        # Under AFS $5,000 override: $4,500 is NOT flagged and auto-approves; $5,000.01 IS flagged and stays needs_review
        self.assertEqual(mar_rows[-4500_00]["de_minimis_flag"], 0)
        self.assertEqual(mar_rows[-4500_00]["status"], "ready")
        self.assertEqual(mar_rows[-5000_01]["de_minimis_flag"], 1)
        self.assertEqual(mar_rows[-5000_01]["status"], "needs_review")

    # -------------------------------------------------------------------------
    # 2. 1099-K processor additions, ACH TRANSFER priority, Toast, and Mortgage
    # -------------------------------------------------------------------------

    def test_1099k_processors_priority_toast_and_mortgage(self) -> None:
        # All 6 newly added 1099-K processors trigger gross-up review on positive deposits
        for desc in (
            "INTUIT PAYMENTS DEPOSIT 0123",
            "CLOVER MERCHANT SETTLEMENT",
            "ADYEN PAYOUT 98765",
            "BRAINTREE SETTLEMENT",
            "AMAZON SELLER PAYOUT",
            "ETSY INC DEPOSIT",
        ):
            with self.subTest(processor=desc):
                g = detect_guardrails(desc, "", 1250_00, "checking")
                self.assertIn("net_processor_deposit", g["flags"])
                self.assertIn("1099_k_gross_up_check", g["flags"])
                self.assertNotIn("transfer_or_card_payment", g["flags"])
                self.assertEqual(g["suggested_account_code"], "4010")
                self.assertTrue(g["auto_approve_blocked"])
                blocked, reason = is_auto_approve_blocked("", desc)
                self.assertTrue(blocked)
                self.assertIn("1099-K", reason)

        # AMAZON SELLER should not be misclassified as ambiguous retail
        g_amz_seller = detect_guardrails("AMAZON SELLER PAYOUT", "AMAZON SELLER PAYOUT", 500_00, "checking")
        self.assertNotIn("ambiguous_payee_review_required", g_amz_seller["flags"])

        # Processor priority over generic ACH TRANSFER / TRANSFER FROM
        for desc in (
            "ACH TRANSFER FROM STRIPE",
            "ACH TRANSFER FROM CLOVER",
            "TRANSFER FROM SQUARE PAYOUT",
            "ACH TRANSFER FROM INTUIT PAYMENTS",
        ):
            with self.subTest(processor_ach=desc):
                self.assertFalse(has_transfer_signal(desc, "", 2915_50, "checking"))
                g = detect_guardrails(desc, "", 2915_50, "checking")
                self.assertIn("net_processor_deposit", g["flags"])
                self.assertIn("1099_k_gross_up_check", g["flags"])
                self.assertNotIn("transfer_or_card_payment", g["flags"])
                self.assertEqual(g["suggested_account_code"], "4010")

        # Non-processor ACH TRANSFER still triggers transfer guardrail
        self.assertTrue(has_transfer_signal("ACH TRANSFER FROM SAVINGS", "", 1000_00, "checking"))
        g_xfer = detect_guardrails("ACH TRANSFER FROM SAVINGS", "", 1000_00, "checking")
        self.assertIn("transfer_or_card_payment", g_xfer["flags"])
        self.assertNotIn("net_processor_deposit", g_xfer["flags"])

        # Tightened Toast POS pattern: "FRENCH TOAST CAFE" must NOT false-positive
        g_cafe_spend = detect_guardrails("FRENCH TOAST CAFE", "FRENCH TOAST CAFE", -28_50, "credit_card")
        self.assertFalse(g_cafe_spend["auto_approve_blocked"])
        self.assertNotIn("net_processor_deposit", g_cafe_spend["flags"])
        g_cafe_refund = detect_guardrails("FRENCH TOAST CAFE REFUND", "FRENCH TOAST CAFE REFUND", 28_50, "checking")
        self.assertNotIn("net_processor_deposit", g_cafe_refund["flags"])
        self.assertNotIn("1099_k_gross_up_check", g_cafe_refund["flags"])

        # Real Toast POS patterns DO trigger 1099-K processor review
        for toast_desc in (
            "TST* DOWNTOWN BISTRO",
            "TOAST PAYOUT 4455",
            "TOAST DEPOSIT 04/12",
            "TOAST TAB SETTLEMENT",
            "TOAST POS DEPOSIT",
        ):
            with self.subTest(toast_desc=toast_desc):
                g_t = detect_guardrails(toast_desc, "", 850_00, "checking")
                self.assertIn("net_processor_deposit", g_t["flags"])
                self.assertIn("1099_k_gross_up_check", g_t["flags"])
                self.assertTrue(g_t["auto_approve_blocked"])

        # MORTGAGE triggers loan principal/interest split guardrail
        g_mort = detect_guardrails("WELLS FARGO MORTGAGE PMT", "WELLS FARGO MORTGAGE PMT", -2400_00, "checking")
        self.assertIn("loan_principal_interest_split", g_mort["flags"])
        self.assertTrue(g_mort["auto_approve_blocked"])
        blocked_m, reason_m = is_auto_approve_blocked("WELLS FARGO MORTGAGE", "WELLS FARGO MORTGAGE PMT")
        self.assertTrue(blocked_m)
        self.assertIn("principal", reason_m.lower())

    # -------------------------------------------------------------------------
    # 3. pair_transfers safety (never overwrite ready or split rows)
    # -------------------------------------------------------------------------

    def test_pair_transfers_never_overwrites_ready_or_split_transactions(self) -> None:
        slug = "pair-safety"
        create_workspace(slug, "Pair Safety LLC", data_dir=self.data_dir)
        chk = add_bank_account(
            slug,
            account_code="1010",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=0,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        sav = add_bank_account(
            slug,
            account_code="1020",
            kind="savings",
            sign_convention="positive_inflow",
            opening_balance_cents=0,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )

        # Import checking first without running pairing
        import_bank_csv(
            slug,
            chk["id"],
            (
                b"Date,Description,Amount\n"
                b"2026-04-01,ONLINE TRANSFER TO SAVINGS,-500.00\n"
                b"2026-04-05,ONLINE TRANSFER SPLIT,-300.00\n"
                b"2026-04-10,ONLINE TRANSFER NORMAL,-200.00\n"
            ),
            filename="chk.csv",
            run_transfer_pairing=False,
            data_dir=self.data_dir,
        )
        q = get_review_queue(slug, data_dir=self.data_dir)
        by_desc = {
            t["raw_description"]: t["bank_txn_id"]
            for g in q["groups"]
            for t in g["transactions"]
        }
        ready_id = by_desc["ONLINE TRANSFER TO SAVINGS"]
        split_id = by_desc["ONLINE TRANSFER SPLIT"]
        normal_out_id = by_desc["ONLINE TRANSFER NORMAL"]

        # Manually approve ready_id to 1099 (status='ready')
        approve_transactions(slug, [ready_id], target_account_code="1099", data_dir=self.data_dir)
        # Split split_id (sets non-empty splits_json) and also revert its status to needs_review
        # to verify splits_json guard independently of status='ready'
        split_transaction(
            slug,
            split_id,
            splits=[
                {"account_code": "6220", "signed_cents": -200_00, "memo": "Supplies"},
                {"account_code": "6180", "signed_cents": -100_00, "memo": "Office"},
            ],
            data_dir=self.data_dir,
        )
        wcon = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            wcon.execute(
                "UPDATE txn_review SET status = 'needs_review' WHERE bank_txn_id = ?",
                (split_id,),
            )
            wcon.commit()
        finally:
            wcon.close()

        # Import matching savings inflows and run pair_transfers
        import_bank_csv(
            slug,
            sav["id"],
            (
                b"Date,Description,Amount\n"
                b"2026-04-01,ONLINE TRANSFER FROM CHECKING,500.00\n"
                b"2026-04-05,ONLINE TRANSFER FROM CHECKING,300.00\n"
                b"2026-04-10,ONLINE TRANSFER FROM CHECKING,200.00\n"
            ),
            filename="sav.csv",
            run_transfer_pairing=False,
            data_dir=self.data_dir,
        )

        res = pair_transfers(slug, window_days=4, data_dir=self.data_dir)
        # ONLY the normal $200 transfer pair should be paired!
        self.assertEqual(res["paired_count"], 1)
        self.assertEqual(res["pairs"][0]["outflow_txn_id"], normal_out_id)

        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            tr_ready = dict(
                con.execute(
                    "SELECT status, target_account_code, paired_bank_txn_id FROM txn_review WHERE bank_txn_id = ?",
                    (ready_id,),
                ).fetchone()
            )
            tr_split = dict(
                con.execute(
                    "SELECT status, splits_json, paired_bank_txn_id FROM txn_review WHERE bank_txn_id = ?",
                    (split_id,),
                ).fetchone()
            )
        finally:
            con.close()

        self.assertEqual(tr_ready["status"], "ready")
        self.assertEqual(tr_ready["target_account_code"], "1099")
        self.assertIsNone(tr_ready["paired_bank_txn_id"])

        self.assertIsNone(tr_split["paired_bank_txn_id"])
        self.assertEqual(len(json.loads(tr_split["splits_json"])), 2)

    # -------------------------------------------------------------------------
    # 4. Form 1099-NEC vs. 1099-MISC tagging in compute_1099_nec_worksheet()
    # -------------------------------------------------------------------------

    def test_1099_nec_vs_1099_misc_form_type_and_box_tagging(self) -> None:
        slug = "form-1099-misc"
        create_workspace(slug, "Form Tagging LLC", tax_year=2026, data_dir=self.data_dir)
        chk = add_bank_account(
            slug,
            account_code="1010",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=0,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )

        v_contractor = upsert_vendor(
            slug,
            name="Jane Dev LLC",
            tax_classification="single_member_llc",
            w9_status="received",
            tin_last4="1111",
            data_dir=self.data_dir,
        )
        v_landlord = upsert_vendor(
            slug,
            name="Main St Properties LLC",
            tax_classification="partnership_llc",
            w9_status="missing",
            data_dir=self.data_dir,
        )
        v_equip_rent = upsert_vendor(
            slug,
            name="Sunbelt Equipment Rentals",
            tax_classification="individual_sole_prop",
            w9_status="received",
            tin_last4="2222",
            data_dir=self.data_dir,
        )
        v_corp_med = upsert_vendor(
            slug,
            name="Metro Health Clinic Inc",
            tax_classification="c_corp",
            is_legal_or_medical=True,
            w9_status="missing",
            data_dir=self.data_dir,
        )
        v_corp_legal = upsert_vendor(
            slug,
            name="Apex Law Firm PC",
            tax_classification="c_corp",
            is_legal_or_medical=True,
            w9_status="received",
            tin_last4="3333",
            data_dir=self.data_dir,
        )

        csv_bytes = (
            b"Date,Description,Amount\n"
            b"2026-02-01,JANE DEV LLC,-2500.00\n"
            b"2026-02-02,MAIN ST PROPERTIES,-3000.00\n"
            b"2026-02-03,SUNBELT RENTALS,-2200.00\n"
            b"2026-02-04,METRO HEALTH CLINIC,-2400.00\n"
            b"2026-02-05,APEX LAW FIRM,-2600.00\n"
            b"2026-02-06,UNMAPPED LANDLORD,-2100.00\n"
            b"2026-02-07,UNMAPPED FREELANCER,-2300.00\n"
        )
        import_bank_csv(
            slug,
            chk["id"],
            csv_bytes,
            filename="feb_1099.csv",
            data_dir=self.data_dir,
        )

        q = get_review_queue(slug, data_dir=self.data_dir)
        by_desc = {
            t["raw_description"]: t["bank_txn_id"]
            for g in q["groups"]
            for t in g["transactions"]
        }

        approve_transactions(
            slug, [by_desc["JANE DEV LLC"]], target_account_code="6110", vendor_id=v_contractor["id"], data_dir=self.data_dir
        )
        approve_transactions(
            slug, [by_desc["MAIN ST PROPERTIES"]], target_account_code="6202", vendor_id=v_landlord["id"], data_dir=self.data_dir
        )
        approve_transactions(
            slug, [by_desc["SUNBELT RENTALS"]], target_account_code="6201", vendor_id=v_equip_rent["id"], data_dir=self.data_dir
        )
        approve_transactions(
            slug, [by_desc["METRO HEALTH CLINIC"]], target_account_code="6170", vendor_id=v_corp_med["id"], data_dir=self.data_dir
        )
        approve_transactions(
            slug, [by_desc["APEX LAW FIRM"]], target_account_code="6170", vendor_id=v_corp_legal["id"], data_dir=self.data_dir
        )
        approve_transactions(
            slug, [by_desc["UNMAPPED LANDLORD"]], target_account_code="6202", data_dir=self.data_dir
        )
        approve_transactions(
            slug, [by_desc["UNMAPPED FREELANCER"]], target_account_code="6110", data_dir=self.data_dir
        )

        post_ready_transactions(slug, data_dir=self.data_dir)

        ws = compute_1099_nec_worksheet(slug, tax_year=2026, data_dir=self.data_dir)
        by_vendor = {v["vendor_name"]: v for v in ws["vendors"]}
        by_unmapped = {u["payee"]: u for u in ws["unmapped_payees"]}

        # Contractor -> 1099-NEC Box 1
        self.assertEqual(by_vendor["Jane Dev LLC"]["form_type"], "1099-NEC")
        self.assertEqual(by_vendor["Jane Dev LLC"]["form_box"], "Box 1 (Nonemployee Compensation)")
        self.assertTrue(by_vendor["Jane Dev LLC"]["requires_1099_nec"])

        # Office & Property Rent (6202) -> 1099-MISC Box 1 (Rents)
        self.assertEqual(by_vendor["Main St Properties LLC"]["form_type"], "1099-MISC")
        self.assertEqual(by_vendor["Main St Properties LLC"]["form_box"], "Box 1 (Rents)")
        self.assertTrue(by_vendor["Main St Properties LLC"]["requires_1099_nec"])

        # Equipment & Vehicle Rent (6201) -> 1099-MISC Box 1 (Rents)
        self.assertEqual(by_vendor["Sunbelt Equipment Rentals"]["form_type"], "1099-MISC")
        self.assertEqual(by_vendor["Sunbelt Equipment Rentals"]["form_box"], "Box 1 (Rents)")

        # Corporate Medical (is_legal_or_medical=1) -> 1099-MISC Box 6 (Medical & Health Care)
        self.assertFalse(by_vendor["Metro Health Clinic Inc"]["is_exempt"])
        self.assertEqual(by_vendor["Metro Health Clinic Inc"]["form_type"], "1099-MISC")
        self.assertEqual(by_vendor["Metro Health Clinic Inc"]["form_box"], "Box 6 (Medical & Health Care)")

        # Corporate Legal (is_legal_or_medical=1) -> 1099-NEC Box 1 (Nonemployee Compensation)
        self.assertFalse(by_vendor["Apex Law Firm PC"]["is_exempt"])
        self.assertEqual(by_vendor["Apex Law Firm PC"]["form_type"], "1099-NEC")
        self.assertEqual(by_vendor["Apex Law Firm PC"]["form_box"], "Box 1 (Nonemployee Compensation)")

        # W-9 chase list also carries form_type & form_box
        chase_by_name = {c["vendor_name"]: c for c in ws["w9_chase_list"]}
        self.assertEqual(chase_by_name["Main St Properties LLC"]["form_type"], "1099-MISC")
        self.assertEqual(chase_by_name["Metro Health Clinic Inc"]["form_type"], "1099-MISC")

        # Unmapped payees carry form_type & form_box
        self.assertEqual(by_unmapped["UNMAPPED LANDLORD"]["form_type"], "1099-MISC")
        self.assertEqual(by_unmapped["UNMAPPED LANDLORD"]["form_box"], "Box 1 (Rents)")
        self.assertEqual(by_unmapped["UNMAPPED FREELANCER"]["form_type"], "1099-NEC")
        self.assertEqual(by_unmapped["UNMAPPED FREELANCER"]["form_box"], "Box 1 (Nonemployee Compensation)")


if __name__ == "__main__":
    unittest.main()
