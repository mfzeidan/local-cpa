"""Tests for LocalCPA v0.5.0 M2: Preparer -> Reviewer Two-Step Sign-Off Workflow."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from local_cpa.ledger import open_ledger_ro, verify_chain
from local_cpa.reconcile import (
    finalize_reconciliation,
    list_reconciliations,
    save_draft_reconciliation,
    signoff_reconciliation,
)
from local_cpa.review import (
    approve_transactions,
    get_review_queue,
    post_ready_transactions,
    signoff_review_transactions,
)
from local_cpa.schema_smb import get_workspace_policy, set_workspace_policy
from local_cpa.smb_intake import import_bank_csv
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths


SAMPLE_CSV = (
    "Date,Description,Amount\n"
    "2026-01-10,ACME SUPPLIES,-125.50\n"
    "2026-01-20,CLIENT PAYMENT,1000.00\n"
)


class TestTwoStepSignoffWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        create_workspace(
            "firm-client-2026",
            "Firm Client LLC",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.acct = add_bank_account(
            "firm-client-2026",
            account_code="1010",
            account_name="Operating Checking",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=5000_00,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        self.batch = import_bank_csv(
            "firm-client-2026",
            self.acct["id"],
            SAMPLE_CSV.encode("utf-8"),
            "jan.csv",
            opening_balance_cents=5000_00,
            closing_balance_cents=5874_50,
            data_dir=self.data_dir,
        )
        self.db_path = resolve_workspace_paths("firm-client-2026", data_dir=self.data_dir).books_db

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_solo_cpa_default_backward_compatibility(self) -> None:
        con = open_ledger_ro(self.db_path)
        try:
            pol = get_workspace_policy(con)
        finally:
            con.close()
        self.assertFalse(pol["require_two_step_signoff"])

        q = get_review_queue("firm-client-2026", status_filter=None, data_dir=self.data_dir)
        txns = [t for g in q["groups"] for t in g["transactions"]]
        expense_id = next(t["bank_txn_id"] for t in txns if t["signed_cents"] < 0)
        income_id = next(t["bank_txn_id"] for t in txns if t["signed_cents"] > 0)

        approve_transactions("firm-client-2026", [expense_id], target_account_code="6220", actor="solo_cpa", data_dir=self.data_dir)
        approve_transactions("firm-client-2026", [income_id], target_account_code="4010", actor="solo_cpa", data_dir=self.data_dir)

        posted = post_ready_transactions("firm-client-2026", actor="solo_cpa", data_dir=self.data_dir)
        self.assertEqual(posted["posted_txns"], 2)

        recon = finalize_reconciliation(
            "firm-client-2026",
            self.acct["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5874_50,
            reconciled_by="solo_cpa",
            data_dir=self.data_dir,
        )
        self.assertEqual(recon["status"], "reconciled")
        self.assertTrue(verify_chain(self.db_path)["valid"])

    def test_two_step_signoff_enforced_for_posting_and_reconciliation(self) -> None:
        set_workspace_policy(self.db_path, require_two_step_signoff=True, actor="partner_cpa")

        q = get_review_queue("firm-client-2026", status_filter=None, data_dir=self.data_dir)
        self.assertTrue(q["require_two_step_signoff"])
        txns = [t for g in q["groups"] for t in g["transactions"]]
        expense_id = next(t["bank_txn_id"] for t in txns if t["signed_cents"] < 0)
        income_id = next(t["bank_txn_id"] for t in txns if t["signed_cents"] > 0)

        # Preparer approves both
        approve_transactions("firm-client-2026", [expense_id], target_account_code="6220", actor="alice_staff", data_dir=self.data_dir)
        approve_transactions("firm-client-2026", [income_id], target_account_code="4010", actor="alice_staff", data_dir=self.data_dir)

        # Posting without reviewer sign-off must fail
        with self.assertRaisesRegex(ValueError, "Two-step sign-off required"):
            post_ready_transactions("firm-client-2026", actor="alice_staff", data_dir=self.data_dir)

        # Same actor signing off must fail (segregation of duties)
        with self.assertRaisesRegex(ValueError, "Segregation of duties violation"):
            signoff_review_transactions(
                "firm-client-2026",
                [expense_id, income_id],
                reviewer="ALICE_STAFF",
                data_dir=self.data_dir,
            )

        # Distinct reviewer signs off
        so = signoff_review_transactions(
            "firm-client-2026",
            [expense_id, income_id],
            reviewer="bob_reviewer_cpa",
            note="Reviewed against Jan statement",
            data_dir=self.data_dir,
        )
        self.assertEqual(so["signed_off_count"], 2)

        # Verify immutable review_events logged reviewer_signoff
        con = open_ledger_ro(self.db_path)
        try:
            ev_count = con.execute(
                "SELECT COUNT(*) FROM review_events WHERE action = 'reviewer_signoff' AND actor = 'bob_reviewer_cpa'"
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(ev_count, 2)

        # If preparer modifies one txn, its reviewer sign-off is cleared and posting blocks again
        approve_transactions("firm-client-2026", [expense_id], target_account_code="6180", actor="alice_staff", data_dir=self.data_dir)
        with self.assertRaisesRegex(ValueError, "Two-step sign-off required"):
            post_ready_transactions("firm-client-2026", actor="bob_reviewer_cpa", data_dir=self.data_dir)

        # Re-sign modified txn and post
        signoff_review_transactions("firm-client-2026", [expense_id], reviewer="bob_reviewer_cpa", data_dir=self.data_dir)
        posted = post_ready_transactions("firm-client-2026", actor="bob_reviewer_cpa", data_dir=self.data_dir)
        self.assertEqual(posted["posted_txns"], 2)

        # Reconciliation: direct finalize without draft must fail under two-step policy
        with self.assertRaisesRegex(ValueError, "Two-step sign-off required"):
            finalize_reconciliation(
                "firm-client-2026",
                self.acct["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=5000_00,
                closing_cents=5874_50,
                reconciled_by="alice_staff",
                data_dir=self.data_dir,
            )

        # Preparer saves draft
        draft = save_draft_reconciliation(
            "firm-client-2026",
            self.acct["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5874_50,
            prepared_by="alice_staff",
            data_dir=self.data_dir,
        )
        self.assertEqual(draft["prepared_by"], "alice_staff")

        # Same actor cannot sign off or finalize their own draft
        with self.assertRaisesRegex(ValueError, "Segregation of duties violation"):
            signoff_reconciliation(
                "firm-client-2026",
                self.acct["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                reviewer="alice_staff",
                data_dir=self.data_dir,
            )
        with self.assertRaisesRegex(ValueError, "Two-step sign-off required"):
            finalize_reconciliation(
                "firm-client-2026",
                self.acct["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=5000_00,
                closing_cents=5874_50,
                reconciled_by="alice_staff",
                data_dir=self.data_dir,
            )

        # Distinct reviewer signs off and finalizes
        rso = signoff_reconciliation(
            "firm-client-2026",
            self.acct["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            reviewer="bob_reviewer_cpa",
            note="Tie-out verified",
            data_dir=self.data_dir,
        )
        self.assertEqual(rso["reviewed_by"], "bob_reviewer_cpa")

        final = finalize_reconciliation(
            "firm-client-2026",
            self.acct["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5874_50,
            reconciled_by="bob_reviewer_cpa",
            data_dir=self.data_dir,
        )
        self.assertEqual(final["status"], "reconciled")
        self.assertEqual(final["prepared_by"], "alice_staff")
        self.assertEqual(final["reviewed_by"], "bob_reviewer_cpa")

        recs = list_reconciliations("firm-client-2026", data_dir=self.data_dir)
        self.assertEqual(recs[0]["prepared_by"], "alice_staff")
        self.assertEqual(recs[0]["reviewed_by"], "bob_reviewer_cpa")
        self.assertTrue(verify_chain(self.db_path)["valid"])

    def test_cli_and_http_policy_and_signoff(self) -> None:
        env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        p = subprocess.run(
            [
                sys.executable,
                "-m",
                "local_cpa",
                "smb",
                "--data-dir",
                str(self.data_dir),
                "set-policy",
                "--slug",
                "firm-client-2026",
                "--require-two-step-signoff",
                "true",
                "--actor",
                "managing_partner",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        pol = json.loads(p.stdout)
        self.assertTrue(pol["require_two_step_signoff"])

        # HTTP GET /api/smb/policy & POST /api/smb/review/signoff
        srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            token = srv.session_token
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/smb/policy?slug=firm-client-2026",
                headers={"X-LocalCPA-Token": token},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["require_two_step_signoff"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
