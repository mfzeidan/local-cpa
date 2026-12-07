"""
Wave 5B tests:
- Accrual Bank Reconciliation with Deposits-in-Transit (DIT) & Outstanding Checks (OC)
- QuickBooks Desktop (.iif) & QuickBooks Online (QBO Journal Entry CSV) exporters
- Year-End Packet QB export integration (`include_qb_export`) & non-calendar fiscal year
- CLI `smb export-qb` and `smb packet --include-qb-export`
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

from local_cpa.cli import main as cli_main
from local_cpa.ledger import post_entry, reverse_entry, verify_chain
from local_cpa.packet import build_year_end_packet, get_close_readiness
from local_cpa.qb_export import export_qbd_iif, export_qbo_journal_csv
from local_cpa.reconcile import (
    compute_reconciliation,
    finalize_reconciliation,
    list_reconciliations,
    save_draft_reconciliation,
)
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths
from local_cpa.xlsx_export import export_workpapers_xlsx


class TestWave5BankRecDITAndOC(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._td.name)
        self.slug = "accrual-rec-co"
        create_workspace(
            self.slug,
            "Accrual Rec Co",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        acct = add_bank_account(
            self.slug,
            account_code="1010",
            account_name="Operating Checking",
            institution="Mercury",
            last4="4421",
            kind="checking",
            opening_balance_cents=100_000,  # $1,000.00
            opening_date="2025-12-31",
            data_dir=self.data_dir,
        )
        self.bank_account_id = acct["id"]
        self.books_db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db

        # Post a $500.00 deposit in transit (on books 2026-01-31, not yet cleared on bank)
        post_entry(
            self.books_db,
            entry_date="2026-01-31",
            fund_code="MAIN",
            description="Client check deposit in transit",
            lines=[
                {"account_code": "1010", "debit": "500.00"},
                {"account_code": "4010", "credit": "500.00"},
            ],
        )
        # Post a $200.00 check written 2026-01-30 (outstanding check, not yet cleared on bank)
        post_entry(
            self.books_db,
            entry_date="2026-01-30",
            fund_code="MAIN",
            description="Check #1042 to landlord",
            lines=[
                {"account_code": "6202", "debit": "200.00"},
                {"account_code": "1010", "credit": "200.00"},
            ],
        )
        # GL closing balance as of 2026-01-31 = $1,000 + $500 - $200 = $1,300.00 (130_000 cents)
        # Bank statement closing balance = $1,000.00 (100_000 cents)
        # Adjusted bank = 100_000 + 50_000 (DIT) - 20_000 (OC) = 130_000 == GL closing -> $0.00 variance

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_dit_and_oc_exact_zero_variance_finalizes_and_exports_xlsx(self) -> None:
        dit = [{"amount_cents": 50_000, "description": "Deposit #101", "date": "2026-01-31"}]
        oc = [{"amount_cents": 20_000, "ref": "CHK-1042", "description": "Rent check", "date": "2026-01-30"}]

        # Without DIT/OC, variance is -30_000 cents and finalization must refuse
        check_no_timing = compute_reconciliation(
            self.slug,
            self.bank_account_id,
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=100_000,
            closing_cents=100_000,
            data_dir=self.data_dir,
        )
        self.assertEqual(check_no_timing["variance_cents"], -30_000)
        self.assertFalse(check_no_timing["can_reconcile"])
        with self.assertRaises(ValueError):
            finalize_reconciliation(
                self.slug,
                self.bank_account_id,
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100_000,
                closing_cents=100_000,
                data_dir=self.data_dir,
            )

        # Non-zero variance even with wrong DIT/OC must be refused
        with self.assertRaises(ValueError):
            finalize_reconciliation(
                self.slug,
                self.bank_account_id,
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100_000,
                closing_cents=100_000,
                deposits_in_transit=[{"amount_cents": 49_999, "description": "Short by 1c"}],
                outstanding_checks=oc,
                data_dir=self.data_dir,
            )

        # Save draft with DIT & OC
        draft = save_draft_reconciliation(
            self.slug,
            self.bank_account_id,
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=100_000,
            closing_cents=100_000,
            deposits_in_transit=dit,
            outstanding_checks=oc,
            prepared_by="alice",
            data_dir=self.data_dir,
        )
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["deposits_in_transit_cents"], 50_000)
        self.assertEqual(draft["outstanding_checks_cents"], 20_000)
        self.assertEqual(draft["adjusted_bank_closing_cents"], 130_000)
        self.assertEqual(draft["variance_cents"], 0)
        self.assertTrue(draft["can_reconcile"])

        # Finalize cleanly
        final = finalize_reconciliation(
            self.slug,
            self.bank_account_id,
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=100_000,
            closing_cents=100_000,
            deposits_in_transit=dit,
            outstanding_checks=oc,
            reconciled_by="bob",
            data_dir=self.data_dir,
        )
        self.assertEqual(final["status"], "reconciled")
        self.assertEqual(final["variance_cents"], 0)
        self.assertEqual(final["adjusted_bank_closing_cents"], 130_000)

        # Ledger hash chain still intact (Schema v2 untouched)
        self.assertTrue(verify_chain(self.books_db)["valid"])

        # list_reconciliations() persists and returns DIT, OC, adjusted closing, timing_items
        recons = list_reconciliations(self.slug, data_dir=self.data_dir)
        self.assertEqual(len(recons), 1)
        rec = recons[0]
        self.assertEqual(rec["deposits_in_transit_cents"], 50_000)
        self.assertEqual(rec["outstanding_checks_cents"], 20_000)
        self.assertEqual(rec["adjusted_bank_closing_cents"], 130_000)
        self.assertEqual(len(rec["timing_items"]), 2)
        self.assertEqual(rec["timing_items"][0]["type"], "deposit_in_transit")
        self.assertEqual(rec["timing_items"][1]["type"], "outstanding_check")

        # Close readiness should NOT flag this accrual rec as stale
        readiness = get_close_readiness(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(readiness["counts"]["stale_reconciliations_count"], 0)

        # XLSX export Recon_CashFlow tab includes DIT, OC, Adjusted Bank Closing
        xlsx_res = export_workpapers_xlsx(self.slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(xlsx_res["output_path"], "r") as zf:
            wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
            self.assertIn("Recon_CashFlow", wb_xml)
            # sheet6 is Recon_CashFlow
            sheet_xml = zf.read("xl/worksheets/sheet6.xml").decode("utf-8")
            self.assertIn("Deposits in Transit", sheet_xml)
            self.assertIn("Outstanding Checks", sheet_xml)
            self.assertIn("Adjusted Bank Closing", sheet_xml)
            self.assertIn("<v>500.00</v>", sheet_xml)
            self.assertIn("<v>200.00</v>", sheet_xml)
            self.assertIn("<v>1300.00</v>", sheet_xml)

    def test_timing_item_validation(self) -> None:
        with self.assertRaises(ValueError):
            compute_reconciliation(
                self.slug,
                self.bank_account_id,
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100_000,
                closing_cents=100_000,
                deposits_in_transit=[{"amount_cents": -100, "description": "Negative"}],
                data_dir=self.data_dir,
            )
        with self.assertRaises(ValueError):
            compute_reconciliation(
                self.slug,
                self.bank_account_id,
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=100_000,
                closing_cents=100_000,
                outstanding_checks=[{"amount_cents": 100}],  # missing description & ref
                data_dir=self.data_dir,
            )


class TestWave5QuickBooksInteropAndPacket(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._td.name)
        self.slug = "qb-export-co"
        create_workspace(
            self.slug,
            "QB Export Co",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.books_db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db

        # Entry 1: normal revenue with tab/newline & formula-injection prefix in memo/description
        post_entry(
            self.books_db,
            entry_date="2026-03-15",
            fund_code="MAIN",
            description="=CMD|' /C calc'!A0\tRevenue\nLine2",
            reference="INV-1001",
            lines=[
                {"account_code": "1010", "debit": "1250.50", "memo": "+Deposit\tMemo\nHere"},
                {"account_code": "4010", "credit": "1250.50", "memo": "@Service Revenue"},
            ],
        )
        # Entry 2: multi-line split expense
        post_entry(
            self.books_db,
            entry_date="2026-04-02",
            fund_code="MAIN",
            description="Office supplies and meals",
            reference="EXP-202",
            lines=[
                {"account_code": "6180", "debit": "80.25", "memo": "Paper & toner"},
                {"account_code": "6242", "debit": "45.75", "memo": "Client lunch"},
                {"account_code": "1010", "credit": "126.00", "memo": "Paid from checking"},
            ],
        )
        # Entry 3: posted then reversed -> both original and reversal MUST be excluded from QB exports
        rev_target = post_entry(
            self.books_db,
            entry_date="2026-05-01",
            fund_code="MAIN",
            description="Erroneous duplicate charge",
            reference="ERR-999",
            lines=[
                {"account_code": "6180", "debit": "99.99"},
                {"account_code": "1010", "credit": "99.99"},
            ],
        )
        reverse_entry(
            self.books_db,
            rev_target["entry_id"],
            reversal_date="2026-05-02",
            reason="Reversed erroneous entry",
        )

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_export_qbd_iif_format_balance_and_sanitization(self) -> None:
        iif_text = export_qbd_iif(self.slug, tax_year=2026, data_dir=self.data_dir)
        lines = iif_text.strip().split("\n")

        self.assertTrue(lines[0].startswith("!TRNS\t"))
        self.assertTrue(lines[1].startswith("!SPL\t"))
        self.assertEqual(lines[2], "!ENDTRNS")

        # Reversed entry & its reversal must not appear
        self.assertNotIn("ERR-999", iif_text)
        self.assertNotIn("99.99", iif_text)

        # Parse TRNS/SPL/ENDTRNS blocks
        blocks: list[list[list[str]]] = []
        current: list[list[str]] = []
        for raw in lines[3:]:
            cols = raw.split("\t")
            if cols[0] == "ENDTRNS":
                blocks.append(current)
                current = []
            else:
                self.assertEqual(len(cols), 9, f"Expected 9 tab-separated columns, got {cols}")
                current.append(cols)
        self.assertEqual(current, [])
        self.assertEqual(len(blocks), 2)

        # Block 1: 03/15/2026, balanced to 0.00, newlines/tabs sanitized
        b1 = blocks[0]
        self.assertEqual(b1[0][0], "TRNS")
        self.assertEqual(b1[1][0], "SPL")
        self.assertEqual(b1[0][3], "03/15/2026")
        self.assertEqual(sum(Decimal(row[6]) for row in b1), Decimal("0.00"))
        self.assertEqual(Decimal(b1[0][6]), Decimal("1250.50"))
        self.assertEqual(Decimal(b1[1][6]), Decimal("-1250.50"))
        self.assertNotIn("\n", b1[0][8])
        self.assertNotIn("\t", b1[0][8])

        # Block 2: 3-line split entry, 04/02/2026, balanced to 0.00
        b2 = blocks[1]
        self.assertEqual(len(b2), 3)
        self.assertEqual(b2[0][3], "04/02/2026")
        self.assertEqual(sum(Decimal(row[6]) for row in b2), Decimal("0.00"))

    def test_export_qbo_journal_csv_format_balance_and_formula_neutralization(self) -> None:
        csv_text = export_qbo_journal_csv(self.slug, tax_year=2026, data_dir=self.data_dir)
        rows = list(csv.DictReader(io.StringIO(csv_text)))

        self.assertEqual(
            list(rows[0].keys()),
            ["*JournalNo", "*JournalDate", "*AccountName", "*Debits", "*Credits", "Description", "Name"],
        )
        # 2 lines from Entry 1 + 3 lines from Entry 2 = 5 rows (Entry 3 + reversal excluded)
        self.assertEqual(len(rows), 5)
        self.assertNotIn("99.99", csv_text)

        # Verify formula-injection neutralization on +Deposit and @Service Revenue
        self.assertTrue(rows[0]["Description"].startswith("'+"))
        self.assertTrue(rows[1]["Description"].startswith("'@"))

        # Verify MM/DD/YYYY date & exact balanced debits == credits per *JournalNo
        by_jno: dict[str, list[dict[str, str]]] = {}
        for r in rows:
            by_jno.setdefault(r["*JournalNo"], []).append(r)
        self.assertEqual(len(by_jno), 2)
        for jno, jrows in by_jno.items():
            dr = sum(Decimal(r["*Debits"] or "0") for r in jrows)
            cr = sum(Decimal(r["*Credits"] or "0") for r in jrows)
            self.assertEqual(dr, cr, f"{jno} out of balance: {dr} != {cr}")
            self.assertGreater(dr, Decimal("0.00"))

    def test_packet_include_qb_export_flag_and_default_omission(self) -> None:
        # Default include_qb_export=False omits both QB files
        pkt_default = build_year_end_packet(self.slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt_default["output_path"], "r") as zf:
            names_default = set(zf.namelist())
        self.assertNotIn("11_QUICKBOOKS_DESKTOP.iif", names_default)
        self.assertNotIn("12_QBO_JOURNAL_BATCH.csv", names_default)

        # include_qb_export=True includes both QB files in zip & MANIFEST.json with valid SHA-256
        out_qb = self.data_dir / "with_qb_packet.zip"
        pkt_qb = build_year_end_packet(
            self.slug,
            tax_year=2026,
            output_path=out_qb,
            include_qb_export=True,
            data_dir=self.data_dir,
        )
        with zipfile.ZipFile(pkt_qb["output_path"], "r") as zf:
            names_qb = set(zf.namelist())
            self.assertIn("11_QUICKBOOKS_DESKTOP.iif", names_qb)
            self.assertIn("12_QBO_JOURNAL_BATCH.csv", names_qb)
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            manifest_by_name = {f["filename"]: f for f in manifest["files"]}
            for fname in ("11_QUICKBOOKS_DESKTOP.iif", "12_QBO_JOURNAL_BATCH.csv"):
                self.assertIn(fname, manifest_by_name)
                raw = zf.read(fname)
                self.assertEqual(
                    hashlib.sha256(raw).hexdigest(),
                    manifest_by_name[fname]["sha256"],
                )

    def test_non_calendar_fiscal_year_in_packet(self) -> None:
        fy_slug = "fy-may-apr"
        create_workspace(
            fy_slug,
            "FY May-Apr LLC",
            template="schedule-c-cash",
            tax_year=2026,
            fiscal_year_start="2025-05-01",
            fiscal_year_end="2026-04-30",
            data_dir=self.data_dir,
        )
        fy_db = resolve_workspace_paths(fy_slug, data_dir=self.data_dir).books_db
        post_entry(
            fy_db,
            entry_date="2025-06-15",
            fund_code="MAIN",
            description="FY2026 Q1 revenue",
            lines=[
                {"account_code": "1010", "debit": "1000.00"},
                {"account_code": "4010", "credit": "1000.00"},
            ],
        )
        pkt = build_year_end_packet(
            fy_slug,
            tax_year=2026,
            include_qb_export=True,
            data_dir=self.data_dir,
        )
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            pnl_md = zf.read("02_PROFIT_AND_LOSS.md").decode("utf-8")
            self.assertIn("2025-05-01 to 2026-04-30", pnl_md)
            self.assertIn("$1,000.00", pnl_md)
            iif = zf.read("11_QUICKBOOKS_DESKTOP.iif").decode("utf-8")
            self.assertIn("06/15/2025", iif)

    def test_cli_export_qb_and_packet_flag(self) -> None:
        # CLI stdout for iif
        buf_iif = io.StringIO()
        with redirect_stdout(buf_iif):
            cli_main(
                [
                    "smb",
                    "--data-dir",
                    str(self.data_dir),
                    "export-qb",
                    "--slug",
                    self.slug,
                    "--format",
                    "iif",
                    "--tax-year",
                    "2026",
                ]
            )
        self.assertIn("!TRNS\tTRNSID", buf_iif.getvalue())
        self.assertIn("ENDTRNS", buf_iif.getvalue())

        # CLI --out for qbo
        qbo_out = self.data_dir / "qbo_batch.csv"
        buf_qbo = io.StringIO()
        with redirect_stdout(buf_qbo):
            cli_main(
                [
                    "smb",
                    "--data-dir",
                    str(self.data_dir),
                    "export-qb",
                    "--slug",
                    self.slug,
                    "--format",
                    "qbo",
                    "--tax-year",
                    "2026",
                    "--out",
                    str(qbo_out),
                ]
            )
        payload = json.loads(buf_qbo.getvalue())
        self.assertEqual(payload["format"], "qbo")
        self.assertTrue(qbo_out.is_file())
        self.assertIn("*JournalNo,*JournalDate,*AccountName", qbo_out.read_text(encoding="utf-8"))

        # CLI smb packet --include-qb-export
        pkt_out = self.data_dir / "cli_qb_pkt.zip"
        buf_pkt = io.StringIO()
        with redirect_stdout(buf_pkt):
            cli_main(
                [
                    "smb",
                    "--data-dir",
                    str(self.data_dir),
                    "packet",
                    "--slug",
                    self.slug,
                    "--tax-year",
                    "2026",
                    "--include-qb-export",
                    "--out",
                    str(pkt_out),
                ]
            )
        with zipfile.ZipFile(pkt_out, "r") as zf:
            self.assertIn("11_QUICKBOOKS_DESKTOP.iif", zf.namelist())
            self.assertIn("12_QBO_JOURNAL_BATCH.csv", zf.namelist())


if __name__ == "__main__":
    unittest.main()
