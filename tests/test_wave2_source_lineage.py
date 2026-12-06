"""
Wave 2B tests: Source-Lineage Citations (PDF page + CSV row provenance)
and Wave 1C `smb_intake.py` template-aware merchant-pack hookup.
"""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from local_cpa.ledger import init_ledger, open_ledger, verify_chain
from local_cpa.pdf_intake import (
    _extract_rows_from_table,
    _extract_rows_from_text_lines,
    import_bank_pdf,
)
from local_cpa.reports import format_source_citation, general_ledger_detail
from local_cpa.review import approve_transactions, get_review_queue, post_ready_transactions
from local_cpa.schema_smb import ensure_smb_schema
from local_cpa.smb_intake import import_bank_csv
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths
from local_cpa.xlsx_export import export_workpapers_xlsx


class _FakePdfPage:
    def __init__(self, text: str, tables: List[List[List[Any]]] | None = None) -> None:
        self._text = text
        self._tables = tables or []

    def extract_text(self) -> str:
        return self._text

    def extract_tables(self) -> List[List[List[Any]]]:
        return self._tables


class _FakePdfDoc:
    def __init__(self, pages: List[_FakePdfPage]) -> None:
        self.pages = pages

    def __enter__(self) -> "_FakePdfDoc":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakePdfPlumber:
    def __init__(self, pages: List[_FakePdfPage]) -> None:
        self._pages = pages

    def open(self, _bio: io.BytesIO) -> _FakePdfDoc:
        return _FakePdfDoc(self._pages)


