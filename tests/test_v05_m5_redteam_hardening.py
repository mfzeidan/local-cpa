"""Regression tests for v0.5.0 red-team & blind-agent hardening fixes."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from local_cpa.cli import main as cli_main
from local_cpa.ledger import init_ledger, post_entry
from local_cpa.pdf_intake import _extract_balances, _normalize_signed_cents, _parse_pdf_money
from local_cpa.receipt_ocr import _call_ollama_vision, _normalize_base_url
from local_cpa.reconcile import finalize_reconciliation, save_draft_reconciliation, signoff_reconciliation
from local_cpa.reports import cash_flow_direct, entity_lead_sheet
from local_cpa.review import (
    approve_transactions,
    get_review_queue,
    mark_transfer,
    post_ready_transactions,
    reverse_and_reopen_txn,
    signoff_review_transactions,
)
from local_cpa.schema_smb import set_workspace_policy
from local_cpa.smb_intake import import_bank_csv
from local_cpa.tax_1099 import compute_1099_nec_worksheet
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths


def _run_cli_json(argv: list[str]) -> object:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli_main(argv)
    return json.loads(buf.getvalue())


class TestV05RedTeamHardening(unittest.TestCase):
    def test_1_app_js_no_undefined_apiGet_and_actor_plumbing(self) -> None:
        app_js = Path(__file__).resolve().parents[1] / "src" / "local_cpa" / "static" / "app.js"
        src = app_js.read_text(encoding="utf-8")
        self.assertNotIn("apiGet(", src)
        self.assertIn("loadReceiptsAndMatches()", src)
        self.assertIn("currentReviewActor()", src)
        self.assertIn("other_disallowed_formatted", src)
        proc = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_2_web_policy_string_false_sets_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            create_workspace("pol-test", "Policy Test LLC", data_dir=dd)
            srv = create_server(host="127.0.0.1", port=0, data_dir=dd)
            port = srv.server_address[1]
            token = srv.session_token
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                hdrs = {"X-LocalCPA-Token": token, "Origin": base, "Content-Type": "application/json"}
                req = urllib.request.Request(
                    f"{base}/api/smb/policy",
                    data=json.dumps({"slug": "pol-test", "require_two_step_signoff": "false", "actor": "cpa"}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(body["require_two_step_signoff"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

    def test_3_two_step_signoff_blocks_unsigned_paired_transfer_and_clears_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "xfer-signoff"
            create_workspace(slug, "Transfer Signoff LLC", data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            set_workspace_policy(paths.books_db, require_two_step_signoff=True, actor="partner")

            chk = add_bank_account(slug, account_code="1010", kind="checking", sign_convention="positive_inflow", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd)
            card = add_bank_account(slug, account_code="2110", kind="credit_card", sign_convention="positive_outflow", opening_balance_cents=0, opening_date="2025-12-31", data_dir=dd)

            imp1 = import_bank_csv(
                slug, chk["id"],
                b"Date,Description,Amount\n2026-01-10,OFFICE DEPOT,-50.00\n2026-01-20,AMEX AUTOPAY,-200.00\n",
                filename="chk.csv", opening_balance_cents=100000, closing_balance_cents=75000, data_dir=dd,
            )
            imp2 = import_bank_csv(
                slug, card["id"],
                b"Date,Description,Amount\n2026-01-12,COMCAST,200.00\n2026-01-21,AUTOPAY PAYMENT,-200.00\n",
                filename="card.csv", opening_balance_cents=0, closing_balance_cents=0, data_dir=dd,
            )
            # Find the paired transfer txns
            q = get_review_queue(slug, data_dir=dd)
            all_txns = [t for g in q["groups"] for t in g["transactions"]]
            t_chk_xfer = next(t for t in all_txns if "AMEX" in t["raw_description"])
            t_card_xfer = next(t for t in all_txns if "AUTOPAY PAYMENT" in t["raw_description"])
            t_office = next(t for t in all_txns if "OFFICE DEPOT" in t["raw_description"])

            mark_transfer(slug, t_chk_xfer["bank_txn_id"], paired_bank_txn_id=t_card_xfer["bank_txn_id"], actor="alice", data_dir=dd)
            # Reviewer signs off ONLY checking leg, leaving card leg unsigned
            signoff_review_transactions(slug, [t_chk_xfer["bank_txn_id"]], reviewer="bob", data_dir=dd)
            with self.assertRaises(ValueError):
                post_ready_transactions(slug, batch_id=imp1["batch_id"], actor="bob", data_dir=dd)

            # Reopen must clear stale reviewed_by
            approve_transactions(slug, [t_office["bank_txn_id"]], target_account_code="6180", actor="alice", data_dir=dd)
            signoff_review_transactions(slug, [t_office["bank_txn_id"]], reviewer="bob", data_dir=dd)
            posted = post_ready_transactions(slug, bank_txn_ids=[t_office["bank_txn_id"]], actor="bob", data_dir=dd)
            self.assertEqual(posted["posted_txns"], 1)
            # Under require_two_step_signoff=True, omitting reviewed_by raises ValueError
            with self.assertRaises(ValueError):
                reverse_and_reopen_txn(slug, t_office["bank_txn_id"], reversal_date="2026-01-31", reason="Fix", actor="bob", data_dir=dd)
            reverse_and_reopen_txn(slug, t_office["bank_txn_id"], reversal_date="2026-01-31", reason="Fix", actor="bob", reviewed_by="alice", data_dir=dd)
            q2 = get_review_queue(slug, status_filter="needs_review", data_dir=dd)
            reopened = next(t for g in q2["groups"] for t in g["transactions"] if t["bank_txn_id"] == t_office["bank_txn_id"])
            self.assertEqual(reopened["reviewed_by"], "")

    def test_4_reconciliation_signoff_blocks_unbalanced_and_post_signoff_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "recon-guard"
            create_workspace(slug, "Recon Guard LLC", data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            set_workspace_policy(paths.books_db, require_two_step_signoff=True, actor="partner")

            chk = add_bank_account(slug, account_code="1010", kind="checking", sign_convention="positive_inflow", opening_balance_cents=100000, opening_date="2025-12-31", data_dir=dd)
            import_bank_csv(
                slug, chk["id"],
                b"Date,Description,Amount\n2026-01-10,OFFICE SUPPLIES,-100.00\n",
                filename="jan.csv", opening_balance_cents=100000, closing_balance_cents=90000, data_dir=dd,
            )
            q = get_review_queue(slug, data_dir=dd)
            tid = q["groups"][0]["bank_txn_ids"][0]
            approve_transactions(slug, [tid], target_account_code="6220", actor="alice", data_dir=dd)
            signoff_review_transactions(slug, [tid], reviewer="bob", data_dir=dd)
            post_ready_transactions(slug, actor="bob", data_dir=dd)

            # Unbalanced draft cannot be signed off
            save_draft_reconciliation(
                slug, chk["id"], period_start="2026-01-01", period_end="2026-01-31",
                opening_cents=100000, closing_cents=88888, prepared_by="alice", data_dir=dd,
            )
            with self.assertRaises(ValueError):
                signoff_reconciliation(
                    slug, chk["id"], period_start="2026-01-01", period_end="2026-01-31",
                    reviewer="bob", data_dir=dd,
                )

            # Valid balanced draft -> signed off -> post new JE -> finalize must reject stale sign-off
            save_draft_reconciliation(
                slug, chk["id"], period_start="2026-01-01", period_end="2026-01-31",
                opening_cents=100000, closing_cents=90000, prepared_by="alice", data_dir=dd,
            )
            signoff_reconciliation(
                slug, chk["id"], period_start="2026-01-01", period_end="2026-01-31",
                reviewer="bob", data_dir=dd,
            )
            # Post an extra entry on 2026-01-15 so head_hash and GL balance change
            post_entry(
                paths.books_db, "2026-01-15", "MAIN", "Late fee",
                [{"account_code": "6272", "debit": "10.00"}, {"account_code": "1010", "credit": "10.00"}],
            )
            with self.assertRaises(ValueError):
                finalize_reconciliation(
                    slug, chk["id"], period_start="2026-01-01", period_end="2026-01-31",
                    opening_cents=100000, closing_cents=89000, reconciled_by="alice", data_dir=dd,
                )

    def test_5_scorp_1120s_no_schedule_c_account_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "scorp-clean"
            create_workspace(slug, "Acme S-Corp Inc", template="s-corp-1120s", tax_year=2026, data_dir=dd)
            chk = add_bank_account(slug, account_code="1010", kind="checking", sign_convention="positive_inflow", opening_balance_cents=500000, opening_date="2025-12-31", data_dir=dd)
            import_bank_csv(
                slug, chk["id"],
                (
                    b"Date,Description,Amount\n"
                    b"2026-01-05,META ADS *ACME,-300.00\n"
                    b"2026-01-10,IRS USATAXPYMT 1040ES,-1000.00\n"
                    b"2026-01-15,OAKRIDGE COMMERCIAL PROP RENT,-2500.00\n"
                ),
                filename="q1.csv", opening_balance_cents=500000, closing_balance_cents=120000, data_dir=dd,
            )
            q = get_review_queue(slug, data_dir=dd)
            by_desc = {t["raw_description"]: t for g in q["groups"] for t in g["transactions"]}
            # META ADS must suggest 6160 Advertising (NOT 6080 Salaries & Wages!)
            self.assertEqual(by_desc["META ADS *ACME"]["target_account_code"], "6160")
            # IRS 1040ES must suggest 3200 Shareholder Distributions (NOT 3300 Contributions!)
            self.assertEqual(by_desc["IRS USATAXPYMT 1040ES"]["target_account_code"], "3200")

            # Rent (6110 on 1120-S) must NOT be flagged on Form 1099-NEC
            rent_id = by_desc["OAKRIDGE COMMERCIAL PROP RENT"]["bank_txn_id"]
            approve_transactions(slug, [rent_id], target_account_code="6110", data_dir=dd)
            post_ready_transactions(slug, data_dir=dd)
            w1099 = compute_1099_nec_worksheet(slug, tax_year=2026, data_dir=dd)
            # S-Corp 6110 Rents IS 1099-MISC Box 1 tracked (v0.5.1), so unmapped rent payee appears as 1099-MISC Box 1 (Rents)
        self.assertEqual(len(w1099["unmapped_payees"]), 1)
        self.assertEqual(w1099["unmapped_payees"][0]["form_type"], "1099-MISC")
        self.assertEqual(w1099["unmapped_payees"][0]["form_box"], "Box 1 (Rents)")

    def test_6_pdf_intake_uncommad_thousands_trailing_minus_and_card_sign(self) -> None:
        # Uncomma'd >= $1,000 balances
        o_c, c_c = _extract_balances("Beginning Balance: $1250.00\nEnding Balance: $2450.50")
        self.assertEqual(o_c, 125000)
        self.assertEqual(c_c, 245050)

        # Trailing minus normalization
        val, st = _parse_pdf_money("100.00-")
        self.assertEqual(st, "ok")
        self.assertEqual(str(val), "-100.00")

        # Credit card with explicit positive_inflow convention must NOT flip -100.00
        signed = _normalize_signed_cents(
            -10000, "-100.00",
            section_sign=None, account_kind="credit_card",
            sign_convention="positive_inflow", detected_bank="chase",
        )
        self.assertEqual(signed, -10000)

    def test_7_cross_template_lead_sheet_and_commercial_cash_1000(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "schedc-to-1120s"
            create_workspace(slug, "Test Co", template="schedule-c-cash", tax_year=2026, data_dir=dd)
            paths = resolve_workspace_paths(slug, data_dir=dd)
            post_entry(
                paths.books_db, "2026-02-01", "MAIN", "Sales",
                [{"account_code": "1010", "debit": "5000.00"}, {"account_code": "4010", "credit": "5000.00"}],
            )
            # Override template to s-corp-1120s: 4010 must map to L1a_gross_receipts, not L5_other_income
            lead = entity_lead_sheet(slug, tax_year=2026, template="s-corp-1120s", data_dir=dd)
            self.assertEqual(lead["line_1a_gross_receipts_cents"], 500000)

            # Commercial GAAP ledger with account 1000 Cash
            comm_db = dd / "comm.sqlite"
            init_ledger(comm_db, template="commercial")
            post_entry(
                comm_db, "2026-01-10", "MAIN", "Cash revenue",
                [{"account_code": "1000", "debit": "2500.00"}, {"account_code": "4000", "credit": "2500.00"}],
            )
            cf = cash_flow_direct(comm_db, start_date="2026-01-01", end_date="2026-12-31")
            self.assertIn("1000", cf["cash_account_codes"])
            self.assertEqual(cf["ending_cash_cents"], 250000)
            self.assertTrue(cf["reconciles"])

    def test_8_receipt_ocr_url_and_bad_json_raises_runtime_error_and_cli_actor(self) -> None:
        self.assertEqual(_normalize_base_url("http://127.0.0.1:11434/v1"), "http://127.0.0.1:11434")

        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return b'{"message": {"content": "not valid json prose"}}'

        with mock.patch("local_cpa.receipt_ocr._build_strict_loopback_opener") as m_op:
            m_op.return_value.open.return_value = _FakeResp()
            with self.assertRaises(RuntimeError):
                _call_ollama_vision(
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen2.5vl:7b",
                    image_bytes=b"\x89PNG\r\n\x1a\n",
                )

        # CLI --actor on owner-draw
        with tempfile.TemporaryDirectory() as td:
            dd = ["--data-dir", td]
            _run_cli_json(["smb", *dd, "init-client", "--slug", "cli-act", "--name", "CLI Actor LLC"])
            chk = _run_cli_json(["smb", *dd, "add-account", "--slug", "cli-act", "--code", "1010", "--opening", "100", "--opening-date", "2025-12-31"])
            assert isinstance(chk, dict)
            csv_p = Path(td) / "c.csv"
            csv_p.write_text("Date,Description,Amount\n2026-01-05,WHOLE FOODS,-25.00\n", encoding="utf-8")
            _run_cli_json(["smb", *dd, "import-csv", "--slug", "cli-act", "--account-id", str(chk["id"]), str(csv_p), "--opening", "100", "--closing", "75"])
            q = _run_cli_json(["smb", *dd, "review-queue", "--slug", "cli-act", "--compact"])
            assert isinstance(q, dict)
            tid = q["groups"][0]["bank_txn_ids"][0]
            dr = _run_cli_json(["smb", *dd, "owner-draw", "--slug", "cli-act", "--txn-ids", str(tid), "--actor", "staff-jane"])
            assert isinstance(dr, dict)
            self.assertEqual(dr["updated_count"], 1)


if __name__ == "__main__":
    unittest.main()
