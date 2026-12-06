"""Red-Team Review C hardening tests (C1–C7) for guardrails, client Q&A, and prior-month drift."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from local_cpa.client_qa import import_client_answers, promote_client_answer_to_rule
from local_cpa.guardrails import (
    _canonical_vendor_stem,
    detect_missing_recurring_deposits,
    detect_vendor_alias_clusters,
)
from local_cpa.review import (
    approve_transactions,
    flag_ask_client,
    get_review_queue,
    mark_transfer,
    post_ready_transactions,
    signoff_review_transactions,
    split_transaction,
    upsert_rule,
)
from local_cpa.smb_intake import import_bank_csv
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    open_workspace_ledger_ro,
)


class TestRedTeamGuardrailsFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.slug = "rt-c-client"
        create_workspace(
            self.slug,
            display_name="Red Team C LLC",
            template="schedule-c-cash",
            tax_year=2026,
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

    def _get_txns(self) -> list[dict]:
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            return [
                dict(r)
                for r in con.execute(
                    """
                    SELECT bt.id, bt.bank_account_id, bt.txn_date, bt.norm_payee,
                           bt.raw_description, bt.signed_cents,
                           tr.status, tr.target_account_code, tr.splits_json,
                           tr.paired_bank_txn_id, tr.client_answer, tr.review_note,
                           tr.reviewed_by, tr.reviewed_at
                    FROM bank_txns bt
                    JOIN txn_review tr ON tr.bank_txn_id = bt.id
                    ORDER BY bt.id ASC
                    """
                ).fetchall()
            ]
        finally:
            con.close()

    # ------------------------------------------------------------------
    # C1: Scope detect_vendor_alias_clusters to eff_year date range
    # ------------------------------------------------------------------
    def test_c1_vendor_alias_clusters_scoped_to_eff_year(self) -> None:
        csv_2025 = (
            "Date,Description,Amount\n"
            "2025-11-15,ACH DEBIT ACME LLC,-1200.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            csv_2025,
            filename="chk_2025.csv",
            opening_balance_cents=500_000,
            closing_balance_cents=380_000,
            data_dir=self.data_dir,
        )
        csv_2026 = (
            "Date,Description,Amount\n"
            "2026-02-10,ACH DEBIT ACME CONSULTING,-1200.00\n"
            "2026-03-10,ACH DEBIT ACME SERVICES,-500.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            csv_2026,
            filename="chk_2026.csv",
            opening_balance_cents=380_000,
            closing_balance_cents=210_000,
            data_dir=self.data_dir,
        )

        # In 2026, combined ACME spend is $1,200 + $500 = $1,700 (< $2,000 TY26 threshold).
        # Without date scoping, 2025's $1,200 would inflate it to $2,900 and falsely trigger splits_1099_threshold.
        res_2026 = detect_vendor_alias_clusters(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(res_2026["tax_year"], 2026)
        self.assertEqual(res_2026["cluster_count"], 1)
        acme_cluster = res_2026["clusters"][0]
        self.assertEqual(acme_cluster["combined_reportable_rail_cents"], 170_000)
        self.assertFalse(acme_cluster["splits_1099_threshold"])
        self.assertNotIn("ACME LLC", acme_cluster["aliases"])

        # In 2025, only one ACME alias exists -> no cluster.
        res_2025 = detect_vendor_alias_clusters(self.slug, tax_year=2025, data_dir=self.data_dir)
        self.assertEqual(res_2025["tax_year"], 2025)
        self.assertEqual(res_2025["cluster_count"], 0)

    # ------------------------------------------------------------------
    # C2: Generic/payment-rail false positives, transitivity, & transfers
    # ------------------------------------------------------------------
    def test_c2_canonical_stem_strips_generic_and_rail_tokens(self) -> None:
        for generic in (
            "CHECK 101",
            "CHECK 102",
            "ONLINE TRANSFER",
            "ZELLE",
            "VENMO",
            "WIRE",
            "ACH",
            "ATM",
            "CASH",
            "DEPOSIT",
            "WITHDRAWAL",
            "FEE",
            "INTEREST",
            "AUTOPAY",
            "PAYMENT",
            "THE LLC INC",
        ):
            self.assertEqual(
                _canonical_vendor_stem(generic),
                "",
                f"Expected empty stem for generic/rail string {generic!r}",
            )
        self.assertEqual(_canonical_vendor_stem("ZELLE JOHN DOE"), "JOHN DOE")
        self.assertEqual(_canonical_vendor_stem("ZELLE JANE SMITH"), "JANE SMITH")

    def test_c2_no_false_clusters_for_rails_transitivity_or_transfers(self) -> None:
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-02-01,CHECK 101,-1100.00\n"
            "2026-02-02,CHECK 102,-1100.00\n"
            "2026-02-03,ZELLE,-500.00\n"
            "2026-02-04,ZELLE JOHN DOE,-1200.00\n"
            "2026-02-05,ZELLE JANE SMITH,-1200.00\n"
            "2026-02-06,ONLINE TRANSFER TO SAVINGS,-1500.00\n"
            "2026-02-07,ONLINE TRANSFER FROM SAVINGS,-1500.00\n"
            "2026-02-08,CHASE CREDIT CRD AUTOPAY,-1000.00\n"
            "2026-02-09,CHASE CREDIT CRD EPAY,-1000.00\n"
            "2026-02-10,APEX CLEARING ONE,-1200.00\n"
            "2026-02-11,APEX CLEARING TWO,-1200.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_rails.csv",
            opening_balance_cents=2_000_000,
            closing_balance_cents=840_000,
            data_dir=self.data_dir,
        )

        # Mark APEX CLEARING ONE -> 1099 Transfers Clearing, and pair APEX CLEARING TWO with a card inflow
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-02-11,APEX CLEARING TWO,1200.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.amex["id"],
            cc_csv,
            filename="amex_pair.csv",
            opening_balance_cents=120_000,
            closing_balance_cents=0,
            data_dir=self.data_dir,
        )

        txns = self._get_txns()
        apex_one = next(t for t in txns if t["norm_payee"] == "APEX CLEARING ONE")
        apex_two_chk = next(
            t for t in txns
            if t["norm_payee"] == "APEX CLEARING TWO" and t["bank_account_id"] == self.checking["id"]
        )
        apex_two_cc = next(
            t for t in txns
            if t["norm_payee"] == "APEX CLEARING TWO" and t["bank_account_id"] == self.amex["id"]
        )
        approve_transactions(
            self.slug,
            [apex_one["id"]],
            target_account_code="1099",
            data_dir=self.data_dir,
        )
        mark_transfer(
            self.slug,
            apex_two_chk["id"],
            paired_bank_txn_id=apex_two_cc["id"],
            data_dir=self.data_dir,
        )

        res = detect_vendor_alias_clusters(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(res["cluster_count"], 0, f"Unexpected false-positive clusters: {res['clusters']}")

    # ------------------------------------------------------------------
    # C3: Prevent excluded_dup staged_id fallthrough in import_client_answers
    # ------------------------------------------------------------------
    def test_c3_excluded_dup_staged_id_does_not_fallthrough_to_payee_key(self) -> None:
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-03-01,RIVERFRONT PRINTING CO,-200.00\n"
            "2026-03-10,RIVERFRONT PRINTING CO,-350.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_dup.csv",
            opening_balance_cents=100_000,
            closing_balance_cents=45_000,
            data_dir=self.data_dir,
        )
        txns = self._get_txns()
        self.assertEqual(len(txns), 2)
        dup_id = txns[0]["id"]
        open_id = txns[1]["id"]

        # Mark first row as excluded_dup and second row as ask_client
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("UPDATE txn_review SET status = 'excluded_dup' WHERE bank_txn_id = ?", (dup_id,))
            con.commit()
        finally:
            con.close()
        flag_ask_client(self.slug, [open_id], "Business purpose?", data_dir=self.data_dir)

        qa_csv = (
            "staged_id,payee_key,client_answer,suggested_account_hint\n"
            f"{dup_id},RIVERFRONT PRINTING CO,Client flyers,6180\n"
        )
        res = import_client_answers(self.slug, qa_csv, data_dir=self.data_dir)
        self.assertEqual(res["imported_count"], 0)
        self.assertEqual(res["matched_txn_ids"], [])
        self.assertTrue(
            any("excluded_dup" in w for w in res["warnings"]),
            f"Expected excluded_dup warning, got {res['warnings']}",
        )

        # Open row with the same payee must remain untouched
        after_open = next(t for t in self._get_txns() if t["id"] == open_id)
        self.assertEqual(after_open["status"], "ask_client")
        self.assertEqual(after_open["client_answer"], "")
        self.assertNotEqual(after_open["target_account_code"], "6180")

    # ------------------------------------------------------------------
    # C4: Protect ready rows & block self-referencing / split / paired hints
    # ------------------------------------------------------------------
    def test_c4_self_ref_split_paired_and_ready_signoff_protection(self) -> None:
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-03-01,SELF REF VENDOR,-100.00\n"
            "2026-03-02,SPLIT VENDOR,-300.00\n"
            "2026-03-03,PAIRED TRANSFER OUT,-400.00\n"
            "2026-03-04,READY SIGNED VENDOR,-250.00\n"
            "2026-03-05,READY UNCHANGED VENDOR,-150.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_c4.csv",
            opening_balance_cents=500_000,
            closing_balance_cents=380_000,
            data_dir=self.data_dir,
        )
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-03-03,PAIRED TRANSFER IN,400.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.amex["id"],
            cc_csv,
            filename="amex_c4.csv",
            opening_balance_cents=40_000,
            closing_balance_cents=0,
            data_dir=self.data_dir,
        )

        txns = self._get_txns()
        by_payee = {t["norm_payee"]: t for t in txns}
        self_ref_id = by_payee["SELF REF VENDOR"]["id"]
        split_id = by_payee["SPLIT VENDOR"]["id"]
        paired_out_id = by_payee["PAIRED TRANSFER OUT"]["id"]
        paired_in_id = by_payee["PAIRED TRANSFER IN"]["id"]
        ready_changed_id = by_payee["READY SIGNED VENDOR"]["id"]
        ready_same_id = by_payee["READY UNCHANGED VENDOR"]["id"]

        # Set up split row
        split_transaction(
            self.slug,
            split_id,
            [
                {"account_code": "6180", "signed_cents": -20_000, "memo": "Supplies"},
                {"account_code": "6220", "signed_cents": -10_000, "memo": "Tools"},
            ],
            data_dir=self.data_dir,
        )
        # Set up paired row
        mark_transfer(self.slug, paired_out_id, paired_bank_txn_id=paired_in_id, data_dir=self.data_dir)
        # Set up two signed-off ready rows
        approve_transactions(
            self.slug,
            [ready_changed_id, ready_same_id],
            target_account_code="6180",
            actor="prep_cpa",
            data_dir=self.data_dir,
        )
        signoff_review_transactions(
            self.slug,
            [ready_changed_id, ready_same_id],
            reviewer="reviewer_cpa",
            data_dir=self.data_dir,
        )

        qa_csv = (
            "staged_id,payee_key,client_answer,suggested_account_hint\n"
            f"{self_ref_id},SELF REF VENDOR,Bank fee,1010\n"
            f"{split_id},SPLIT VENDOR,Mixed order,6220\n"
            f"{paired_out_id},PAIRED TRANSFER OUT,Card payoff,6180\n"
            f"{ready_changed_id},READY SIGNED VENDOR,Actually travel,6241\n"
            f"{ready_same_id},READY UNCHANGED VENDOR,Confirmed office supplies,6180\n"
        )
        res = import_client_answers(self.slug, qa_csv, data_dir=self.data_dir)
        self.assertEqual(res["imported_count"], 5)

        after = {t["id"]: t for t in self._get_txns()}

        # 1. Self-referencing bank account (1010) ignored with warning
        self.assertNotEqual(after[self_ref_id]["target_account_code"], "1010")
        self.assertTrue(any("own bank account" in w for w in res["warnings"]))

        # 2. Split row hint ignored with warning
        self.assertIsNone(after[split_id]["target_account_code"])
        self.assertTrue(any("existing split lines" in w for w in res["warnings"]))

        # 3. Transfer-paired row hint ignored with warning
        self.assertNotEqual(after[paired_out_id]["target_account_code"], "6180")
        self.assertTrue(any("transfer-paired" in w for w in res["warnings"]))

        # 4. Ready row with CHANGED hint demoted to needs_review & sign-off cleared
        self.assertEqual(after[ready_changed_id]["target_account_code"], "6241")
        self.assertEqual(after[ready_changed_id]["status"], "needs_review")
        self.assertEqual(after[ready_changed_id]["reviewed_by"], "")
        self.assertEqual(after[ready_changed_id]["reviewed_at"], "")

        # 5. Ready row with UNCHANGED hint preserves ready status & sign-off
        self.assertEqual(after[ready_same_id]["target_account_code"], "6180")
        self.assertEqual(after[ready_same_id]["status"], "ready")
        self.assertEqual(after[ready_same_id]["reviewed_by"], "reviewer_cpa")
        self.assertNotEqual(after[ready_same_id]["reviewed_at"], "")

    # ------------------------------------------------------------------
    # C5: Exclude transfer & bank/card legs in link_hist prior-month drift
    # ------------------------------------------------------------------
    def test_c5_link_hist_excludes_transfers_and_bank_legs_from_drift(self) -> None:
        # Month 1: paired transfer between checking (1010) and Amex (2110) with payee "AMEX PAYMENT"
        chk_m1 = (
            "Date,Description,Amount\n"
            "2026-01-15,AMEX PAYMENT,-500.00\n"
        ).encode("utf-8")
        cc_m1 = (
            "Date,Description,Amount\n"
            "2026-01-15,AMEX PAYMENT,500.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_m1,
            filename="chk_jan.csv",
            opening_balance_cents=100_000,
            closing_balance_cents=50_000,
            data_dir=self.data_dir,
        )
        import_bank_csv(
            self.slug,
            self.amex["id"],
            cc_m1,
            filename="amex_jan.csv",
            opening_balance_cents=50_000,
            closing_balance_cents=0,
            data_dir=self.data_dir,
        )
        txns = self._get_txns()
        chk_id = next(t["id"] for t in txns if t["bank_account_id"] == self.checking["id"])
        cc_id = next(t["id"] for t in txns if t["bank_account_id"] == self.amex["id"])
        mark_transfer(self.slug, chk_id, paired_bank_txn_id=cc_id, data_dir=self.data_dir)
        post_ready_transactions(self.slug, data_dir=self.data_dir)

        # Month 2: staged transaction with the same payee and target_account_code='1099'
        chk_m2 = (
            "Date,Description,Amount\n"
            "2026-02-15,AMEX PAYMENT,-600.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_m2,
            filename="chk_feb.csv",
            opening_balance_cents=50_000,
            closing_balance_cents=-10_000,
            data_dir=self.data_dir,
        )

        q = get_review_queue(self.slug, status_filter="needs_review", data_dir=self.data_dir)
        self.assertEqual(len(q["groups"]), 1)
        grp = q["groups"][0]
        self.assertFalse(grp["category_drift"])
        self.assertIsNone(grp["prior_posted_account_code"])

    # ------------------------------------------------------------------
    # C6: Exclude credit_card accounts from max_ym in detect_missing_recurring_deposits
    # ------------------------------------------------------------------
    def test_c6_missing_recurring_deposits_excludes_credit_card_from_max_ym(self) -> None:
        # Checking has recurring retainer deposits in Jan, Feb, Mar 2026 (no Apr checking statement yet)
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-01-05,ACME RETAINER DEPOSIT,2500.00\n"
            "2026-02-05,ACME RETAINER DEPOSIT,2500.00\n"
            "2026-03-05,ACME RETAINER DEPOSIT,2500.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_q1.csv",
            opening_balance_cents=100_000,
            closing_balance_cents=850_000,
            data_dir=self.data_dir,
        )

        # Credit card already has an April 2026 charge imported
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-04-02,ADOBE CREATIVE CLOUD,-59.99\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.amex["id"],
            cc_csv,
            filename="amex_apr.csv",
            opening_balance_cents=0,
            closing_balance_cents=5_999,
            data_dir=self.data_dir,
        )

        # Default as_of_month must be 2026-03 (latest non-credit-card month), NOT 2026-04.
        # Therefore ACME RETAINER DEPOSIT (present in 2026-03) must NOT be flagged as missing.
        findings = detect_missing_recurring_deposits(self.slug, data_dir=self.data_dir)
        self.assertEqual(findings, [])

    # ------------------------------------------------------------------
    # C7: Case-insensitive exact-rule dedup & stored priority in promote_client_answer_to_rule
    # ------------------------------------------------------------------
    def test_c7_promote_rule_case_insensitive_dedup_and_preserves_priority(self) -> None:
        chk_csv = (
            "Date,Description,Amount\n"
            "2026-03-12,BRIGHTLEAF DESIGN,-300.00\n"
        ).encode("utf-8")
        import_bank_csv(
            self.slug,
            self.checking["id"],
            chk_csv,
            filename="chk_c7.csv",
            opening_balance_cents=100_000,
            closing_balance_cents=70_000,
            data_dir=self.data_dir,
        )
        txn_id = self._get_txns()[0]["id"]
        flag_ask_client(self.slug, [txn_id], "What is this?", data_dir=self.data_dir)

        # Create an existing exact rule with different casing/whitespace and custom priority=42
        existing_rule = upsert_rule(
            self.slug,
            pattern="  brightleaf design  ",
            match_type="exact",
            target_account_code="6180",
            priority=42,
            data_dir=self.data_dir,
        )
        existing_rule_id = existing_rule["id"]

        qa_csv = (
            "staged_id,payee_key,client_answer,suggested_account_hint\n"
            f"{txn_id},BRIGHTLEAF DESIGN,Marketing brochure design,6080\n"
        )
        imp = import_client_answers(self.slug, qa_csv, data_dir=self.data_dir)
        qa_id = imp["qa_ids"][0]

        promo = promote_client_answer_to_rule(self.slug, qa_id, "6080", data_dir=self.data_dir)
        self.assertEqual(promo["promoted_rule_id"], existing_rule_id)
        self.assertEqual(promo["rule"]["id"], existing_rule_id)
        self.assertEqual(promo["rule"]["priority"], 42)
        self.assertEqual(promo["rule"]["version"], 2)
        self.assertEqual(promo["rule"]["target_account_code"], "6080")

        # Verify no duplicate rule row was inserted
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            cnt = con.execute(
                "SELECT COUNT(*) AS cnt FROM rules WHERE UPPER(TRIM(pattern)) = 'BRIGHTLEAF DESIGN' AND match_type = 'exact'"
            ).fetchone()["cnt"]
            self.assertEqual(cnt, 1)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
