"""Regression tests for v0.5.1 Accounting Controls, Period Locks, Roll-Forward, Reconcile & 1099 hardening."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from local_cpa.ledger import (
    add_account,
    init_ledger,
    open_ledger,
    post_entry,
    reverse_entry,
    to_cents,
    trial_balance,
    verify_chain,
)
from local_cpa.reconcile import (
    compute_reconciliation,
    finalize_reconciliation,
    save_draft_reconciliation,
    signoff_reconciliation,
)
from local_cpa.review import (
    approve_transactions,
    get_review_queue,
    post_ready_transactions,
    reclass_posted_entry,
    reverse_and_reopen_txn,
    signoff_review_transactions,
)
from local_cpa.roll_forward import roll_forward_workspace
from local_cpa.schema_smb import (
    ensure_smb_schema,
    get_active_period_lock,
    set_period_lock,
    set_workspace_policy,
)
from local_cpa.smb_intake import import_bank_csv
from local_cpa.tax_1099 import _classify_1099_form_and_box, compute_1099_nec_worksheet
from local_cpa.tax_tables import DEFAULT_1065_TAX_MAP, DEFAULT_1120S_TAX_MAP
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    resolve_workspace_paths,
)


class TestPeriodLockAndHmacHardening(unittest.TestCase):
    def test_set_period_lock_refuses_hmac_downgrade_and_non_ascii_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Create a plain sha256 ledger without HMAC key
            db = Path(td) / "plain.sqlite"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LOCAL_CPA_HMAC_KEY", None)
                init_ledger(db, template="schedule-c-cash")
                post_entry(
                    db,
                    entry_date="2026-01-15",
                    fund_code="MAIN",
                    description="Initial revenue",
                    lines=[
                        {"account_code": "1010", "debit": "500.00"},
                        {"account_code": "4010", "credit": "500.00"},
                    ],
                )

            # Setting LOCAL_CPA_HMAC_KEY against a sha256 ledger must fail closed in set_period_lock
            with mock.patch.dict(os.environ, {"LOCAL_CPA_HMAC_KEY": "super-secret-test-key"}):
                with self.assertRaisesRegex(ValueError, "downgrade"):
                    set_period_lock(db, "soft_lock", "2026-01-31", "Month end close")

            # 2. Create an HMAC ledger, tamper key_fingerprint with non-ASCII bytes -> clean ValueError (no UnicodeEncodeError)
            db_hmac = Path(td) / "hmac.sqlite"
            with mock.patch.dict(os.environ, {"LOCAL_CPA_HMAC_KEY": "super-secret-test-key"}):
                init_ledger(db_hmac, template="schedule-c-cash")
                con = open_ledger(db_hmac)
                try:
                    con.execute("UPDATE ledger_meta SET value = ? WHERE key = 'key_fingerprint'", ("bad-\u2603-fp",))
                    con.commit()
                finally:
                    con.close()

                with self.assertRaisesRegex(ValueError, "HMAC key missing or does not match"):
                    set_period_lock(db_hmac, "hard_lock", "2026-12-31", "Year end close")

    def test_get_active_period_lock_newer_soft_lock_not_masked_and_roll_forward_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "lock-precedence-2026"
            create_workspace(slug, "Lock Precedence LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)

            post_entry(
                paths.books_db,
                entry_date="2026-06-15",
                fund_code="MAIN",
                description="Revenue",
                lines=[
                    {"account_code": "1010", "debit": "1000.00"},
                    {"account_code": "4010", "credit": "1000.00"},
                ],
            )

            set_period_lock(paths.books_db, "hard_lock", "2025-12-31", "2025 closed", actor="partner")
            set_period_lock(paths.books_db, "soft_lock", "2026-12-31", "2026 soft closed", actor="cpa")

            con = open_ledger(paths.books_db)
            try:
                active = get_active_period_lock(con)
                self.assertIsNotNone(active)
                assert active is not None
                self.assertEqual(active["event_type"], "soft_lock")
                self.assertEqual(active["lock_through_date"], "2026-12-31")
                self.assertEqual(active["active_hard_lock_through_date"], "2025-12-31")
            finally:
                con.close()

            # roll_forward with require_closed=True must succeed because 2026-12-31 soft_lock is visible
            rf = roll_forward_workspace(
                slug,
                target_slug="lock-precedence-2027",
                target_tax_year=2027,
                require_closed=True,
                data_dir=dd,
            )
            self.assertTrue(rf["balance_sheet_balanced"])

            # On tie (2026-12-31 hard_lock + 2026-12-31 soft_lock), hard_lock wins
            set_period_lock(paths.books_db, "hard_lock", "2026-12-31", "2026 hard closed", actor="partner")
            con = open_ledger(paths.books_db)
            try:
                active = get_active_period_lock(con)
                assert active is not None
                self.assertEqual(active["event_type"], "hard_lock")
                self.assertEqual(active["lock_through_date"], "2026-12-31")
                self.assertEqual(active["active_hard_lock_through_date"], "2026-12-31")
            finally:
                con.close()


class TestRollForwardHardening(unittest.TestCase):
    def test_contra_liability_rolls_forward_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "bond-discount-2025"
            create_workspace(slug, "Bond Discount Corp", template="s-corp-1120s", tax_year=2025, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)

            add_account(paths.books_db, "2505", "Discount on Bonds Payable", "CONTRA_LIABILITY")
            # Issue $10,000 bond at $9,500 cash ($500 discount)
            post_entry(
                paths.books_db,
                entry_date="2025-07-01",
                fund_code="MAIN",
                description="Bond issuance at discount",
                lines=[
                    {"account_code": "1010", "debit": "9500.00"},
                    {"account_code": "2505", "debit": "500.00"},
                    {"account_code": "2500", "credit": "10000.00"},
                ],
            )

            rf = roll_forward_workspace(slug, target_slug="bond-discount-2026", target_tax_year=2026, data_dir=dd)
            self.assertTrue(rf["balance_sheet_balanced"])

            tgt_paths = resolve_workspace_paths("bond-discount-2026", data_dir=dd)
            tb = trial_balance(tgt_paths.books_db, as_of="2026-01-01")
            self.assertTrue(tb["balanced"])
            bal = {
                a["account_code"]: to_cents(a["debit_balance"]) - to_cents(a["credit_balance"])
                for a in tb["accounts"]
            }
            self.assertEqual(bal["1010"], 950000)
            self.assertEqual(bal["2505"], 50000)
            self.assertEqual(bal["2500"], -1000000)

    def test_scorp_3300_closes_to_3000_and_3200_closes_to_3100_and_tax_profile_resets_prior_year(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "scorp-1368-2025"
            create_workspace(slug, "S-Corp 1368 Inc", template="s-corp-1120s", tax_year=2025, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)

            # Seed tax_profile with non-zero prior-year safe-harbor figures + persistent fields
            con = open_workspace_ledger(slug, data_dir=dd)
            try:
                ensure_smb_schema(con)
                con.execute(
                    """
                    INSERT OR REPLACE INTO tax_profile(
                        tax_year, entity_type, filing_status, accounting_basis,
                        prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents,
                        is_sstb, updated_at
                    ) VALUES (2025, 's_corp', 'mfj', 'accrual', 4500000, 22000000, 12000000, 1, '2025-12-31T00:00:00Z')
                    """
                )
                con.commit()
            finally:
                con.close()

            post_entry(
                paths.books_db,
                entry_date="2025-01-01",
                fund_code="MAIN",
                description="Initial stock",
                lines=[
                    {"account_code": "1010", "debit": "10000.00"},
                    {"account_code": "3000", "credit": "10000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-05-01",
                fund_code="MAIN",
                description="Revenue",
                lines=[
                    {"account_code": "1010", "debit": "20000.00"},
                    {"account_code": "4010", "credit": "20000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-08-01",
                fund_code="MAIN",
                description="Distribution",
                lines=[
                    {"account_code": "3200", "debit": "4000.00"},
                    {"account_code": "1010", "credit": "4000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-10-01",
                fund_code="MAIN",
                description="Capital contribution",
                lines=[
                    {"account_code": "1010", "debit": "1500.00"},
                    {"account_code": "3300", "credit": "1500.00"},
                ],
            )

            rf = roll_forward_workspace(slug, target_slug="scorp-1368-2026", target_tax_year=2026, data_dir=dd)
            self.assertTrue(rf["balance_sheet_balanced"])

            tgt_paths = resolve_workspace_paths("scorp-1368-2026", data_dir=dd)
            tb = trial_balance(tgt_paths.books_db, as_of="2026-01-01")
            bal = {
                a["account_code"]: to_cents(a["credit_balance"]) - to_cents(a["debit_balance"])
                for a in tb["accounts"]
            }
            # 3000 = $10,000 + $1,500 (from 3300) = $11,500
            self.assertEqual(bal["3000"], 1150000)
            # 3100 (AAA/RE) = $20,000 NI - $4,000 (from 3200) = $16,000
            self.assertEqual(bal["3100"], 1600000)
            self.assertEqual(bal.get("3200", 0), 0)
            self.assertEqual(bal.get("3300", 0), 0)

            # Verify tax_profile preserved persistent fields and reset prior_year_tax/agi to 0
            tcon = open_workspace_ledger("scorp-1368-2026", data_dir=dd)
            try:
                tp = tcon.execute("SELECT * FROM tax_profile WHERE tax_year = 2026").fetchone()
                self.assertIsNotNone(tp)
                assert tp is not None
                self.assertEqual(tp["entity_type"], "s_corp")
                self.assertEqual(tp["filing_status"], "mfj")
                self.assertEqual(tp["accounting_basis"], "accrual")
                self.assertEqual(int(tp["w2_wages_cents"]), 12000000)
                self.assertEqual(int(tp["is_sstb"]), 1)
                self.assertEqual(int(tp["prior_year_tax_cents"]), 0)
                self.assertEqual(int(tp["prior_year_agi_cents"]), 0)
            finally:
                tcon.close()


class TestReconcileMonth2WithTimingItems(unittest.TestCase):
    def test_month2_succeeds_after_month1_dit_and_oc_and_blocks_genuine_discontinuity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "recon-m1-dit-m2"
            create_workspace(slug, "Recon Timing LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            chk = add_bank_account(
                slug, account_code="1010", kind="checking", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd
            )

            # Jan 31: GL records a $200 deposit in transit and a $50 outstanding check -> GL closing = $1,150
            post_entry(
                paths.books_db,
                entry_date="2026-01-31",
                fund_code="MAIN",
                description="Deposit in transit",
                lines=[
                    {"account_code": "1010", "debit": "200.00"},
                    {"account_code": "4010", "credit": "200.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2026-01-31",
                fund_code="MAIN",
                description="Outstanding check #101",
                lines=[
                    {"account_code": "6180", "debit": "50.00"},
                    {"account_code": "1010", "credit": "50.00"},
                ],
            )

            # Month 1 (Jan): bank statement closing = $1,000; +$200 DIT - $50 OC = $1,150 == GL closing
            m1 = finalize_reconciliation(
                slug,
                chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100000,
                closing_cents=100000,
                deposits_in_transit=[{"date": "2026-01-31", "amount_cents": 20000, "description": "Jan 31 deposit"}],
                outstanding_checks=[{"date": "2026-01-31", "amount_cents": 5000, "ref": "CHK-101"}],
                reconciled_by="cpa",
                data_dir=dd,
            )
            self.assertEqual(m1["status"], "reconciled")

            # Month 2 (Feb): DIT and OC clear on bank statement (opening $1,000 -> closing $1,150), no new Feb GL entries
            m2_metrics = compute_reconciliation(
                slug,
                chk["id"],
                period_start="2026-02-01",
                period_end="2026-02-28",
                opening_cents=100000,
                closing_cents=115000,
                data_dir=dd,
            )
            self.assertEqual(m2_metrics["opening_variance_cents"], 0)
            self.assertEqual(m2_metrics["variance_cents"], 0)
            self.assertTrue(m2_metrics["can_reconcile"])

            # Wrong statement opening ($1,050 instead of $1,000) MUST still be blocked
            m2_bad_open = compute_reconciliation(
                slug,
                chk["id"],
                period_start="2026-02-01",
                period_end="2026-02-28",
                opening_cents=105000,
                closing_cents=115000,
                data_dir=dd,
            )
            self.assertFalse(m2_bad_open["can_reconcile"])
            self.assertTrue(any("Opening balance variance" in r for r in m2_bad_open["blocking_reasons"]))

            # Valid Month 2 finalization succeeds
            m2_fin = finalize_reconciliation(
                slug,
                chk["id"],
                period_start="2026-02-01",
                period_end="2026-02-28",
                opening_cents=100000,
                closing_cents=115000,
                reconciled_by="cpa",
                data_dir=dd,
            )
            self.assertEqual(m2_fin["status"], "reconciled")

            # Month 3 with backdated Jan tampering in GL -> GL opening discontinuity blocked
            post_entry(
                paths.books_db,
                entry_date="2026-02-15",
                fund_code="MAIN",
                description="Backdated entry into reconciled Feb",
                lines=[
                    {"account_code": "1010", "debit": "10.00"},
                    {"account_code": "4010", "credit": "10.00"},
                ],
            )
            m3_tampered = compute_reconciliation(
                slug,
                chk["id"],
                period_start="2026-03-01",
                period_end="2026-03-31",
                opening_cents=115000,
                closing_cents=116000,
                data_dir=dd,
            )
            self.assertFalse(m3_tampered["can_reconcile"])
            self.assertEqual(m3_tampered["opening_variance_cents"], -1000)


class TestReclassAndReviewEventsHardening(unittest.TestCase):
    def test_reclass_blocks_reversal_entry_and_reconciled_bank_account_and_logs_reviewed_by(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "reclass-v051"
            create_workspace(slug, "Reclass v051 LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            set_workspace_policy(paths.books_db, require_two_step_signoff=True, actor="partner")

            chk = add_bank_account(
                slug, account_code="1010", kind="checking", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd
            )
            import_bank_csv(
                slug,
                chk["id"],
                b"Date,Description,Amount\n2026-01-10,STAPLES,-100.00\n2026-01-12,BEST BUY,-200.00\n",
                filename="jan.csv",
                opening_balance_cents=100000,
                closing_balance_cents=70000,
                data_dir=dd,
            )
            q = get_review_queue(slug, data_dir=dd)
            tids = sorted(t["bank_txn_id"] for g in q["groups"] for t in g["transactions"])
            approve_transactions(slug, tids, target_account_code="6180", actor="alice", data_dir=dd)
            signoff_review_transactions(slug, tids, reviewer="bob", data_dir=dd)
            posted = post_ready_transactions(slug, bank_txn_ids=tids, actor="bob", data_dir=dd)
            je_staples_id = posted["entries"][0]["entry_id"]

            # Finalize Jan bank reconciliation ($1,000 -> $700) under two-step signoff
            save_draft_reconciliation(
                slug,
                chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100000,
                closing_cents=70000,
                reconciled_by="alice",
                data_dir=dd,
            )
            signoff_reconciliation(
                slug,
                chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                reviewer="bob",
                data_dir=dd,
            )
            finalize_reconciliation(
                slug,
                chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100000,
                closing_cents=70000,
                reconciled_by="bob",
                data_dir=dd,
            )

            # 1. Reclassing the reconciled bank account (from_account_code='1010' or to_account_code='1010') MUST fail
            with self.assertRaisesRegex(ValueError, "reconciled through 2026-01-31"):
                reclass_posted_entry(
                    slug,
                    je_staples_id,
                    from_account_code="1010",
                    to_account_code="1020",
                    amount_cents=10000,
                    reclass_date="2026-02-05",
                    reason="Move cash",
                    actor="alice",
                    reviewed_by="bob",
                    data_dir=dd,
                )
            with self.assertRaisesRegex(ValueError, "reconciled through 2026-01-31"):
                reclass_posted_entry(
                    slug,
                    je_staples_id,
                    from_account_code="6180",
                    to_account_code="1010",
                    amount_cents=10000,
                    reclass_date="2026-02-05",
                    reason="Move into cash",
                    actor="alice",
                    reviewed_by="bob",
                    data_dir=dd,
                )

            # 2. Expense-to-expense reclass on the same reconciled-period entry MUST succeed and log reviewed_by
            rc = reclass_posted_entry(
                slug,
                je_staples_id,
                from_account_code="6180",
                to_account_code="6220",
                amount_cents=10000,
                reclass_date="2026-02-05",
                reason="Reclass to supplies",
                actor="alice",
                reviewed_by="bob",
                data_dir=dd,
            )
            self.assertGreater(rc["reclass_entry_id"], 0)

            # 3. Reverse-and-reopen logs reviewed_by AND attempting to reclass the reversal entry itself MUST fail
            rev_res = reverse_and_reopen_txn(
                slug,
                tids[1],
                reversal_date="2026-02-06",
                reason="Recode Best Buy",
                actor="alice",
                reviewed_by="bob",
                data_dir=dd,
            )
            rev_entry_id = rev_res["reversal_entry_id"]

            with self.assertRaisesRegex(ValueError, "itself a reversal"):
                reclass_posted_entry(
                    slug,
                    rev_entry_id,
                    from_account_code="6180",
                    to_account_code="6220",
                    amount_cents=20000,
                    reclass_date="2026-02-07",
                    reason="Should reject reversal entry",
                    actor="alice",
                    reviewed_by="bob",
                    data_dir=dd,
                )

            # Check review_events persisted reviewed_by for both reclass and reverse_and_reopen
            con = open_workspace_ledger(slug, data_dir=dd)
            try:
                rc_ev = con.execute(
                    "SELECT after_json FROM review_events WHERE action = 'reclass' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertIsNotNone(rc_ev)
                self.assertEqual(json.loads(rc_ev["after_json"])["reviewed_by"], "bob")

                rv_ev = con.execute(
                    "SELECT after_json FROM review_events WHERE action = 'reverse_and_reopen' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertIsNotNone(rv_ev)
                self.assertEqual(json.loads(rv_ev["after_json"])["reviewed_by"], "bob")
            finally:
                con.close()


class Test1099ClassificationAndRentTracking(unittest.TestCase):
    def test_corporate_law_firm_is_1099_nec_legal_not_medical_box_6(self) -> None:
        acct_meta = {
            "6170": {"name": "Legal & Professional Services"},
            "6180": {"name": "Office Expenses"},
        }
        # Corporate law firm WITHOUT "Law" keyword in name must NEVER be mislabeled as Medical Box 6
        form, box = _classify_1099_form_and_box(
            {"6170"},
            acct_meta,
            is_legal_or_medical=True,
            tax_classification="c_corp",
            vendor_name="Smith & Jones PC",
            vendor_notes="Corporate outside counsel",
        )
        self.assertEqual(form, "1099-NEC")
        self.assertEqual(box, "Box 1 (Nonemployee Compensation — Legal Services)")

        # Corporate law firm with completely generic name & notes still defaults to Legal Services, not Medical
        form2, box2 = _classify_1099_form_and_box(
            {"6180"},
            acct_meta,
            is_legal_or_medical=True,
            tax_classification="c_corp",
            vendor_name="Vanguard Partners PC",
            vendor_notes="",
        )
        self.assertEqual(form2, "1099-NEC")
        self.assertEqual(box2, "Box 1 (Nonemployee Compensation — Legal Services)")

        # Medical keywords in vendor name, notes, or account name -> 1099-MISC Box 6
        for vname, vnotes, ameta in [
            ("Bayview Medical Clinic Inc", "", acct_meta),
            ("Quest Diagnostics Corp", "Reference lab services", acct_meta),
            ("CVS Corp", "pharmacy supplies", acct_meta),
            ("Acme Corp", "", {"6190": {"name": "Employee Health & Dental"}}),
        ]:
            f_med, b_med = _classify_1099_form_and_box(
                set(ameta.keys()),
                ameta,
                is_legal_or_medical=True,
                tax_classification="c_corp",
                vendor_name=vname,
                vendor_notes=vnotes,
            )
            self.assertEqual(f_med, "1099-MISC")
            self.assertEqual(b_med, "Box 6 (Medical & Health Care)")

    def test_scorp_and_partnership_rent_accounts_have_track_1099_enabled(self) -> None:
        self.assertEqual(DEFAULT_1120S_TAX_MAP["6110"]["track_1099"], 1)
        self.assertEqual(DEFAULT_1065_TAX_MAP["6130"]["track_1099"], 1)

        # End-to-end check on S-Corp workspace: rent payment on 6110 appears on 1099 worksheet as 1099-MISC Box 1
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "scorp-rent-1099"
            create_workspace(slug, "S-Corp Rent Inc", template="s-corp-1120s", tax_year=2025, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            e = post_entry(
                paths.books_db,
                entry_date="2025-03-01",
                fund_code="MAIN",
                description="Office rent",
                lines=[
                    {"account_code": "6110", "debit": "2500.00"},
                    {"account_code": "1010", "credit": "2500.00"},
                ],
            )
            con = open_workspace_ledger(slug, data_dir=dd)
            try:
                cur = con.execute(
                    """
                    INSERT INTO vendors(
                        name, tax_classification, w9_status, tin_last4, is_legal_or_medical, created_at
                    ) VALUES ('Oakwood Properties LLC', 'single_member_llc', 'received', '9988', 0, '2025-03-01T00:00:00Z')
                    """
                )
                landlord_id = int(cur.lastrowid)
                con.execute(
                    "INSERT INTO entry_links(entry_id, vendor_id, link_type, created_at) VALUES (?, ?, 'manual', '2025-03-01T00:00:00Z')",
                    (e["entry_id"], landlord_id),
                )
                con.commit()
            finally:
                con.close()

            ws = compute_1099_nec_worksheet(slug, tax_year=2025, data_dir=dd)
            self.assertEqual(len(ws["reportable_vendors"]), 1)
            row = ws["reportable_vendors"][0]
            self.assertEqual(row["vendor_name"], "Oakwood Properties LLC")
            self.assertEqual(row["form_type"], "1099-MISC")
            self.assertEqual(row["form_box"], "Box 1 (Rents)")


if __name__ == "__main__":
    unittest.main()
