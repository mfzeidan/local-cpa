"""
Regression tests for Fix Wave D:
- S-Corp dual-employer FICA (IRC § 3111(a) vs § 6413(c)), Solo 401(k) § 415(c)(1)(B) cap, and sweep step cap
- TY2026 OBBBA $400 QBI floor excluded on above-ceiling disallowed SSTB
- calc_bond balanced JE on explicit contradicting issue_price, eval_decimal_expr overflow guard, and <= 1200 period caps
- xlsx_export 1099_NEC unmapped_payees + cached/SUM total agreement + workbook.xml quote escaping
- qb_export >500-entry SQL IN chunking + .iif double-quote escaping
- classifier.resolve_local_llm_target recognizing status == "online"
- app.js loadReviewTab + Agent View GL drill-down dataset/argument matching
- packaging/desktop_launcher.py global-flag pass-through and accurate CLI subcommand list
"""
from __future__ import annotations

import importlib.util
import io
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from local_cpa.calc import calc_bond, calc_depreciation, calc_lease, eval_decimal_expr
from local_cpa.calc_extra import calc_qbi_199a
from local_cpa.classifier import resolve_local_llm_target
from local_cpa.ledger import post_entry
from local_cpa.qb_export import _iif_safe_cell, export_qbd_iif, export_qbo_journal_csv
from local_cpa.tax_planning import SS_WAGE_BASE, _eval_scorp_salary, calc_scorp_comp
from local_cpa.workspaces import create_workspace, resolve_workspace_paths
from local_cpa.xlsx_export import build_xlsx_bytes, render_workpapers_xlsx_bytes, str_cell


REPO_ROOT = Path(__file__).resolve().parents[1]


class TestSCorpPayrollAnd401kFixes(unittest.TestCase):
    def test_dual_employer_oasdi_employer_pays_full_cap_employee_uses_remaining(self) -> None:
        year = 2026
        ss_cap = SS_WAGE_BASE[year]
        # Employee already maxed out OASDI at another employer (other_w2_ss == ss_cap)
        ev = _eval_scorp_salary(
            Decimal("100000.00"),
            profit=Decimal("250000.00"),
            year=year,
            status="single",
            is_sstb=False,
            other_taxable_income=ss_cap,
            other_w2_ss=ss_cap,
            other_w2_med=ss_cap,
            health_premiums=Decimal("0.00"),
            want_solo_401k=False,
            owner_age=40,
            ubia=Decimal("0.00"),
            other_employee_w2=Decimal("0.00"),
            itemized_other=Decimal("0.00"),
            salt_paid=Decimal("0.00"),
            include_futa=False,
        )
        # Employer (separate EIN) still owes 6.2% OASDI + 1.45% Medicare = 7.65% = $7,650.00
        self.assertAlmostEqual(ev["employer_payroll_tax"], 7650.00, places=2)
        # Employee owes $0 OASDI (refunded via § 6413(c)), 1.45% Medicare = $1,450,
        # plus 0.9% Addl Medicare on portion above $200k ($184,500 + $100,000 - $200,000 = $84,500 * 0.009 = $760.50)
        expected_addl_med = round(float(max(Decimal("0"), ss_cap + Decimal("100000") - Decimal("200000")) * Decimal("0.009")), 2)
        self.assertAlmostEqual(ev["employee_payroll_tax"], round(1450.00 + expected_addl_med, 2), places=2)
        self.assertGreater(ev["employer_payroll_tax"], ev["employee_payroll_tax"])

    def test_solo_401k_sec_415c_100pct_compensation_cap(self) -> None:
        # Under-50 owner with low W-2 salary ($20,000 < $24,500 elective deferral cap)
        ev_young = _eval_scorp_salary(
            Decimal("20000.00"),
            profit=Decimal("150000.00"),
            year=2026,
            status="single",
            is_sstb=False,
            other_taxable_income=Decimal("0.00"),
            other_w2_ss=Decimal("0.00"),
            other_w2_med=Decimal("0.00"),
            health_premiums=Decimal("0.00"),
            want_solo_401k=True,
            owner_age=40,
            ubia=Decimal("0.00"),
            other_employee_w2=Decimal("0.00"),
            itemized_other=Decimal("0.00"),
            salt_paid=Decimal("0.00"),
            include_futa=True,
        )
        self.assertLessEqual(ev_young["solo_401k_total"], 20000.00)
        self.assertEqual(ev_young["solo_401k_employee_deferral"], 20000.00)
        self.assertEqual(ev_young["solo_401k_employer_contribution"], 0.00)

        # Age-55 owner with $28,000 W-2 salary (base $24,500 + catch-up $3,500 = $28,000 -> er_ps must be $0)
        ev_catchup = _eval_scorp_salary(
            Decimal("28000.00"),
            profit=Decimal("150000.00"),
            year=2026,
            status="single",
            is_sstb=False,
            other_taxable_income=Decimal("0.00"),
            other_w2_ss=Decimal("0.00"),
            other_w2_med=Decimal("0.00"),
            health_premiums=Decimal("0.00"),
            want_solo_401k=True,
            owner_age=55,
            ubia=Decimal("0.00"),
            other_employee_w2=Decimal("0.00"),
            itemized_other=Decimal("0.00"),
            salt_paid=Decimal("0.00"),
            include_futa=True,
        )
        self.assertLessEqual(ev_catchup["solo_401k_total"], 28000.00)
        self.assertEqual(ev_catchup["solo_401k_employer_contribution"], 0.00)

    def test_scorp_comp_large_profit_sweep_capped(self) -> None:
        res = calc_scorp_comp(
            net_business_profit_before_salary=50_000_000,
            reasonable_comp_floor=200_000,
            year=2026,
            status="single",
            is_sstb=False,
        )
        self.assertIn("optimal_scorp", res)
        self.assertGreaterEqual(res["optimal_scorp"]["salary"], 200_000.0)


