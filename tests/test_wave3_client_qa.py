"""
Wave 3B tests: Round-Trip Client Q&A Import (`import_client_answers`),
durable `client_qa` history, rule promotion (`promote_client_answer_to_rule`),
enhanced `export_ask_client_sheet`, CLI commands, and MCP tools.
"""
from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from local_cpa.agent_mcp import (
    SMB_AGENT_DRAFT_TOOLS,
    handle_smb_agent_tool_call,
)
from local_cpa.cli import main as cli_main
from local_cpa.client_qa import (
    import_client_answers,
    list_client_qa_history,
    promote_client_answer_to_rule,
)
from local_cpa.ledger import verify_chain
from local_cpa.review import flag_ask_client, get_review_queue
from local_cpa.smb_intake import import_bank_csv
from local_cpa.tax_1099 import export_ask_client_sheet
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)


def _rewrite_exported_csv(
    csv_text: str,
    updates_by_index: dict[int, dict[str, str]],
) -> str:
    reader = csv.DictReader(io.StringIO(csv_text))
    assert reader.fieldnames is not None
    rows = list(reader)
    for idx, patch in updates_by_index.items():
        for k, v in patch.items():
            rows[idx][k] = v
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=reader.fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


class TestWave3ClientQA(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.data_dir = self.root / "data"
        self.inbox_dir = self.root / "inbox"
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.slug = "qa-client"

        create_workspace(
            self.slug,
            "QA Test Studio LLC",
            tax_year=2026,
            filing_status="single",
            data_dir=self.data_dir,
        )
        self.bank = add_bank_account(
            self.slug,
            account_code="1010",
            institution="Chase",
            last4="4411",
            kind="checking",
            opening_balance_cents=500_000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )

        stmt_csv = (
            "Date,Description,Amount\n"
            "2026-03-05,ACME STUDIO HARDWARE #102,-425.00\n"
            "2026-03-11,RIVERFRONT PRINTING CO,-180.00\n"
            "2026-03-19,MYSTERY CHECK 1044,-950.00\n"
        ).encode("utf-8")
        self.batch = import_bank_csv(
            self.slug,
            self.bank["id"],
            stmt_csv,
            filename="chase_2026_03.csv",
            opening_balance_cents=500_000,
            closing_balance_cents=344_500,
            period_start="2026-03-01",
            period_end="2026-03-31",
            data_dir=self.data_dir,
        )
        queue = get_review_queue(self.slug, data_dir=self.data_dir)
        self.txn_ids = [tid for g in queue["groups"] for tid in g["bank_txn_ids"]]
        self.assertEqual(len(self.txn_ids), 3)

        flag_ask_client(
            self.slug,
            self.txn_ids,
            "Please confirm business purpose for this payment.",
            actor="cpa_prep",
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self.td.cleanup()

    def _je_count(self) -> int:
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            row = con.execute("SELECT COUNT(*) AS cnt FROM journal_entries").fetchone()
            return int(row["cnt"])
        finally:
            con.close()

    def test_round_trip_export_and_import_with_valid_and_invalid_hints(self) -> None:
        je_before = self._je_count()

        # Pre-populate an existing review_note on row 0 to verify clean preservation
        exported_csv = export_ask_client_sheet(self.slug, fmt="csv", data_dir=self.data_dir)
        parsed = list(csv.DictReader(io.StringIO(exported_csv)))
        self.assertEqual(len(parsed), 3)
        for col in ("staged_id", "payee_key", "client_answer", "suggested_account_hint", "your_answer"):
            self.assertIn(col, parsed[0])

        first_tid = int(parsed[0]["staged_id"])
        second_tid = int(parsed[1]["staged_id"])

        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE txn_review SET review_note = ? WHERE bank_txn_id = ?",
                ("Initial preparer note: check invoice.", first_tid),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        # Fill row 0 with valid account hint '6220' (Supplies),
        # row 1 with invalid account hint '9999',
        # leave row 2 blank.
        filled_csv = _rewrite_exported_csv(
            exported_csv,
            {
                0: {
                    "client_answer": "Studio lighting supplies for client shoot",
                    "suggested_account_hint": "6220",
                },
                1: {
                    "client_answer": "Marketing brochures for trade show",
                    "suggested_account_hint": "9999",
                },
            },
        )

        # Also test UTF-8-SIG bytes input
        summary = import_client_answers(
            self.slug,
            ("\ufeff" + filled_csv).encode("utf-8"),
            actor="cpa_reviewer",
            source_filename="march_answers.csv",
            data_dir=self.data_dir,
        )

        self.assertEqual(summary["imported_count"], 2)
        self.assertEqual(summary["skipped_blank"], 1)
        self.assertEqual(summary["unmatched_rows"], [])
        self.assertEqual(summary["matched_txn_ids"], [first_tid, second_tid])
        self.assertEqual(len(summary["qa_ids"]), 2)
        # Invalid account hint must produce a warning without failing import
        self.assertTrue(any("9999" in w for w in summary["warnings"]))

        # Verify ZERO journal entries were auto-posted and ledger hash chain is intact
        self.assertEqual(self._je_count(), je_before)
        db_path = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db
        chain = verify_chain(db_path)
        self.assertTrue(chain["valid"])

        # Verify txn_review rows: review_note preserved + updated, target_account_code updated on valid hint only
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            r0 = con.execute(
                "SELECT status, target_account_code, client_answer, review_note, posted_entry_id "
                "FROM txn_review WHERE bank_txn_id = ?",
                (first_tid,),
            ).fetchone()
            self.assertEqual(r0["status"], "needs_review")
            self.assertEqual(r0["target_account_code"], "6220")
            self.assertEqual(r0["client_answer"], "Studio lighting supplies for client shoot")
            self.assertIn("Initial preparer note: check invoice.", r0["review_note"])
            self.assertIn("[Client Q&A] Studio lighting supplies for client shoot", r0["review_note"])
            self.assertIsNone(r0["posted_entry_id"])

            r1 = con.execute(
                "SELECT status, target_account_code, client_answer, review_note, posted_entry_id "
                "FROM txn_review WHERE bank_txn_id = ?",
                (second_tid,),
            ).fetchone()
            self.assertEqual(r1["status"], "needs_review")
            self.assertNotEqual(r1["target_account_code"], "9999")
            self.assertEqual(r1["client_answer"], "Marketing brochures for trade show")
            self.assertIn("[Client Q&A] Marketing brochures for trade show", r1["review_note"])
            self.assertIsNone(r1["posted_entry_id"])

            ev_cnt = con.execute(
                "SELECT COUNT(*) AS cnt FROM review_events WHERE action = 'import_client_answer'"
            ).fetchone()["cnt"]
            self.assertEqual(int(ev_cnt), 2)
        finally:
            con.close()

        # Verify durable client_qa history persisted
        history = list_client_qa_history(self.slug, data_dir=self.data_dir)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["source_filename"], "march_answers.csv")
        self.assertEqual(history[0]["imported_by"], "cpa_reviewer")

        # Verify payee_key filter works
        filtered = list_client_qa_history(
            self.slug, payee_key=parsed[0]["payee_key"], data_dir=self.data_dir
        )
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["suggested_account_code"], "6220")

    def test_payee_key_fallback_and_unmatched_rows(self) -> None:
        exported_csv = export_ask_client_sheet(self.slug, fmt="csv", data_dir=self.data_dir)
        parsed = list(csv.DictReader(io.StringIO(exported_csv)))
        target_payee = parsed[0]["payee_key"]

        # CSV without staged_id — matches by payee_key, plus one unmatched payee
        csv_body = (
            "payee_key,client_answer,suggested_account_hint\n"
            f"{target_payee},Client confirmed studio hardware,6220\n"
            "NONEXISTENT VENDOR XYZ,Some answer,6220\n"
            f"{target_payee},,\n"
        )
        res = import_client_answers(self.slug, csv_body, data_dir=self.data_dir)
        self.assertEqual(res["imported_count"], 1)
        self.assertEqual(res["skipped_blank"], 1)
        self.assertEqual(len(res["unmatched_rows"]), 1)
        self.assertEqual(res["unmatched_rows"][0]["payee_key"], "NONEXISTENT VENDOR XYZ")

    def test_promote_client_answer_to_rule(self) -> None:
        exported_csv = export_ask_client_sheet(self.slug, fmt="csv", data_dir=self.data_dir)
        filled_csv = _rewrite_exported_csv(
            exported_csv,
            {0: {"client_answer": "Recurring printing vendor for client mailers"}},
        )
        imp = import_client_answers(self.slug, filled_csv, data_dir=self.data_dir)
        qa_id = imp["qa_ids"][0]

        # Invalid account must fail cleanly
        with self.assertRaises(ValueError):
            promote_client_answer_to_rule(self.slug, qa_id, "9999", data_dir=self.data_dir)

        promoted = promote_client_answer_to_rule(
            self.slug, qa_id, "6100", actor="senior_cpa", data_dir=self.data_dir
        )
        self.assertEqual(promoted["qa_id"], qa_id)
        self.assertEqual(promoted["account_code"], "6100")
        rule_id = promoted["promoted_rule_id"]
        self.assertIsInstance(rule_id, int)
        self.assertFalse(promoted["rule"]["auto_approve"])

        # Verify rules row and client_qa.promoted_rule_id link
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            r = con.execute("SELECT pattern, match_type, target_account_code, active FROM rules WHERE id = ?", (rule_id,)).fetchone()
            self.assertIsNotNone(r)
            self.assertEqual(r["match_type"], "exact")
            self.assertEqual(r["target_account_code"], "6100")
            self.assertEqual(int(r["active"]), 1)

            qa = con.execute("SELECT promoted_rule_id FROM client_qa WHERE id = ?", (qa_id,)).fetchone()
            self.assertEqual(int(qa["promoted_rule_id"]), rule_id)
        finally:
            con.close()

    def test_cli_import_client_answers_and_qa_history(self) -> None:
        exported_csv = export_ask_client_sheet(self.slug, fmt="csv", data_dir=self.data_dir)
        filled_csv = _rewrite_exported_csv(
            exported_csv,
            {0: {"client_answer": "CLI imported answer", "suggested_account_hint": "6220"}},
        )
        csv_path = self.root / "returned_answers.csv"
        csv_path.write_text(filled_csv, encoding="utf-8")

        buf_imp = io.StringIO()
        with redirect_stdout(buf_imp):
            cli_main(
                [
                    "--data-dir",
                    str(self.data_dir),
                    "smb",
                    "import-client-answers",
                    "--slug",
                    self.slug,
                    "--file",
                    str(csv_path),
                    "--actor",
                    "cli_cpa",
                ]
            )
        imp_out = json.loads(buf_imp.getvalue())
        self.assertEqual(imp_out["imported_count"], 1)
        self.assertEqual(imp_out["source_filename"], "returned_answers.csv")
        self.assertEqual(imp_out["actor"], "cli_cpa")

        buf_hist = io.StringIO()
        with redirect_stdout(buf_hist):
            cli_main(
                [
                    "--data-dir",
                    str(self.data_dir),
                    "smb",
                    "qa-history",
                    "--slug",
                    self.slug,
                ]
            )
        hist_out = json.loads(buf_hist.getvalue())
        self.assertEqual(hist_out["slug"], self.slug)
        self.assertEqual(len(hist_out["items"]), 1)
        self.assertEqual(hist_out["items"][0]["client_answer"], "CLI imported answer")

    def test_mcp_import_client_answers_and_promote_qa_rule(self) -> None:
        self.assertIn("smb_import_client_answers", SMB_AGENT_DRAFT_TOOLS)
        self.assertIn("smb_promote_qa_rule", SMB_AGENT_DRAFT_TOOLS)

        exported_csv = export_ask_client_sheet(self.slug, fmt="csv", data_dir=self.data_dir)
        filled_csv = _rewrite_exported_csv(
            exported_csv,
            {0: {"client_answer": "MCP imported answer", "suggested_account_hint": "6220"}},
        )

        # Tier B tool must succeed with allow_ledger_writes=False (never posts to GL)
        imp_res = handle_smb_agent_tool_call(
            "smb_import_client_answers",
            {
                "slug": self.slug,
                "csv_content": filled_csv,
                "source_filename": "mcp_answers.csv",
                "actor": "mcp_agent",
            },
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            allow_ledger_writes=False,
        )
        self.assertEqual(imp_res["imported_count"], 1)
        qa_id = imp_res["qa_ids"][0]

        prom_res = handle_smb_agent_tool_call(
            "smb_promote_qa_rule",
            {
                "slug": self.slug,
                "qa_id": qa_id,
                "account_code": "6220",
                "actor": "mcp_agent",
            },
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            allow_ledger_writes=False,
        )
        self.assertEqual(prom_res["qa_id"], qa_id)
        self.assertEqual(prom_res["account_code"], "6220")
        self.assertIsInstance(prom_res["promoted_rule_id"], int)


if __name__ == "__main__":
    unittest.main()
