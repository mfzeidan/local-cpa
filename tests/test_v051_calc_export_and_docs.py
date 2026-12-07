"""Regression tests for v0.5.1 Calculator, Export, Launcher, CLI & Benchmark Doc fixes."""
from __future__ import annotations

import csv
import importlib.util
import io
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from local_cpa.calc import calc_bond, eval_decimal_expr
from local_cpa.calc_extra import calc_qbi_199a
from local_cpa.ledger import add_account, post_entry
from local_cpa.qb_export import export_qbd_iif, export_qbo_journal_csv
from local_cpa.review import upsert_vendor
from local_cpa.workspaces import create_workspace, open_workspace_ledger, resolve_workspace_paths
from local_cpa.xlsx_export import render_workpapers_xlsx_bytes, str_cell


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCalcBondAndEvalDecimalExpr(unittest.TestCase):
    def test_calc_bond_rejects_contradicting_issue_price(self) -> None:
        # stated_rate < market_rate with issue_price > face_value
        with self.assertRaisesRegex(ValueError, "contradicts"):
            calc_bond(face=100000, stated_rate="5%", market_rate="8%", years=5, freq=2, period=1, issue_price=105000)

        # stated_rate > market_rate with issue_price < face_value
        with self.assertRaisesRegex(ValueError, "contradicts"):
            calc_bond(face=100000, stated_rate="8%", market_rate="6%", years=5, freq=2, period=1, issue_price=95000)

        # stated_rate == market_rate with issue_price != face_value
        with self.assertRaisesRegex(ValueError, "contradicts"):
            calc_bond(face=100000, stated_rate="6%", market_rate="6%", years=5, freq=2, period=1, issue_price=98000)
        with self.assertRaisesRegex(ValueError, "contradicts"):
            calc_bond(face=100000, stated_rate="6%", market_rate="6%", years=5, freq=2, period=1, issue_price=102000)

    def test_calc_bond_accepts_consistent_issue_price(self) -> None:
        res_disc = calc_bond(face=100000, stated_rate="6%", market_rate="8%", years=5, freq=2, period=1, issue_price=92000)
        self.assertTrue(res_disc["je_check"]["balanced"])
        self.assertEqual(res_disc["discount_or_premium"], "discount")

        res_prem = calc_bond(face=100000, stated_rate="8%", market_rate="6%", years=5, freq=2, period=1, issue_price=108000)
        self.assertTrue(res_prem["je_check"]["balanced"])
        self.assertEqual(res_prem["discount_or_premium"], "premium")

        res_par = calc_bond(face=100000, stated_rate="6%", market_rate="6%", years=5, freq=2, period=1, issue_price=100000)
        self.assertTrue(res_par["je_check"]["balanced"])
        self.assertEqual(res_par["discount_or_premium"], "par")

    def test_eval_decimal_expr_ast_depth_and_node_caps(self) -> None:
        # Deeply chained additions (1+1+... x1000) must raise ValueError, not RecursionError
        deep_chain = "+".join(["1"] * 1000)
        with self.assertRaises(ValueError):
            eval_decimal_expr(deep_chain)

        # Depth > 32
        deep_unary = "-" * 40 + "1"
        with self.assertRaisesRegex(ValueError, "depth"):
            eval_decimal_expr(deep_unary)

        # Node count > 256 (balanced expression with small depth, large node count)
        # 130 arguments in max(...) -> >256 AST nodes? Let's use 260 constants in max(...)
        wide_call = "max(" + ",".join(["1"] * 260) + ")"
        with self.assertRaisesRegex(ValueError, "nodes"):
            eval_decimal_expr(wide_call)

    def test_eval_decimal_expr_division_by_zero_raises_clean_value_error(self) -> None:
        for expr in ("100 / 0", "100 // 0", "100 % 0"):
            with self.assertRaisesRegex(ValueError, r"^Division by zero\.$"):
                eval_decimal_expr(expr)