class TestWave2SourceLineage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_format_source_citation_helper(self) -> None:
        self.assertEqual(format_source_citation("stmt.pdf", page=3, row_index=5), "stmt.pdf#p3")
        self.assertEqual(format_source_citation("file.csv", page=None, row_index=2), "file.csv#r2")
        self.assertEqual(format_source_citation("receipt.jpg", page=None, row_index=None), "receipt.jpg")
        self.assertIsNone(format_source_citation(None, page=1, row_index=2))
        self.assertIsNone(format_source_citation("   ", page=1, row_index=2))

    def test_pdf_extractors_capture_source_page_and_row_index(self) -> None:
        table = [
            ["Date", "Description", "Amount"],
            ["01/05/2026", "HOME DEPOT #1234", "-125.00"],
            ["01/08/2026", "ACME CLIENT DEPOSIT", "500.00"],
        ]
        table_rows = _extract_rows_from_table(
            table,
            page_num=2,
            period_start="2026-01-01",
            period_end="2026-01-31",
            account_kind="checking",
            sign_convention="positive_inflow",
            detected_bank="chase",
        )
        self.assertEqual(len(table_rows), 2)
        self.assertEqual(table_rows[0]["source_page"], 2)
        self.assertEqual(table_rows[0]["source_row_index"], 2)
        self.assertEqual(table_rows[1]["source_page"], 2)
        self.assertEqual(table_rows[1]["source_row_index"], 3)

        page_text = (
            "Withdrawals\n"
            "01/12/2026 ADOBE CREATIVE CLOUD 59.99\n"
            "01/15/2026 COMCAST BUSINESS 120.00\n"
        )
        text_rows, _sec = _extract_rows_from_text_lines(
            page_text,
            page_num=3,
            period_start="2026-01-01",
            period_end="2026-01-31",
            account_kind="checking",
            sign_convention="positive_inflow",
            detected_bank="generic",
            section_sign=None,
        )
        self.assertEqual(len(text_rows), 2)
        self.assertEqual(text_rows[0]["source_page"], 3)
        self.assertEqual(text_rows[0]["source_row_index"], 2)
        self.assertEqual(text_rows[1]["source_page"], 3)
        self.assertEqual(text_rows[1]["source_row_index"], 3)

    def test_existing_db_migration_adds_lineage_columns_preserving_verify_chain(self) -> None:
        db_path = self.root / "legacy_books.sqlite"
        init_ledger(db_path, template="schedule-c-cash")

        # Simulate a legacy v0.3 bank_txns table lacking source_page & source_row_index
        con = open_ledger(db_path)
        try:
            con.execute("BEGIN IMMEDIATE")
            ensure_smb_schema(con)
            con.execute("DROP TRIGGER IF EXISTS prevent_bank_txns_update")
            con.execute("DROP TRIGGER IF EXISTS prevent_bank_txns_delete")
            con.execute("DROP TABLE txn_review")
            con.execute("DROP TABLE review_events")
            con.execute("DROP TABLE entry_links")
            con.execute("DROP TABLE receipt_attachments")
            con.execute("DROP TABLE bank_txns")
            con.execute(
                """
                CREATE TABLE bank_txns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id INTEGER NOT NULL REFERENCES import_batches(id),
                    bank_account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
                    row_num INTEGER NOT NULL CHECK (row_num >= 1),
                    txn_date TEXT NOT NULL,
                    raw_description TEXT NOT NULL,
                    norm_payee TEXT NOT NULL DEFAULT '',
                    signed_cents INTEGER NOT NULL,
                    duplicate_ordinal INTEGER NOT NULL DEFAULT 1 CHECK (duplicate_ordinal >= 1),
                    within_batch_repeat INTEGER NOT NULL DEFAULT 0 CHECK (within_batch_repeat IN (0, 1)),
                    fingerprint TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                )
                """
            )
            con.execute("COMMIT")

            cols_before = {r[1] for r in con.execute("PRAGMA table_info(bank_txns)").fetchall()}
            self.assertNotIn("source_page", cols_before)
            self.assertNotIn("source_row_index", cols_before)

            # Re-running ensure_smb_schema() inside BEGIN IMMEDIATE adds both columns cleanly
            con.execute("BEGIN IMMEDIATE")
            ensure_smb_schema(con)
            con.execute("COMMIT")

            cols_after = {r[1] for r in con.execute("PRAGMA table_info(bank_txns)").fetchall()}
            self.assertIn("source_page", cols_after)
            self.assertIn("source_row_index", cols_after)
        finally:
            con.close()

        chain = verify_chain(db_path)
        self.assertTrue(chain["valid"])

    def test_csv_and_pdf_lineage_end_to_end_gl_web_and_xlsx(self) -> None:
        create_workspace(
            "lineage-co",
            display_name="Lineage Consulting LLC",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        ba = add_bank_account(
            "lineage-co",
            account_code="1010",
            institution="Chase",
            last4="4321",
            kind="checking",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )

        # 1. CSV import -> stores source_row_index=2 (first data row after header), source_page=None
        csv_payload = (
            "Date,Description,Amount\n"
            "2026-01-10,ADOBE SYSTEMS INC,-59.99\n"
            "2026-01-15,CLIENT RETAINER DEPOSIT,2500.00\n"
        ).encode("utf-8")
        import_bank_csv(
            "lineage-co",
            ba["id"],
            csv_payload,
            filename="file.csv",
            opening_balance_cents=100000,
            closing_balance_cents=344001,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )

        # 2. PDF import -> stores source_page=3 and source_row_index on bank_txns
        fake_pages = [
            _FakePdfPage(
                "JPMorgan Chase\n"
                "Account Holder: Lineage Consulting LLC\n"
                "Account Number: XXXX-4321\n"
                "Statement Period: 02/01/2026 through 02/28/2026\n"
                "Beginning Balance: $3,440.01\n"
                "Ending Balance: $3,315.01\n"
            ),
            _FakePdfPage("Page 2 Summary Only\n"),
            _FakePdfPage(
                "Withdrawals\n"
                "02/05/2026 COMCAST BUSINESS 125.00\n"
            ),
        ]
        with mock.patch("local_cpa.pdf_intake._require_pdfplumber", return_value=_FakePdfPlumber(fake_pages)):
            import_bank_pdf(
                "lineage-co",
                ba["id"],
                b"%PDF-1.4\n%%EOF\n",
                filename="stmt.pdf",
                data_dir=self.data_dir,
            )

        # Verify raw bank_txns provenance columns directly
        paths = resolve_workspace_paths("lineage-co", data_dir=self.data_dir)
        con = sqlite3.connect(str(paths.books_db))
        con.row_factory = sqlite3.Row
        try:
            txns = [
                dict(r)
                for r in con.execute(
                    "SELECT id, raw_description, source_page, source_row_index FROM bank_txns ORDER BY id ASC"
                ).fetchall()
            ]
        finally:
            con.close()

        self.assertEqual(len(txns), 3)
        self.assertIsNone(txns[0]["source_page"])
        self.assertEqual(txns[0]["source_row_index"], 2)
        self.assertIsNone(txns[1]["source_page"])
        self.assertEqual(txns[1]["source_row_index"], 3)
        self.assertEqual(txns[2]["source_page"], 3)
        self.assertEqual(txns[2]["source_row_index"], 2)

        # Approve and post all three transactions
        approve_transactions("lineage-co", [txns[0]["id"]], target_account_code="6271", data_dir=self.data_dir)
        approve_transactions("lineage-co", [txns[1]["id"]], target_account_code="4010", data_dir=self.data_dir)
        approve_transactions("lineage-co", [txns[2]["id"]], target_account_code="6250", data_dir=self.data_dir)
        post_res = post_ready_transactions("lineage-co", data_dir=self.data_dir)
        self.assertEqual(post_res["posted_txns"], 3)

        # 3. Verify reports.general_ledger_detail exposes source_file, source_page, source_row_index, source_citation
        gl = general_ledger_detail(
            "lineage-co",
            start_date="2026-01-01",
            end_date="2026-12-31",
            data_dir=self.data_dir,
        )
        cits_by_acct = {ln["account_code"]: ln for ln in gl["lines"]}
        self.assertEqual(cits_by_acct["6271"]["source_file"], "file.csv")
        self.assertIsNone(cits_by_acct["6271"]["source_page"])
        self.assertEqual(cits_by_acct["6271"]["source_row_index"], 2)
        self.assertEqual(cits_by_acct["6271"]["source_citation"], "file.csv#r2")

        self.assertEqual(cits_by_acct["4010"]["source_citation"], "file.csv#r3")

        self.assertEqual(cits_by_acct["6250"]["source_file"], "stmt.pdf")
        self.assertEqual(cits_by_acct["6250"]["source_page"], 3)
        self.assertEqual(cits_by_acct["6250"]["source_row_index"], 2)
        self.assertEqual(cits_by_acct["6250"]["source_citation"], "stmt.pdf#p3")
        self.assertIn("file.csv#r2", gl["source_citations"])
        self.assertIn("stmt.pdf#p3", gl["source_citations"])

        # 4. Verify web.py /api/smb/reports/gl drill-down (P&L account, BS as_of, Lead Sheet tax_line)
        srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _get_json(path_qs: str) -> Dict[str, Any]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path_qs}",
                    headers={"X-LocalCPA-Token": srv.session_token},
                )
                with urllib.request.urlopen(req) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            pnl_drill = _get_json(
                "/api/smb/reports/gl?slug=lineage-co&account_code=6271&start_date=2026-01-01&end_date=2026-12-31"
            )
            self.assertEqual(len(pnl_drill["lines"]), 1)
            self.assertEqual(pnl_drill["lines"][0]["source_citation"], "file.csv#r2")

            bs_drill = _get_json(
                "/api/smb/reports/gl?slug=lineage-co&account_code=6250&as_of=2026-02-28"
            )
            self.assertEqual(len(bs_drill["lines"]), 1)
            self.assertEqual(bs_drill["lines"][0]["source_citation"], "stmt.pdf#p3")

            lead_drill = _get_json(
                "/api/smb/reports/gl?slug=lineage-co&tax_line=L25_utilities"
            )
            self.assertEqual(len(lead_drill["lines"]), 1)
            self.assertEqual(lead_drill["lines"][0]["source_citation"], "stmt.pdf#p3")
        finally:
            srv.shutdown()
            srv.server_close()

        # 5. Verify xlsx_export.py General_Ledger tab contains Source Citation column & citations
        xlsx_path = self.root / "lineage_ty2026.xlsx"
        meta = export_workpapers_xlsx(
            "lineage-co",
            tax_year=2026,
            output_path=xlsx_path,
            data_dir=self.data_dir,
        )
        self.assertEqual(meta["sheet_count"], 7)
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            ns = {"ss": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            sheet_names = [el.attrib["name"] for el in wb_root.findall(".//ss:sheet", ns)]
            self.assertIn("General_Ledger", sheet_names)
            gl_idx = sheet_names.index("General_Ledger") + 1
            gl_xml = zf.read(f"xl/worksheets/sheet{gl_idx}.xml").decode("utf-8")
            self.assertIn("Source Citation", gl_xml)
            self.assertIn("file.csv#r2", gl_xml)
            self.assertIn("stmt.pdf#p3", gl_xml)
            self.assertIn("<f>SUM(", gl_xml)

    def test_schedule_e_rental_csv_import_home_depot_suggests_6140(self) -> None:
        create_workspace(
            "oak-street-rental",
            display_name="Oak Street Rental LLC",
            template="schedule-e-rental",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        ba = add_bank_account(
            "oak-street-rental",
            account_code="1010",
            institution="Chase",
            last4="9988",
            kind="checking",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )
        csv_payload = (
            "Date,Description,Amount\n"
            "2026-03-04,THE HOME DEPOT #4012,-248.75\n"
        ).encode("utf-8")
        res = import_bank_csv(
            "oak-street-rental",
            ba["id"],
            csv_payload,
            filename="rental_mar2026.csv",
            data_dir=self.data_dir,
        )
        self.assertEqual(res["rows_inserted"], 1)
        self.assertEqual(res["waterfall"]["merchant_pack"], 1)

        queue = get_review_queue("oak-street-rental", status_filter="needs_review", data_dir=self.data_dir)
        self.assertEqual(len(queue["groups"]), 1)
        grp = queue["groups"][0]
        self.assertEqual(grp["suggested_account_code"], "6140")
        self.assertEqual(grp["suggestion_source"], "merchant_pack")


if __name__ == "__main__":
    unittest.main()
