"""Tests for LocalCPA v0.5.0 M1: Entity Templates & Tax-Line Lead Sheets (1120-S, 1065, Schedule E)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path

from local_cpa.ledger import open_ledger, post_entry, verify_chain
from local_cpa.packet import build_year_end_packet
from local_cpa.reports import (
    entity_lead_sheet,
    form_1065_lead_sheet,
    form_1120s_lead_sheet,
    schedule_e_lead_sheet,
)
from local_cpa.web import create_server
from local_cpa.workspaces import create_workspace, resolve_workspace_paths


class TestEntityTemplatesAndLeadSheets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_s_corp_1120s_template_lead_sheet_and_packet(self) -> None:
        ws = create_workspace(
            "acme-scorp-2026",
            "Acme Consulting Inc.",
            template="s-corp-1120s",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.assertEqual(ws["template"], "s-corp-1120s")
        self.assertEqual(ws["entity_type"], "s_corp")
        db_path = resolve_workspace_paths("acme-scorp-2026", data_dir=self.data_dir).books_db

        # Gross receipts $200,000, Officer comp $80,000, Meals $1,000 (50% = $500),
        # Penalties $300 (0% deductible), Shareholder distribution $25,000 (Balance Sheet only)
        post_entry(
            db_path,
            entry_date="2026-03-15",
            fund_code="MAIN",
            description="Client retainers",
            lines=[
                {"account_code": "1010", "debit": "200000.00"},
                {"account_code": "4010", "credit": "200000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-06-30",
            fund_code="MAIN",
            description="Officer payroll",
            lines=[
                {"account_code": "6070", "debit": "80000.00"},
                {"account_code": "1010", "credit": "80000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-07-10",
            fund_code="MAIN",
            description="Client meals",
            lines=[
                {"account_code": "6197", "debit": "1000.00"},
                {"account_code": "1010", "credit": "1000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-08-01",
            fund_code="MAIN",
            description="State late filing penalty",
            lines=[
                {"account_code": "6990", "debit": "300.00"},
                {"account_code": "1010", "credit": "300.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-09-15",
            fund_code="MAIN",
            description="Shareholder distribution",
            lines=[
                {"account_code": "3200", "debit": "25000.00"},
                {"account_code": "1010", "credit": "25000.00"},
            ],
        )

        self.assertTrue(verify_chain(db_path)["valid"])

        lead = entity_lead_sheet("acme-scorp-2026", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(lead["template"], "s-corp-1120s")
        self.assertEqual(lead["line_1a_gross_receipts_cents"], 200000_00)
        self.assertEqual(lead["line_7_officer_comp_cents"], 80000_00)
        # Tax deductions: 80,000 + 500 (50% meals) = 80,500; Penalties $300 disallowed; Distributions excluded
        self.assertEqual(lead["line_20_total_deductions_cents"], 80500_00)
        self.assertEqual(lead["line_21_ordinary_income_cents"], 119500_00)

        bridge = lead["book_to_tax_bridge"]
        # Book net income: 200,000 - 80,000 - 1,000 - 300 = 118,700
        self.assertEqual(bridge["book_net_income_cents"], 118700_00)
        self.assertEqual(bridge["meals_50pct_disallowed_cents"], 500_00)
        self.assertEqual(bridge["nondeductible_penalties_cents"], 300_00)
        self.assertTrue(bridge["reconciles"])

        memo = lead["shareholder_equity_memo"]
        self.assertEqual(memo["shareholder_distributions_cents"], 25000_00)
        self.assertFalse(memo["reasonable_compensation_review_flag"])

        # Year-end packet contains Form 1120-S lead sheet files
        pkt = build_year_end_packet("acme-scorp-2026", tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            names = set(zf.namelist())
            self.assertIn("01_FORM_1120S_LEAD_SHEET.md", names)
            self.assertIn("01_FORM_1120S_LEAD_SHEET.csv", names)
            cover = zf.read("00_COVER_AND_INTEGRITY.md").decode("utf-8")
            self.assertIn("Form 1120-S", cover)
            self.assertIn("Compensation of Officers", cover)

    def test_partnership_1065_template_lead_sheet_and_packet(self) -> None:
        ws = create_workspace(
            "harbor-partners-2026",
            "Harbor Advisory LLP",
            template="partnership-1065",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.assertEqual(ws["template"], "partnership-1065")
        self.assertEqual(ws["entity_type"], "partnership")
        db_path = resolve_workspace_paths("harbor-partners-2026", data_dir=self.data_dir).books_db

        post_entry(
            db_path,
            entry_date="2026-04-01",
            fund_code="MAIN",
            description="Advisory revenue",
            lines=[
                {"account_code": "1010", "debit": "150000.00"},
                {"account_code": "4010", "credit": "150000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-05-01",
            fund_code="MAIN",
            description="Guaranteed payment to managing partner",
            lines=[
                {"account_code": "6100", "debit": "36000.00"},
                {"account_code": "1010", "credit": "36000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-06-01",
            fund_code="MAIN",
            description="Partner client dinner",
            lines=[
                {"account_code": "6208", "debit": "600.00"},
                {"account_code": "1010", "credit": "600.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-07-01",
            fund_code="MAIN",
            description="Partner capital distribution",
            lines=[
                {"account_code": "3200", "debit": "15000.00"},
                {"account_code": "1010", "credit": "15000.00"},
            ],
        )

        lead = form_1065_lead_sheet("harbor-partners-2026", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(lead["line_10_guaranteed_payments_cents"], 36000_00)
        # Tax deductions: 36,000 + 300 (50% of 600) = 36,300 -> Ordinary income = 113,700
        self.assertEqual(lead["line_21_total_deductions_cents"], 36300_00)
        self.assertEqual(lead["line_22_ordinary_income_cents"], 113700_00)
        self.assertTrue(lead["book_to_tax_bridge"]["reconciles"])
        self.assertEqual(lead["partner_capital_memo"]["partner_distributions_cents"], 15000_00)
        self.assertEqual(lead["partner_capital_memo"]["guaranteed_payments_cents"], 36000_00)

        pkt = build_year_end_packet("harbor-partners-2026", tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            names = set(zf.namelist())
            self.assertIn("01_FORM_1065_LEAD_SHEET.md", names)
            self.assertIn("01_FORM_1065_LEAD_SHEET.csv", names)

    def test_schedule_e_rental_multi_property_lead_sheet_and_packet(self) -> None:
        ws = create_workspace(
            "oak-rentals-2026",
            "Oak Street Rentals",
            template="schedule-e-rental",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.assertEqual(ws["template"], "schedule-e-rental")
        self.assertEqual(ws["entity_type"], "schedule_e")
        db_path = resolve_workspace_paths("oak-rentals-2026", data_dir=self.data_dir).books_db

        # Add a second rental property fund PROP_B
        con = open_ledger(db_path)
        try:
            con.execute(
                "INSERT INTO funds(code, name, fund_type, basis) VALUES ('PROP_B', 'Rental Property B - Duplex', 'commercial', 'cash')"
            )
        finally:
            con.close()

        # Property A: $24,000 rent, $4,000 depreciation, $2,000 repairs -> $18,000 net
        post_entry(
            db_path,
            entry_date="2026-02-01",
            fund_code="PROP_A",
            description="Prop A rent",
            lines=[
                {"account_code": "1010", "debit": "24000.00"},
                {"account_code": "4010", "credit": "24000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-12-31",
            fund_code="PROP_A",
            description="Prop A annual depreciation",
            lines=[
                {"account_code": "6180", "debit": "4000.00"},
                {"account_code": "1510", "credit": "4000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-05-10",
            fund_code="PROP_A",
            description="Prop A plumbing repair",
            lines=[
                {"account_code": "6140", "debit": "2000.00"},
                {"account_code": "1010", "credit": "2000.00"},
            ],
        )

        # Property B: $18,000 rent, $3,000 depreciation -> $15,000 net
        post_entry(
            db_path,
            entry_date="2026-03-01",
            fund_code="PROP_B",
            description="Prop B rent",
            lines=[
                {"account_code": "1010", "debit": "18000.00"},
                {"account_code": "4010", "credit": "18000.00"},
            ],
        )
        post_entry(
            db_path,
            entry_date="2026-12-31",
            fund_code="PROP_B",
            description="Prop B annual depreciation",
            lines=[
                {"account_code": "6180", "debit": "3000.00"},
                {"account_code": "1510", "credit": "3000.00"},
            ],
        )

        lead = schedule_e_lead_sheet("oak-rentals-2026", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(lead["property_count"], 2)
        self.assertEqual(lead["line_3_rents_received_cents"], 42000_00)
        self.assertEqual(lead["line_18_depreciation_cents"], 7000_00)
        self.assertEqual(lead["line_20_total_expenses_cents"], 9000_00)
        self.assertEqual(lead["line_21_net_rental_income_cents"], 33000_00)
        self.assertTrue(lead["book_to_tax_bridge"]["reconciles"])

        props = {p["fund_code"]: p for p in lead["properties"]}
        self.assertEqual(props["PROP_A"]["line_21_net_rental_income_cents"], 18000_00)
        self.assertEqual(props["PROP_B"]["line_21_net_rental_income_cents"], 15000_00)

        pkt = build_year_end_packet("oak-rentals-2026", tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            names = set(zf.namelist())
            self.assertIn("01_SCHEDULE_E_LEAD_SHEET.md", names)
            md = zf.read("01_SCHEDULE_E_LEAD_SHEET.md").decode("utf-8")
            self.assertIn("PROP_A", md)
            self.assertIn("PROP_B", md)

    def test_cli_and_web_lead_sheet_endpoints(self) -> None:
        env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        p1 = subprocess.run(
            [
                sys.executable,
                "-m",
                "local_cpa",
                "smb",
                "--data-dir",
                str(self.data_dir),
                "init-client",
                "--slug",
                "cli-scorp-2026",
                "--name",
                "CLI S-Corp LLC",
                "--template",
                "s-corp-1120s",
                "--tax-year",
                "2026",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        created = json.loads(p1.stdout)
        self.assertEqual(created["template"], "s-corp-1120s")

        p2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "local_cpa",
                "smb",
                "--data-dir",
                str(self.data_dir),
                "lead-sheet",
                "--slug",
                "cli-scorp-2026",
                "--tax-year",
                "2026",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        cli_lead = json.loads(p2.stdout)
        self.assertEqual(cli_lead["template"], "s-corp-1120s")
        self.assertTrue(cli_lead["book_to_tax_bridge"]["reconciles"])

        # HTTP endpoint check
        srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
        import threading

        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            token = srv.session_token
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/smb/reports/lead-sheet?slug=cli-scorp-2026&tax_year=2026",
                headers={"X-LocalCPA-Token": token},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["template"], "s-corp-1120s")
            self.assertIn("Form 1120-S", data["form"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