class TestQbiObbba400FloorFixes(unittest.TestCase):
    def test_qbi_2026_all_ltcg_no_400_floor(self) -> None:
        res = calc_qbi_199a(
            qbi=5000,
            taxable_income_before_qbi=50000,
            net_capital_gain=50000,
            is_sstb=False,
            year=2026,
            status="single",
            active_material_participation=True,
        )
        self.assertEqual(res["qbi_deduction"], 0.0)
        self.assertFalse(res["obbba_400_minimum_applied"])

    def test_qbi_2026_sstb_one_dollar_below_ceiling_no_400_cliff(self) -> None:
        # TY2026 single: threshold=201,750, width=75,000, ceiling=276,750
        # $1 below ceiling: applicable_pct = 1/75000 -> r2(50000 * 1/75000) = $0.67 < $1,000
        res = calc_qbi_199a(
            qbi=50000,
            taxable_income_before_qbi=276749,
            w2_wages=100000,
            ubia=0,
            is_sstb=True,
            year=2026,
            status="single",
            active_material_participation=True,
        )
        self.assertEqual(res["regime"], "phase_in_sstb")
        self.assertFalse(res["obbba_400_minimum_applied"])
        self.assertLess(res["qbi_deduction"], 1.0)

    def test_qbi_2026_sstb_phase_in_eligible_when_applicable_qbi_ge_1000(self) -> None:
        # Halfway through phase-in: ti = 201750 + 37500 = 239250 -> applicable_pct = 0.5
        # qbi = 2500 -> r2(2500 * 0.5) = 1250 >= 1000 -> component < 400 -> $400 floor applies
        res = calc_qbi_199a(
            qbi=2500,
            taxable_income_before_qbi=239250,
            w2_wages=100000,
            ubia=0,
            is_sstb=True,
            year=2026,
            status="single",
            active_material_participation=True,
        )
        self.assertTrue(res["obbba_400_minimum_applied"])
        self.assertEqual(res["qbi_deduction"], 400.0)


