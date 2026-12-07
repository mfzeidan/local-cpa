"""Regression tests for Fix Wave C: Accounting Controls, Period Locks, Roll-Forward & Intake."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from local_cpa.intake import audit_bank_csv
from local_cpa.ledger import init_ledger, open_ledger, post_entry, reverse_entry, to_cents, trial_balance, verify_chain
from local_cpa.reconcile import compute_reconciliation, finalize_reconciliation
from local_cpa.reports import balance_sheet, cash_flow_direct
from local_cpa.review import (
    approve_transactions,
    flag_ask_client,
    get_review_queue,
    mark_transfer,
    post_ready_transactions,
    reclass_posted_entry,
    resolve_client_answer,
    reverse_and_reopen_txn,
    signoff_review_transactions,
)
from local_cpa.roll_forward import roll_forward_workspace, verify_prior_year_k1_tieout
from local_cpa.schema_smb import (
    ensure_smb_schema,
    get_active_period_lock,
    set_period_lock,
    set_workspace_policy,
)
from local_cpa.smb_intake import import_bank_csv
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    resolve_workspace_paths,
)


class TestPeriodLockIntegrity(unittest.TestCase):
    def test_reopen_later_period_preserves_earlier_hard_lock_and_soft_lock_does_not_hide_hard_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "books.sqlite"
            init_ledger(db, template="schedule-c-cash")

            def _post(dt: str, amt: str) -> None:
                post_entry(
                    db,
                    entry_date=dt,
                    fund_code="MAIN",
                    description=f"Test {dt}",
                    lines=[
                        {"account_code": "1010", "debit": amt},
                        {"account_code": "4010", "credit": amt},
                    ],
                )

            _post("2025-11-15", "1000.00")

            # Hard lock 2025, then soft lock Feb 2026: get_active_period_lock must still surface 2025 hard_lock
            set_period_lock(db, "hard_lock", "2025-12-31", "2025 closed", actor="partner")
            set_period_lock(db, "soft_lock", "2026-02-28", "Feb soft review", actor="staff")

            con = open_ledger(db)
            try:
                active = get_active_period_lock(con)
                self.assertIsNotNone(active)
                assert active is not None
                self.assertEqual(active["event_type"], "soft_lock")
                self.assertEqual(active["lock_through_date"], "2026-02-28")
                self.assertEqual(active["active_hard_lock_through_date"], "2025-12-31")
            finally:
                con.close()

            with self.assertRaises(sqlite3.IntegrityError):
                _post("2025-12-15", "50.00")

            # Hard lock Q2 2026, then reopen Q2 2026: 2026-03-15 is unlocked, but 2025-12-15 MUST remain locked!
            set_period_lock(db, "hard_lock", "2026-06-30", "H1 2026 closed", actor="partner")
            set_period_lock(db, "reopen", "2026-06-30", "Reopen H1 2026 only", actor="partner")

            con = open_ledger(db)
            try:
                active = get_active_period_lock(con)
                self.assertIsNotNone(active)
                assert active is not None
                self.assertEqual(active["event_type"], "soft_lock")
                self.assertEqual(active["lock_through_date"], "2026-02-28")
                self.assertEqual(active["active_hard_lock_through_date"], "2025-12-31")
            finally:
                con.close()

            # 2026-03-15 succeeds
            _post("2026-03-15", "200.00")
            # 2025-12-15 still blocked by trigger
            with self.assertRaises(sqlite3.IntegrityError):
                _post("2025-12-15", "50.00")

            # Explicitly reopening 2025-12-31 unlocks 2025
            set_period_lock(db, "reopen", "2025-12-31", "Reopen 2025 for amended return", actor="partner")
            _post("2025-12-15", "50.00")
            self.assertTrue(verify_chain(db)["valid"])

    def test_ensure_smb_schema_upgrades_legacy_period_lock_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "books.sqlite"
            init_ledger(db, template="schedule-c-cash")
            con = open_ledger(db)
            try:
                ensure_smb_schema(con)
                # Simulate legacy trigger definition
                con.execute("DROP TRIGGER IF EXISTS enforce_hard_period_lock")
                con.execute(
                    """
                    CREATE TRIGGER enforce_hard_period_lock
                    BEFORE INSERT ON journal_entries
                    WHEN (
                        SELECT event_type FROM period_locks
                        WHERE event_type IN ('hard_lock', 'reopen')
                        ORDER BY id DESC LIMIT 1
                    ) = 'hard_lock'
                      AND NEW.entry_date <= (
                        SELECT lock_through_date FROM period_locks
                        WHERE event_type IN ('hard_lock', 'reopen')
                        ORDER BY id DESC LIMIT 1
                      )
                    BEGIN
                        SELECT RAISE(ABORT, 'Legacy lock');
                    END
                    """
                )
                con.commit()
                ensure_smb_schema(con)
                trig_sql = con.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='enforce_hard_period_lock'"
                ).fetchone()[0]
                self.assertIn("r.lock_through_date <= h.lock_through_date", trig_sql)
            finally:
                con.close()


class TestReviewAndPostingGuards(unittest.TestCase):
    def test_reverse_and_reopen_requires_distinct_reviewer_under_two_step_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "two-step-rev"
            create_workspace(slug, "Two Step Rev LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            set_workspace_policy(paths.books_db, require_two_step_signoff=True, actor="partner")

            chk = add_bank_account(
                slug, account_code="1010", kind="checking", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd
            )
            import_bank_csv(
                slug,
                chk["id"],
                b"Date,Description,Amount\n2026-01-10,OFFICE DEPOT,-100.00\n",
                filename="jan.csv",
                opening_balance_cents=100000,
                closing_balance_cents=90000,
                data_dir=dd,
            )
            q = get_review_queue(slug, data_dir=dd)
            tid = q["groups"][0]["bank_txn_ids"][0]
            approve_transactions(slug, [tid], target_account_code="6180", actor="alice", data_dir=dd)
            signoff_review_transactions(slug, [tid], reviewer="bob", data_dir=dd)
            post_ready_transactions(slug, bank_txn_ids=[tid], actor="bob", data_dir=dd)

            # Missing reviewed_by -> rejected
            with self.assertRaises(ValueError):
                reverse_and_reopen_txn(slug, tid, reversal_date="2026-01-31", reason="Fix", actor="alice", data_dir=dd)
            # Blank reviewed_by -> rejected
            with self.assertRaises(ValueError):
                reverse_and_reopen_txn(
                    slug, tid, reversal_date="2026-01-31", reason="Fix", actor="alice", reviewed_by="   ", data_dir=dd
                )
            # Same actor and reviewer -> rejected
            with self.assertRaises(ValueError):
                reverse_and_reopen_txn(
                    slug, tid, reversal_date="2026-01-31", reason="Fix", actor="alice", reviewed_by="ALICE", data_dir=dd
                )
            # Distinct reviewer -> succeeds
            res = reverse_and_reopen_txn(
                slug, tid, reversal_date="2026-01-31", reason="Fix", actor="alice", reviewed_by="bob", data_dir=dd
            )
            self.assertEqual(res["reopened_bank_txn_ids"], [tid])

    def test_cross_date_paired_transfer_posts_two_jes_via_1099_and_same_date_posts_one_je(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "xfer-dates"
            create_workspace(slug, "Xfer Dates LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            chk = add_bank_account(
                slug, account_code="1010", kind="checking", opening_balance_cents=500000, opening_date="2025-12-30", data_dir=dd
            )
            sav = add_bank_account(
                slug, account_code="1020", kind="savings", opening_balance_cents=100000, opening_date="2025-12-30", data_dir=dd
            )

            import_bank_csv(
                slug,
                chk["id"],
                (
                    b"Date,Description,Amount\n"
                    b"2025-12-31,XFER TO SAVINGS,-500.00\n"
                    b"2026-01-15,SAME DAY XFER,-200.00\n"
                ),
                filename="chk.csv",
                opening_balance_cents=500000,
                closing_balance_cents=430000,
                data_dir=dd,
            )
            import_bank_csv(
                slug,
                sav["id"],
                (
                    b"Date,Description,Amount\n"
                    b"2026-01-02,XFER FROM CHECKING,500.00\n"
                    b"2026-01-15,SAME DAY XFER,200.00\n"
                ),
                filename="sav.csv",
                opening_balance_cents=100000,
                closing_balance_cents=170000,
                data_dir=dd,
            )

            q = get_review_queue(slug, data_dir=dd)
            all_txns = [t for g in q["groups"] for t in g["transactions"]]
            t_out_cross = next(t for t in all_txns if t["txn_date"] == "2025-12-31")
            t_in_cross = next(t for t in all_txns if t["txn_date"] == "2026-01-02")
            t_out_same = next(t for t in all_txns if t["txn_date"] == "2026-01-15" and t["signed_cents"] < 0)
            t_in_same = next(t for t in all_txns if t["txn_date"] == "2026-01-15" and t["signed_cents"] > 0)

            mark_transfer(slug, t_out_cross["bank_txn_id"], paired_bank_txn_id=t_in_cross["bank_txn_id"], data_dir=dd)
            mark_transfer(slug, t_out_same["bank_txn_id"], paired_bank_txn_id=t_in_same["bank_txn_id"], data_dir=dd)

            posted = post_ready_transactions(slug, data_dir=dd)
            self.assertEqual(posted["paired_transfers_posted"], 2)
            # 2 JEs for cross-date transfer + 1 JE for same-date transfer = 3 JEs
            self.assertEqual(len(posted["entries"]), 3)

            paths = resolve_workspace_paths(slug, data_dir=dd)

            # Verify Dec 31, 2025 trial balance: 1010 reduced by $500, 1020 unchanged, 1099 has $500 DR in transit
            tb_dec31 = trial_balance(paths.books_db, as_of="2025-12-31")
            bal_dec31 = {
                a["account_code"]: to_cents(a["debit_balance"]) - to_cents(a["credit_balance"])
                for a in tb_dec31["accounts"]
            }
            self.assertEqual(bal_dec31["1010"], 450000)
            self.assertEqual(bal_dec31["1020"], 100000)
            self.assertEqual(bal_dec31["1099"], 50000)

            # Verify Jan 2, 2026 trial balance: 1099 clears to $0, 1020 increased by $500
            tb_jan02 = trial_balance(paths.books_db, as_of="2026-01-02")
            bal_jan02 = {
                a["account_code"]: to_cents(a["debit_balance"]) - to_cents(a["credit_balance"])
                for a in tb_jan02["accounts"]
            }
            self.assertEqual(bal_jan02["1010"], 450000)
            self.assertEqual(bal_jan02["1020"], 150000)
            self.assertEqual(bal_jan02.get("1099", 0), 0)

            # Verify Jan 15, 2026: same-date transfer posted directly (1099 still $0)
            tb_jan15 = trial_balance(paths.books_db, as_of="2026-01-15")
            bal_jan15 = {
                a["account_code"]: to_cents(a["debit_balance"]) - to_cents(a["credit_balance"])
                for a in tb_jan15["accounts"]
            }
            self.assertEqual(bal_jan15["1010"], 430000)
            self.assertEqual(bal_jan15["1020"], 170000)
            self.assertEqual(bal_jan15.get("1099", 0), 0)

    def test_self_referencing_bank_coding_rejected_in_resolve_and_post(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "self-ref"
            create_workspace(slug, "Self Ref LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            chk = add_bank_account(
                slug, account_code="1010", kind="checking", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd
            )
            import_bank_csv(
                slug,
                chk["id"],
                b"Date,Description,Amount\n2026-01-10,MYSTERY CHARGE,-100.00\n",
                filename="jan.csv",
                opening_balance_cents=100000,
                closing_balance_cents=90000,
                data_dir=dd,
            )
            q = get_review_queue(slug, data_dir=dd)
            tid = q["groups"][0]["bank_txn_ids"][0]
            flag_ask_client(slug, [tid], "What is this?", data_dir=dd)

            # resolve_client_answer must reject self-referencing bank account
            with self.assertRaises(ValueError):
                resolve_client_answer(slug, tid, "Checking", target_account_code="1010", data_dir=dd)

            # Defense-in-depth: even if txn_review was directly tampered to ready + target=1010, post rejects it
            con = open_workspace_ledger(slug, data_dir=dd)
            try:
                con.execute(
                    "UPDATE txn_review SET status = 'ready', target_account_code = '1010' WHERE bank_txn_id = ?",
                    (tid,),
                )
                con.commit()
            finally:
                con.close()

            with self.assertRaises(ValueError):
                post_ready_transactions(slug, bank_txn_ids=[tid], data_dir=dd)

    def test_reclass_rejects_reversed_entry_and_cumulative_over_reclass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "reclass-guard"
            create_workspace(slug, "Reclass Guard LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)

            e1 = post_entry(
                paths.books_db,
                entry_date="2026-01-10",
                fund_code="MAIN",
                description="Office expense",
                lines=[
                    {"account_code": "6180", "debit": "100.00"},
                    {"account_code": "1010", "credit": "100.00"},
                ],
            )
            e2 = post_entry(
                paths.books_db,
                entry_date="2026-01-12",
                fund_code="MAIN",
                description="Will be reversed",
                lines=[
                    {"account_code": "6180", "debit": "50.00"},
                    {"account_code": "1010", "credit": "50.00"},
                ],
            )
            reverse_entry(paths.books_db, e2["entry_id"], "2026-01-13", "Duplicate")

            # Reclassing an already-reversed entry must raise ValueError
            with self.assertRaises(ValueError):
                reclass_posted_entry(
                    slug,
                    e2["entry_id"],
                    from_account_code="6180",
                    to_account_code="6220",
                    amount_cents=5000,
                    reclass_date="2026-01-15",
                    reason="Should fail",
                    data_dir=dd,
                )

            # Cumulative reclass: 60% + 40% succeeds, additional 1 cent fails
            reclass_posted_entry(
                slug,
                e1["entry_id"],
                from_account_code="6180",
                to_account_code="6220",
                amount_cents=6000,
                reclass_date="2026-01-15",
                reason="Part 1",
                data_dir=dd,
            )
            reclass_posted_entry(
                slug,
                e1["entry_id"],
                from_account_code="6180",
                to_account_code="6271",
                amount_cents=4000,
                reclass_date="2026-01-16",
                reason="Part 2",
                data_dir=dd,
            )
            with self.assertRaises(ValueError):
                reclass_posted_entry(
                    slug,
                    e1["entry_id"],
                    from_account_code="6180",
                    to_account_code="6080",
                    amount_cents=1,
                    reclass_date="2026-01-17",
                    reason="Exceeds 100%",
                    data_dir=dd,
                )


class TestRollForwardCashFlowAndK1(unittest.TestCase):
    def test_roll_forward_closes_temp_equity_clean_cash_flow_and_k1_jan1_contribution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "scorp-rf-2025"
            create_workspace(slug, "S-Corp RF Inc", template="s-corp-1120s", tax_year=2025, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)

            # Common stock $10,000, Equipment $5,000, Loan $3,000, Revenue $20,000,
            # Distributions (3200) $4,000, Capital Contributions (3300) $1,000
            post_entry(
                paths.books_db,
                entry_date="2025-01-01",
                fund_code="MAIN",
                description="Initial capitalization",
                lines=[
                    {"account_code": "1010", "debit": "10000.00"},
                    {"account_code": "3000", "credit": "10000.00"},
                ],
                reference="OPENING:1010",
            )
            post_entry(
                paths.books_db,
                entry_date="2025-02-01",
                fund_code="MAIN",
                description="Equipment purchase",
                lines=[
                    {"account_code": "1500", "debit": "5000.00"},
                    {"account_code": "1010", "credit": "5000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-03-01",
                fund_code="MAIN",
                description="Loan proceeds",
                lines=[
                    {"account_code": "1010", "debit": "3000.00"},
                    {"account_code": "2500", "credit": "3000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-06-01",
                fund_code="MAIN",
                description="Gross receipts",
                lines=[
                    {"account_code": "1010", "debit": "20000.00"},
                    {"account_code": "4010", "credit": "20000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-09-01",
                fund_code="MAIN",
                description="Shareholder distribution",
                lines=[
                    {"account_code": "3200", "debit": "4000.00"},
                    {"account_code": "1010", "credit": "4000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2025-10-01",
                fund_code="MAIN",
                description="Shareholder capital contribution",
                lines=[
                    {"account_code": "1010", "debit": "1000.00"},
                    {"account_code": "3300", "credit": "1000.00"},
                ],
            )

            rf = roll_forward_workspace(slug, target_slug="scorp-rf-2026", target_tax_year=2026, data_dir=dd)
            self.assertTrue(rf["balance_sheet_balanced"])
            self.assertEqual(rf["closing_equity_account"], "3100")
            self.assertEqual(rf["net_income_closed_cents"], 2000000)
            self.assertEqual(rf["temporary_equity_closed_cents"], -300000)  # +1000 - 4000

            # 3200 and 3300 must be $0.00 in TY2026; 3000 Common Stock stays $10,000; 3100 RE/AAA = $17,000
            tgt_paths = resolve_workspace_paths("scorp-rf-2026", data_dir=dd)
            tb26 = trial_balance(tgt_paths.books_db, as_of="2026-01-01")
            bal26 = {
                a["account_code"]: to_cents(a["credit_balance"]) - to_cents(a["debit_balance"])
                for a in tb26["accounts"]
            }
            self.assertEqual(bal26.get("3200", 0), 0)
            self.assertEqual(bal26.get("3300", 0), 0)
            self.assertEqual(bal26["3000"], 1100000)
            self.assertEqual(bal26["3100"], 1600000)

            # Post a genuine Jan 1, 2026 shareholder contribution ($2,500) + Jan 15 revenue ($1,000)
            post_entry(
                tgt_paths.books_db,
                entry_date="2026-01-01",
                fund_code="MAIN",
                description="Jan 1 shareholder contribution",
                lines=[
                    {"account_code": "1010", "debit": "2500.00"},
                    {"account_code": "3300", "credit": "2500.00"},
                ],
                reference="TXN:jan1-contrib",
            )
            post_entry(
                tgt_paths.books_db,
                entry_date="2026-01-15",
                fund_code="MAIN",
                description="Jan revenue",
                lines=[
                    {"account_code": "1010", "debit": "1000.00"},
                    {"account_code": "4010", "credit": "1000.00"},
                ],
            )

            # K-1 tie-out must remain TIED_OUT despite genuine Jan 1 contribution
            k1 = verify_prior_year_k1_tieout("scorp-rf-2026", data_dir=dd)
            self.assertEqual(k1["status"], "TIED_OUT")
            self.assertEqual(k1["variance_cents"], 0)
            self.assertEqual(k1["opening_ledger_equity_cents"], 2700000)

            # ASC 230 Cash Flow: opening cash = $25,000 (from ROLLFWD:), Investing = $0 (no fake Equipment flow!),
            # Operating = +$1,000, Financing = +$2,500 (Jan 1 contribution), Ending = $28,500, reconciles = True
            cf = cash_flow_direct("scorp-rf-2026", start_date="2026-01-01", end_date="2026-12-31", data_dir=dd)
            self.assertTrue(cf["reconciles"])
            self.assertEqual(cf["variance_cents"], 0)
            self.assertEqual(cf["opening_cash_cents"], 2500000)
            self.assertEqual(cf["net_cash_investing_cents"], 0)
            self.assertEqual(cf["net_cash_operating_cents"], 100000)
            self.assertEqual(cf["net_cash_financing_cents"], 250000)
            self.assertEqual(cf["ending_cash_cents"], 2850000)

            bs26 = balance_sheet("scorp-rf-2026", as_of="2026-12-31", data_dir=dd)
            self.assertTrue(bs26["balanced"])


class TestReconcileOpeningVarianceAndCreditCardIntake(unittest.TestCase):
    def test_reconcile_blocks_opening_variance_after_prior_finalized_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "recon-open-var"
            create_workspace(slug, "Recon Open Var LLC", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            chk = add_bank_account(
                slug, account_code="1010", kind="checking", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd
            )
            # Finalize Jan reconciliation ($1,000 -> $1,000)
            finalize_reconciliation(
                slug,
                chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100000,
                closing_cents=100000,
                reconciled_by="cpa",
                data_dir=dd,
            )

            # Feb reconciliation with wrong opening balance ($900 instead of $1,000) even if closing matches GL ($1,000)
            metrics = compute_reconciliation(
                slug,
                chk["id"],
                period_start="2026-02-01",
                period_end="2026-02-28",
                opening_cents=90000,
                closing_cents=100000,
                data_dir=dd,
            )
            self.assertEqual(metrics["opening_variance_cents"], -10000)
            self.assertFalse(metrics["can_reconcile"])
            self.assertTrue(any("Opening balance variance" in r for r in metrics["blocking_reasons"]))

            with self.assertRaises(ValueError):
                finalize_reconciliation(
                    slug,
                    chk["id"],
                    period_start="2026-02-01",
                    period_end="2026-02-28",
                    opening_cents=90000,
                    closing_cents=100000,
                    reconciled_by="cpa",
                    data_dir=dd,
                )

    def test_audit_bank_csv_credit_card_mode(self) -> None:
        # Credit card statement: opening liability $1,000.00, charge -$250.00 (increases liability),
        # payment +$400.00 (decreases liability) -> net_change = +$150.00 -> closing = 1000 - 150 = $850.00
        cc_csv = (
            "Date,Description,Amount\n"
            "2026-01-10,AWS CLOUD,-250.00\n"
            "2026-01-20,AUTOPAY PAYMENT,400.00\n"
        )
        res_cc = audit_bank_csv(
            cc_csv,
            opening_balance="1000.00",
            closing_balance="850.00",
            kind="credit_card",
        )
        self.assertEqual(res_cc["kind"], "credit_card")
        self.assertTrue(res_cc["tie_out"]["reconciled"])
        self.assertEqual(res_cc["tie_out"]["computed_closing_balance"], 850.0)
        self.assertTrue(res_cc["ready_for_draft_posting"])

        # Same CSV in default checking mode: opening 1000 + 150 = 1150
        res_chk = audit_bank_csv(
            cc_csv,
            opening_balance="1000.00",
            closing_balance="1150.00",
        )
        self.assertEqual(res_chk["kind"], "checking")
        self.assertTrue(res_chk["tie_out"]["reconciled"])
        self.assertEqual(res_chk["tie_out"]["computed_closing_balance"], 1150.0)


if __name__ == "__main__":
    unittest.main()