class TestQBIAndCalculatorFixes(unittest.TestCase):
    def test_qbi_2026_above_ceiling_sstb_no_obbba_400_floor(self) -> None:
        res = calc_qbi_199a(
            qbi=50000,
            taxable_income_before_qbi=400000,
            w2_wages=100000,
            ubia=0,
            is_sstb=True,
            year=2026,
            status="single",
            active_material_participation=True,
        )
        self.assertEqual(res["regime"], "above_ceiling_sstb_disallowed")
        self.assertFalse(res["obbba_400_minimum_applied"])
        self.assertEqual(res["qbi_deduction"], 0.0)

    def test_calc_bond_contradicting_issue_price_always_balanced(self) -> None:
        cases = [
            # Explicit discount issue_price < face even though stated_rate > market_rate
            dict(face=100000, stated_rate="8%", market_rate="6%", years=5, freq=2, period=1, issue_price=95000),
            dict(face=100000, stated_rate="8%", market_rate="6%", years=5, freq=2, period=10, issue_price=95000),
            # Explicit premium issue_price > face even though stated_rate < market_rate
            dict(face=100000, stated_rate="5%", market_rate="8%", years=5, freq=2, period=1, issue_price=105000),
            dict(face=100000, stated_rate="5%", market_rate="8%", years=5, freq=2, period=10, issue_price=105000),
            # Explicit par issue_price == face with stated_rate != market_rate
            dict(face=100000, stated_rate="6%", market_rate="8%", years=5, freq=2, period=1, issue_price=100000),
        ]
        for kwargs in cases:
            res = calc_bond(**kwargs)
            self.assertTrue(res["je_check"]["balanced"], f"Unbalanced JE for {kwargs}: {res['je_check']}")
            self.assertEqual(res["je_check"]["difference"], 0.0)

    def test_eval_decimal_expr_overflow_raises_clean_value_error(self) -> None:
        with self.assertRaises(ValueError):
            eval_decimal_expr("10**500 * 10**500")

    def test_calculator_period_upper_caps(self) -> None:
        with self.assertRaises(ValueError):
            calc_bond(face=100000, stated_rate="6%", market_rate="6%", years=700, freq=2, period=1)
        with self.assertRaises(ValueError):
            calc_lease(pmt=1000, years=1201, rate="5%")
        with self.assertRaises(ValueError):
            calc_depreciation(cost=10000, salvage=0, useful_life=1201, method="straight_line", year=1)