class TestXlsxExportFixes(unittest.TestCase):
    def test_str_cell_neutralizes_newline_and_leading_whitespace_formulas(self) -> None:
        for payload in ("=1+1", "+1", "-1", "@SUM", "\tfoo", "\rfoo", "\nfoo", "  =SUM(A1)", " \t\n+CMD", " \r@evil"):
            cell = str_cell(payload)
            self.assertTrue(cell.value.startswith("'"), f"Failed to neutralize {payload!r}: got {cell.value!r}")

        # Normal text untouched
        self.assertEqual(str_cell("  Regular Label").value, "  Regular Label")
        self.assertEqual(str_cell("1099-NEC").value, "1099-NEC")

    def test_xlsx_1099_nec_tab_includes_form_column(self) -> None:
        ws_1099 = {
            "vendors": [
                {
                    "vendor_name": "Default NEC Vendor",
                    "tax_classification": "sole_prop",
                    "w9_status": "received",
                    "reportable_rail_cents": 250_000,
                    "excluded_card_or_tpso_cents": 0,
                    "requires_1099_nec": True,
                },
                {
                    "vendor_name": "Commercial Landlord LLC",
                    "tax_classification": "llc_partnership",
                    "w9_status": "received",
                    "reportable_rail_cents": 1_200_000,
                    "excluded_card_or_tpso_cents": 0,
                    "requires_1099_nec": True,
                    "form_type": "1099-MISC",
                },
            ],
            "unmapped_payees": [
                {
                    "payee": "Unmapped Contractor",
                    "reportable_rail_cents": 75_000,
                    "excluded_card_or_tpso_cents": 0,
                    "exceeds_threshold": False,
                }
            ],
            "summary": {
                "total_reportable_rail_cents": 1_525_000,
                "total_excluded_card_or_tpso_cents": 0,
            },
        }
        xlsx_bytes = render_workpapers_xlsx_bytes(
            ws={"slug": "test-1099", "display_name": "Test 1099 Co", "template": "schedule-c-cash"},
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
            xml_text = zf.read("xl/worksheets/sheet5.xml").decode("utf-8")
        root = ET.fromstring(xml_text)
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        rows = root.findall(".//s:sheetData/s:row", ns)

        def _row_texts(row_el):
            out = {}
            for c in row_el.findall("s:c", ns):
                col = "".join(ch for ch in c.attrib["r"] if ch.isalpha())
                t = c.find(".//s:t", ns)
                out[col] = t.text if t is not None else ""
            return out

        header = _row_texts(rows[0])
        self.assertEqual(header.get("G"), "Form")
        self.assertEqual(_row_texts(rows[1]).get("G"), "1099-NEC")
        self.assertEqual(_row_texts(rows[2]).get("G"), "1099-MISC")
        self.assertEqual(_row_texts(rows[3]).get("G"), "1099-NEC")


class TestQbExportFixes(unittest.TestCase):
    def test_qb_export_vendor_name_scoping_and_blank_unused_qbo_columns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            slug = "qb-v051-co"
            create_workspace(slug, "QB v051 Co", template="schedule-c-cash", tax_year=2026, data_dir=data_dir)
            books_db = resolve_workspace_paths(slug, data_dir=data_dir).books_db

            # Ensure AR (1100) and AP (2000) accounts exist
            add_account(books_db, "1100", "Accounts Receivable", "ASSET", "operating")
            add_account(books_db, "2000", "Accounts Payable", "LIABILITY", "operating")

            vendor = upsert_vendor(slug, name="Acme Vendor LLC", tax_classification="single_member_llc", data_dir=data_dir)
            vid = int(vendor["id"])

            # Entry 1: Expense (6180) vs Bank (1010)
            e1 = post_entry(
                books_db,
                entry_date="2026-02-01",
                fund_code="MAIN",
                description="Supplies paid by checking",
                lines=[
                    {"account_code": "6180", "debit": "150.00"},
                    {"account_code": "1010", "credit": "150.00"},
                ],
            )
            # Entry 2: Owner Draw (3200 Equity) vs Credit Card (2110 Liability)
            e2 = post_entry(
                books_db,
                entry_date="2026-02-02",
                fund_code="MAIN",
                description="Draw on card",
                lines=[
                    {"account_code": "3200", "debit": "75.00"},
                    {"account_code": "2110", "credit": "75.00"},
                ],
            )
            # Entry 3: AR (1100) vs Revenue (4010)
            e3 = post_entry(
                books_db,
                entry_date="2026-02-03",
                fund_code="MAIN",
                description="Invoice accrued",
                lines=[
                    {"account_code": "1100", "debit": "500.00"},
                    {"account_code": "4010", "credit": "500.00"},
                ],
            )
            # Entry 4: Expense (6180) vs AP (2000)
            e4 = post_entry(
                books_db,
                entry_date="2026-02-04",
                fund_code="MAIN",
                description="Vendor bill accrued",
                lines=[
                    {"account_code": "6180", "debit": "300.00"},
                    {"account_code": "2000", "credit": "300.00"},
                ],
            )

            # Link vendor to all 4 entries via entry_links
            con = open_workspace_ledger(slug, data_dir=data_dir)
            try:
                for eid in (e1["entry_id"], e2["entry_id"], e3["entry_id"], e4["entry_id"]):
                    con.execute(
                        "INSERT INTO entry_links(entry_id, vendor_id, created_at) VALUES (?, ?, ?)",
                        (int(eid), vid, "2026-02-05T00:00:00Z"),
                    )
                con.commit()
            finally:
                con.close()

            # Check .iif
            iif_text = export_qbd_iif(slug, tax_year=2026, data_dir=data_dir)
            iif_rows = [
                ln.split("\t")
                for ln in iif_text.strip().splitlines()[3:]
                if ln != "ENDTRNS"
            ]
            # (ACCNT, NAME) pairs
            iif_names = [(r[4], r[5]) for r in iif_rows]
            # Entry 1: Expense gets vendor, Bank gets ""
            self.assertEqual(iif_names[0][1], "Acme Vendor LLC")
            self.assertEqual(iif_names[1][1], "")
            # Entry 2: Equity gets "", Credit Card gets ""
            self.assertEqual(iif_names[2][1], "")
            self.assertEqual(iif_names[3][1], "")
            # Entry 3: AR gets vendor, Revenue gets vendor
            self.assertEqual(iif_names[4][1], "Acme Vendor LLC")
            self.assertEqual(iif_names[5][1], "Acme Vendor LLC")
            # Entry 4: Expense gets vendor, AP gets vendor
            self.assertEqual(iif_names[6][1], "Acme Vendor LLC")
            self.assertEqual(iif_names[7][1], "Acme Vendor LLC")

            # Check QBO CSV
            qbo_text = export_qbo_journal_csv(slug, tax_year=2026, data_dir=data_dir)
            qbo_rows = list(csv.DictReader(io.StringIO(qbo_text)))
            self.assertEqual(len(qbo_rows), 8)

            # Unused Debits / Credits must be "" (never "0.00")
            for row in qbo_rows:
                self.assertNotEqual(row["*Debits"], "0.00")
                self.assertNotEqual(row["*Credits"], "0.00")
                self.assertTrue(
                    (row["*Debits"] != "" and row["*Credits"] == "")
                    or (row["*Debits"] == "" and row["*Credits"] != ""),
                    f"Expected exactly one of Debits/Credits populated: {row}",
                )

            # Same NAME scoping in QBO CSV
            self.assertEqual(qbo_rows[0]["Name"], "Acme Vendor LLC")  # Expense
            self.assertEqual(qbo_rows[1]["Name"], "")                 # Bank
            self.assertEqual(qbo_rows[2]["Name"], "")                 # Equity
            self.assertEqual(qbo_rows[3]["Name"], "")                 # Credit Card
            self.assertEqual(qbo_rows[4]["Name"], "Acme Vendor LLC")  # AR
            self.assertEqual(qbo_rows[5]["Name"], "Acme Vendor LLC")  # Revenue
            self.assertEqual(qbo_rows[6]["Name"], "Acme Vendor LLC")  # Expense
            self.assertEqual(qbo_rows[7]["Name"], "Acme Vendor LLC")  # AP


class TestLauncherCliMcpBenchAndDocs(unittest.TestCase):
    def test_desktop_launcher_port_not_in_global_value_flags(self) -> None:
        mod = _load_module("desktop_launcher_v051", REPO_ROOT / "packaging" / "desktop_launcher.py")
        self.assertNotIn("--port", mod._GLOBAL_VALUE_FLAGS)
        self.assertIn("--data-dir", mod._GLOBAL_VALUE_FLAGS)
        # LocalCPA --port 9000 web must NOT misroute to cli_main
        self.assertNotEqual(mod._first_positional_arg(["--port", "9000", "web"]), "web")
        with mock.patch("local_cpa.cli.main") as mock_cli, mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                # Desktop parser rejects extra positional 'web' instead of misrouting to cli_main
                mod.main(["--port", "9000", "web"])
            mock_cli.assert_not_called()

    def test_cli_and_mcp_server_tool_counts_45_25_70(self) -> None:
        cli_src = (REPO_ROOT / "src" / "local_cpa" / "cli.py").read_text(encoding="utf-8")
        mcp_src = (REPO_ROOT / "src" / "local_cpa" / "mcp_server.py").read_text(encoding="utf-8")

        self.assertIn("45 core tools", cli_src)
        self.assertIn("default 45", cli_src)
        self.assertIn("25 zero-screen SMB tools", cli_src)
        self.assertIn("all 70", cli_src)
        self.assertNotIn("38 core tools", cli_src)
        self.assertNotIn("default 38", cli_src)
        self.assertNotIn("22 zero-screen SMB tools", cli_src)
        self.assertNotIn("all 60", cli_src)

        self.assertIn("45 core deterministic tools", mcp_src)
        self.assertIn("25 opt-in Zero-Screen SMB Agent tools", mcp_src)
        self.assertIn("45 core tools", mcp_src)
        self.assertIn("default 45 tools", mcp_src)
        self.assertIn("25 zero-screen SMB tools", mcp_src)
        self.assertIn("all 70", mcp_src)
        self.assertNotIn("17 dedicated typed", mcp_src)
        self.assertNotIn("38 core tools", mcp_src)
        self.assertNotIn("default 38 tools", mcp_src)
        self.assertNotIn("22 zero-screen SMB tools", mcp_src)
        self.assertNotIn("all 60", mcp_src)

    def test_smb_ab_bench_discloses_q1_q3_stripe_gross_up_splits(self) -> None:
        bench = _load_module("smb_ab_bench_v051", REPO_ROOT / "benchmarks" / "smb_ab_bench.py")
        with tempfile.TemporaryDirectory() as td:
            _, naked_ctx, cases = bench.build_benchmark_cases(Path(td))
        self.assertEqual(len(cases), 12)
        self.assertIn("POSTED SPLIT / GROSS-UP TRANSACTIONS", naked_ctx)
        for q in ("ST-2026Q1", "ST-2026Q2", "ST-2026Q3"):
            self.assertIn(q, naked_ctx)
        self.assertIn("$1,942.00", naked_ctx)
        self.assertIn("$2,000.00", naked_ctx)
        self.assertIn("-$58.00", naked_ctx)

    def test_readme_dataset_speedup_and_footnote_sync(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("2.1×–3.5×", readme)
        self.assertIn("1.4×–9.2×", readme)
        self.assertIn("147 rows across 8 quarterly CSVs", readme)
        self.assertIn("257-row / 24-monthly-statement", readme)
        self.assertIn("3b5f0c1", readme)
        self.assertIn("0c50916", readme)
        self.assertIn("v0.5.1", readme)


if __name__ == "__main__":
    unittest.main()