class TestXlsxAndQbExportFixes(unittest.TestCase):
    def test_xlsx_1099_nec_includes_unmapped_payees_and_cached_matches_sum(self) -> None:
        ws_1099 = {
            "vendors": [
                {
                    "vendor_name": "Alpha Design LLC",
                    "tax_classification": "llc_disregarded",
                    "w9_status": "received",
                    "reportable_rail_cents": 150_000,
                    "excluded_card_or_tpso_cents": 25_000,
                    "requires_1099_nec": True,
                }
            ],
            "unmapped_payees": [
                {
                    "payee": "Mystery Contractor",
                    "reportable_rail_cents": 90_000,
                    "excluded_card_or_tpso_cents": 10_000,
                    "exceeds_threshold": True,
                }
            ],
            "summary": {
                "total_reportable_rail_cents": 240_000,
                "total_excluded_card_or_tpso_cents": 35_000,
            },
        }
        xlsx_bytes = render_workpapers_xlsx_bytes(
            ws={"slug": "test-co", "display_name": "Test Co", "template": "schedule-c-cash"},
            tax_year=2026,
            chain={"valid": True, "head_hash": "abc123"},
            readiness_verdict="READY",
            readiness_reasons=[],
            lead={"form": "Schedule C", "lines": [], "book_to_tax_bridge": {}},
            pnl={"income": [], "cogs": [], "operating_expenses": [], "nondeductible_expenses": []},
            bs={"assets": [], "liabilities": [], "equity": []},
            cf={},
            ws_1099=ws_1099,
            reconciliations=[],
        )
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            # Sheet 5 is 1099_NEC
            xml_text = zf.read("xl/worksheets/sheet5.xml").decode("utf-8")
        root = ET.fromstring(xml_text)
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        self.assertIn("Mystery Contractor", xml_text)

        # Sum rendered numeric cells in column D and E before the total row, and compare to cached <v>
        rows = root.findall(".//s:sheetData/s:row", ns)
        # Row 1 = header, Row 2 = Alpha Design LLC, Row 3 = Mystery Contractor, Row 4 = Total
        self.assertEqual(len(rows), 4)
        col_d_sum = Decimal("0.00")
        col_e_sum = Decimal("0.00")
        for row in rows[1:-1]:
            for cell in row.findall("s:c", ns):
                ref = cell.attrib["r"]
                v_el = cell.find("s:v", ns)
                if ref.startswith("D") and v_el is not None:
                    col_d_sum += Decimal(v_el.text or "0")
                elif ref.startswith("E") and v_el is not None:
                    col_e_sum += Decimal(v_el.text or "0")

        tot_row = rows[-1]
        cached_d = None
        cached_e = None
        for cell in tot_row.findall("s:c", ns):
            ref = cell.attrib["r"]
            v_el = cell.find("s:v", ns)
            if ref.startswith("D") and v_el is not None:
                cached_d = Decimal(v_el.text or "0")
            elif ref.startswith("E") and v_el is not None:
                cached_e = Decimal(v_el.text or "0")

        self.assertEqual(col_d_sum, Decimal("2400.00"))
        self.assertEqual(cached_d, col_d_sum)
        self.assertEqual(col_e_sum, Decimal("350.00"))
        self.assertEqual(cached_e, col_e_sum)

    def test_xlsx_workbook_xml_escapes_double_quotes_in_sheet_name(self) -> None:
        xlsx_bytes = build_xlsx_bytes(
            [('Q1 "Draft" Sheet', [[str_cell("Hello")]], [20])],
        )
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
        self.assertIn("&quot;", wb_xml)
        root = ET.fromstring(wb_xml)
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        sheet_el = root.find(".//s:sheet", ns)
        self.assertIsNotNone(sheet_el)
        self.assertEqual(sheet_el.attrib["name"], 'Q1 "Draft" Sheet')

    def test_qb_export_chunks_over_500_entries_and_escapes_iif_quotes(self) -> None:
        self.assertEqual(_iif_safe_cell('Acme "Pro" Supplies'), '"Acme ""Pro"" Supplies"')
        self.assertEqual(_iif_safe_cell("Plain Vendor"), "Plain Vendor")

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            slug = "big-ledger-co"
            create_workspace(slug, "Big Ledger Co", template="schedule-c-cash", tax_year=2026, data_dir=data_dir)
            books_db = resolve_workspace_paths(slug, data_dir=data_dir).books_db
            for idx in range(525):
                post_entry(
                    books_db,
                    entry_date="2026-03-15",
                    fund_code="MAIN",
                    description=f'Entry "Q" #{idx}',
                    lines=[
                        {"account_code": "6202", "debit": "1.00"},
                        {"account_code": "1010", "credit": "1.00"},
                    ],
                )
            iif_text = export_qbd_iif(slug, tax_year=2026, data_dir=data_dir)
            endtrns_lines = [ln for ln in iif_text.splitlines() if ln == "ENDTRNS"]
            self.assertEqual(len(endtrns_lines), 525)
            self.assertIn('"Entry ""Q"" #0"', iif_text)

            qbo_csv = export_qbo_journal_csv(slug, tax_year=2026, data_dir=data_dir)
            # 1 header + 525 * 2 lines = 1051 lines
            self.assertEqual(len(qbo_csv.splitlines()), 1051)


class TestClassifierUiAndLauncherFixes(unittest.TestCase):
    def test_resolve_local_llm_target_picks_status_online(self) -> None:
        fake_endpoints = [
            {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "status": "offline", "models": []},
            {"provider": "llama.cpp", "base_url": "http://127.0.0.1:8080/v1", "status": "online", "models": ["qwen3:8b"]},
        ]
        with mock.patch("local_cpa.setup_wizard.detect_local_llm_endpoints", return_value=fake_endpoints):
            url, model = resolve_local_llm_target()
        self.assertEqual(url, "http://127.0.0.1:8080/v1")
        self.assertEqual(model, "qwen3:8b")

    def test_app_js_review_tab_and_agent_drilldown(self) -> None:
        app_js = (REPO_ROOT / "src" / "local_cpa" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("loadReviewQueue", app_js)
        self.assertIn("await loadReviewTab();", app_js)
        self.assertIn('tr[data-drill-acct], tr[data-drill-tax-line]', app_js)
        self.assertIn("accountCode: row.dataset.drillAcct || null", app_js)
        self.assertIn("taxLine: row.dataset.drillTaxLine || null", app_js)

    def test_desktop_launcher_cli_passthrough_with_global_flags(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "desktop_launcher", REPO_ROOT / "packaging" / "desktop_launcher.py"
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Nonexistent subcommands removed
        for removed in ("intake", "chat", "eval", "serve", "demo"):
            self.assertNotIn(removed, mod._CLI_SUBCOMMANDS)
        # Real subcommands present
        for real in ("mcp", "smb", "ledger", "setup", "doctor", "prompt", "web", "calc", "audit", "rag"):
            self.assertIn(real, mod._CLI_SUBCOMMANDS)

        # Global --data-dir before subcommand dispatches to cli.main
        with mock.patch("local_cpa.cli.main", return_value=None) as mock_cli:
            rc = mod.main(["--data-dir", "/tmp/localcpa-test", "smb", "list"])
        self.assertEqual(rc, 0)
        mock_cli.assert_called_once_with(["--data-dir", "/tmp/localcpa-test", "smb", "list"])

        with mock.patch("local_cpa.cli.main", return_value=None) as mock_cli2:
            rc2 = mod.main(["--data-dir=/tmp/localcpa-test", "doctor"])
        self.assertEqual(rc2, 0)
        mock_cli2.assert_called_once_with(["--data-dir=/tmp/localcpa-test", "doctor"])


if __name__ == "__main__":
    unittest.main()
