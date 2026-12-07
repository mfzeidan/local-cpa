"""
Red-Team Review B (Accounting, Math & XLSX) + A2 (CSV Formula Injection) regression tests.

Covers:
  - A2: CSV formula injection neutralization on `source_citation` in `05_GENERAL_LEDGER.csv`
  - B1: `Balance_Sheet` XLSX tab reads `posted_equity` & `prior_years_retained_earnings_cents`
  - B2: `PnL_Book_vs_Tax` XLSX tab avoids double-negating `CONTRA_REVENUE`
  - B3: `Recon_CashFlow` XLSX tab reads `net_cash_*_cents` & emits live formulas for Adj Closing & Variance
  - B4: Credit-card DIT/OC sign convention (`closing - dit + oc`) across reconcile, packet, and XLSX
  - B5: `roll_forward_workspace` preserves `tax_profile`, `ext_meta` policies, and `account_tax_map` overrides
  - B6: `estimate_1040_es_safe_harbor` reads `tax_line` (entity W-2 wages) and `shareholder_equity_memo`
  - B7: `export_workpapers_xlsx` clamps `effective_1099_year` (TY2027) and scopes reconciliations to fiscal period
  - B8: Leap-day fiscal year shift (Mar 1 - Feb 28/29) & atomic roll-forward cleanup on step-4 failure
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

from local_cpa.ledger import post_entry
from local_cpa.packet import build_year_end_packet, get_close_readiness
from local_cpa.reconcile import (
    adjusted_statement_closing_cents,
    compute_reconciliation,
    finalize_reconciliation,
    list_reconciliations,
)
from local_cpa.reports import (
    balance_sheet,
    cash_flow_direct,
    estimate_1040_es_safe_harbor,
    profit_and_loss,
)
from local_cpa.roll_forward import roll_forward_workspace
from local_cpa.smb_intake import import_bank_csv
from local_cpa.review import approve_transactions, post_ready_transactions
from local_cpa.workspaces import (
    _shift_iso_date_years,
    add_bank_account,
    create_workspace,
    get_workspace,
    get_workspace_fiscal_period,
    list_workspaces,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)
from local_cpa.xlsx_export import export_workpapers_xlsx, render_workpapers_xlsx_bytes

_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _read_xlsx_sheets(xlsx_bytes: bytes) -> dict[str, ET.Element]:
    """Parse an `.xlsx` archive into `{sheet_name: worksheet_xml_root}`."""
    out: dict[str, ET.Element] = {}
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rid_to_target = {
            rel.attrib["Id"]: rel.attrib["Target"]
            for rel in rels_root
            if "Id" in rel.attrib and "Target" in rel.attrib
        }
        r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
        for sh in wb_root.findall(".//s:sheet", _NS):
            name = sh.attrib["name"]
            rid = sh.attrib[f"{r_ns}id"]
            target = rid_to_target[rid]
            arc = target if target.startswith("xl/") else f"xl/{target}"
            out[name] = ET.fromstring(zf.read(arc))
    return out


def _sheet_cells(ws_root: ET.Element) -> dict[str, dict[str, str]]:
    """Return `{cell_ref: {'text': ..., 'v': ..., 'f': ...}}` for a worksheet XML root."""
    cells: dict[str, dict[str, str]] = {}
    for c in ws_root.findall(".//s:c", _NS):
        ref = c.attrib["r"]
        info: dict[str, str] = {}
        t_el = c.find("s:is/s:t", _NS)
        if t_el is not None and t_el.text is not None:
            info["text"] = t_el.text
        v_el = c.find("s:v", _NS)
        if v_el is not None and v_el.text is not None:
            info["v"] = v_el.text
        f_el = c.find("s:f", _NS)
        if f_el is not None and f_el.text is not None:
            info["f"] = f_el.text
        cells[ref] = info
    return cells


class TestRedTeamAccountingFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---------------- A2: CSV formula injection on source_citation ----------------

    def test_a2_gl_csv_neutralizes_formula_source_citation(self) -> None:
        slug = "a2-formula-cit"
        create_workspace(slug, "Formula Cit LLC", tax_year=2026, data_dir=self.data_dir)
        acct = add_bank_account(
            slug,
            account_code="1010",
            institution="TestBank",
            last4="1111",
            kind="checking",
            data_dir=self.data_dir,
        )
        csv_body = b"Date,Description,Amount\n2026-03-10,CLIENT DEPOSIT,500.00\n"
        # Malicious filename starting with '=' to trigger Excel formula injection if unescaped
        import_bank_csv(
            slug,
            acct["id"],
            csv_body,
            filename="=CMD_evil_stmt.csv",
            opening_balance_cents=0,
            closing_balance_cents=50000,
            period_start="2026-03-01",
            period_end="2026-03-31",
            data_dir=self.data_dir,
        )
        # Approve and post the bank txn so entry_links has source_citation starting with '='
        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            txn_id = con.execute("SELECT id FROM bank_txns LIMIT 1").fetchone()["id"]
            rev_code = con.execute(
                "SELECT code FROM accounts WHERE acct_type = 'REVENUE' ORDER BY code ASC LIMIT 1"
            ).fetchone()["code"]
        finally:
            con.close()
        approve_transactions(slug, [txn_id], target_account_code=rev_code, data_dir=self.data_dir)
        post_ready_transactions(slug, data_dir=self.data_dir)

        pkt = build_year_end_packet(slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            gl_csv = zf.read("05_GENERAL_LEDGER.csv").decode("utf-8")

        rows = list(csv.DictReader(io.StringIO(gl_csv)))
        cits = [r["source_citation"] for r in rows if r.get("source_citation")]
        self.assertTrue(cits, "Expected at least one source_citation in 05_GENERAL_LEDGER.csv")
        for cit in cits:
            self.assertFalse(
                cit.startswith("="),
                f"Formula-prefixed source_citation was not neutralized: {cit!r}",
            )
            self.assertTrue(
                cit.startswith("'="),
                f"Expected leading single-quote neutralization, got: {cit!r}",
            )

    # ---------------- B1, B2, B3: XLSX Balance Sheet, P&L Contra-Revenue, Cash Flow & Recon Formulas ----------------

    def test_b1_b2_b3_xlsx_equity_contra_revenue_cashflow_and_recon_formulas(self) -> None:
        slug = "b123-xlsx"
        create_workspace(slug, "XLSX Audit Co", tax_year=2026, data_dir=self.data_dir)
        paths = resolve_workspace_paths(slug, data_dir=self.data_dir)

        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            rev_code = con.execute(
                "SELECT code FROM accounts WHERE acct_type = 'REVENUE' ORDER BY code ASC LIMIT 1"
            ).fetchone()["code"]
            contra_rev_code = con.execute(
                "SELECT code FROM accounts WHERE acct_type = 'CONTRA_REVENUE' ORDER BY code ASC LIMIT 1"
            ).fetchone()["code"]
            inv_code = con.execute(
                "SELECT account_code FROM account_tax_map WHERE cash_flow_section = 'investing' LIMIT 1"
            ).fetchone()["account_code"]
        finally:
            con.close()

        # Prior-year revenue -> creates non-zero prior_years_retained_earnings_cents
        post_entry(
            paths.books_db,
            entry_date="2025-12-15",
            fund_code="MAIN",
            description="Prior year sale",
            lines=[
                {"account_code": "1010", "debit": "1000.00"},
                {"account_code": rev_code, "credit": "1000.00"},
            ],
        )
        # Current-year owner contribution (posted_equity 3100) -> financing cash inflow
        post_entry(
            paths.books_db,
            entry_date="2026-01-10",
            fund_code="MAIN",
            description="Owner capital contribution",
            lines=[
                {"account_code": "1010", "debit": "5000.00"},
                {"account_code": "3100", "credit": "5000.00"},
            ],
        )
        # Current-year gross revenue
        post_entry(
            paths.books_db,
            entry_date="2026-04-01",
            fund_code="MAIN",
            description="Client invoice",
            lines=[
                {"account_code": "1010", "debit": "2000.00"},
                {"account_code": rev_code, "credit": "2000.00"},
            ],
        )
        # Current-year CONTRA_REVENUE (Returns & Allowances)
        post_entry(
            paths.books_db,
            entry_date="2026-04-15",
            fund_code="MAIN",
            description="Client refund",
            lines=[
                {"account_code": contra_rev_code, "debit": "250.00"},
                {"account_code": "1010", "credit": "250.00"},
            ],
        )
        # Current-year equipment purchase (investing cash outflow)
        post_entry(
            paths.books_db,
            entry_date="2026-05-01",
            fund_code="MAIN",
            description="Laptop purchase",
            lines=[
                {"account_code": inv_code, "debit": "1500.00"},
                {"account_code": "1010", "credit": "1500.00"},
            ],
        )

        pnl = profit_and_loss(slug, start_date="2026-01-01", end_date="2026-12-31", data_dir=self.data_dir)
        bs = balance_sheet(slug, as_of="2026-12-31", fiscal_year_start="2026-01-01", data_dir=self.data_dir)
        cf = cash_flow_direct(slug, start_date="2026-01-01", end_date="2026-12-31", data_dir=self.data_dir)

        self.assertTrue(bs["balanced"])
        self.assertGreater(len(bs["posted_equity"]), 0)
        self.assertEqual(bs["prior_years_retained_earnings_cents"], 100000)
        self.assertEqual(pnl["total_income_cents"], 175000)  # 2000 - 250

        res = export_workpapers_xlsx(slug, tax_year=2026, data_dir=self.data_dir)
        sheets = _read_xlsx_sheets(Path(res["output_path"]).read_bytes())

        # B1: Balance_Sheet tab contains posted_equity (3100) and PY-RE (1000.00), and sums tie to Total Assets
        bs_cells = _sheet_cells(sheets["Balance_Sheet"])
        bs_texts = [v.get("text", "") for v in bs_cells.values()]
        self.assertIn("3100", bs_texts)
        self.assertIn("PY-RE", bs_texts)
        self.assertIn("CY-NI", bs_texts)
        # Find Balance Check formula cell and verify cached value is 0.00
        check_vals = [
            v for k, v in bs_cells.items()
            if k.startswith("D") and v.get("f", "").startswith("D") and "-" in v.get("f", "")
        ]
        self.assertEqual(len(check_vals), 1)
        self.assertEqual(check_vals[0]["v"], "0.00")

        # B2: PnL_Book_vs_Tax tab has -250.00 (NOT +250.00) for CONTRA_REVENUE
        pnl_cells = _sheet_cells(sheets["PnL_Book_vs_Tax"])
        row_contra = None
        for ref, info in pnl_cells.items():
            if ref.startswith("A") and info.get("text") == contra_rev_code:
                row_contra = ref[1:]
                break
        self.assertIsNotNone(row_contra, f"Account {contra_rev_code} not found in PnL_Book_vs_Tax")
        self.assertEqual(pnl_cells[f"D{row_contra}"]["v"], "-250.00")
        self.assertEqual(pnl_cells[f"E{row_contra}"]["v"], "-250.00")

        # B3: Recon_CashFlow tab has non-zero Operating, Investing, Financing cash flows
        rc_cells = _sheet_cells(sheets["Recon_CashFlow"])
        cf_map: dict[str, str] = {}
        for ref, info in rc_cells.items():
            if ref.startswith("A") and info.get("text") in {
                "Net Operating Cash Flow",
                "Net Investing Cash Flow",
                "Net Financing Cash Flow",
                "Ending Cash Balance",
            }:
                rnum = ref[1:]
                cf_map[info["text"]] = rc_cells[f"B{rnum}"]["v"]
        self.assertEqual(cf_map["Net Operating Cash Flow"], "1750.00")
        self.assertEqual(cf_map["Net Investing Cash Flow"], "-1500.00")
        self.assertEqual(cf_map["Net Financing Cash Flow"], "5000.00")
        self.assertEqual(cf_map["Ending Cash Balance"], "6250.00")

    # ---------------- B4: Credit-card DIT/OC sign convention ----------------

    def test_b4_credit_card_dit_oc_sign_convention_end_to_end(self) -> None:
        # Unit check on helper
        self.assertEqual(adjusted_statement_closing_cents("checking", 10000, 2000, 500), 11500)
        self.assertEqual(adjusted_statement_closing_cents("credit_card", 10000, 2000, 500), 8500)

        slug = "b4-cc-recon"
        create_workspace(slug, "CC Recon LLC", tax_year=2026, data_dir=self.data_dir)
        paths = resolve_workspace_paths(slug, data_dir=self.data_dir)
        cc = add_bank_account(
            slug,
            account_code="2100",
            institution="Amex",
            last4="9999",
            kind="credit_card",
            data_dir=self.data_dir,
        )
        # GL credit card liability balance as of 2026-01-31:
        # Statement closing = $500.00 (50000 cents)
        # Payment in transit (DIT) = $100.00 (10000 cents) -> reduces liability
        # Pending charge (OC) = $40.00 (4000 cents) -> increases liability
        # Adjusted statement closing = 50000 - 10000 + 4000 = 44000 ($440.00)
        # Post GL entries totaling $440.00 credit on 2100
        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            exp_code = con.execute(
                "SELECT code FROM accounts WHERE acct_type = 'EXPENSE' ORDER BY code ASC LIMIT 1"
            ).fetchone()["code"]
        finally:
            con.close()
        post_entry(
            paths.books_db,
            entry_date="2026-01-20",
            fund_code="MAIN",
            description="Office supplies on Amex",
            lines=[
                {"account_code": exp_code, "debit": "500.00"},
                {"account_code": "2100", "credit": "500.00"},
            ],
        )
        post_entry(
            paths.books_db,
            entry_date="2026-01-30",
            fund_code="MAIN",
            description="Amex payment in transit",
            lines=[
                {"account_code": "2100", "debit": "100.00"},
                {"account_code": "1010", "credit": "100.00"},
            ],
        )
        post_entry(
            paths.books_db,
            entry_date="2026-01-31",
            fund_code="MAIN",
            description="Pending software charge",
            lines=[
                {"account_code": exp_code, "debit": "40.00"},
                {"account_code": "2100", "credit": "40.00"},
            ],
        )

        dit = [{"amount_cents": 10000, "description": "Payment in transit", "date": "2026-01-30"}]
        oc = [{"amount_cents": 4000, "description": "Pending charge", "date": "2026-01-31"}]

        metrics = compute_reconciliation(
            slug,
            cc["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=0,
            closing_cents=50000,
            deposits_in_transit=dit,
            outstanding_checks=oc,
            data_dir=self.data_dir,
        )
        self.assertEqual(metrics["adjusted_bank_closing_cents"], 44000)
        self.assertEqual(metrics["gl_closing_cents"], 44000)
        self.assertEqual(metrics["variance_cents"], 0)
        self.assertTrue(metrics["can_reconcile"])

        fin = finalize_reconciliation(
            slug,
            cc["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=0,
            closing_cents=50000,
            deposits_in_transit=dit,
            outstanding_checks=oc,
            data_dir=self.data_dir,
        )
        self.assertEqual(fin["status"], "reconciled")
        self.assertEqual(fin["adjusted_bank_closing_cents"], 44000)

        listed = list_reconciliations(slug, data_dir=self.data_dir)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["adjusted_bank_closing_cents"], 44000)

        # Close readiness must NOT flag this credit-card recon as stale
        readiness = get_close_readiness(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(readiness["counts"]["stale_reconciliations_count"], 0)

        # Packet 06_RECONCILIATIONS.json and 10_WORKPAPERS.xlsx Recon_CashFlow formulas
        pkt = build_year_end_packet(slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            rec_json = json.loads(zf.read("06_RECONCILIATIONS.json").decode("utf-8"))
            xlsx_bytes = zf.read("10_WORKPAPERS.xlsx")

        self.assertEqual(rec_json["reconciliations"][0]["adjusted_bank_closing_cents"], 44000)

        sheets = _read_xlsx_sheets(xlsx_bytes)
        rc_cells = _sheet_cells(sheets["Recon_CashFlow"])
        # Row 2 is our credit card recon
        self.assertEqual(rc_cells["I2"]["f"], "F2-G2+H2")
        self.assertEqual(rc_cells["I2"]["v"], "440.00")
        self.assertEqual(rc_cells["K2"]["f"], "I2-J2")
        self.assertEqual(rc_cells["K2"]["v"], "0.00")

        # Also verify checking formula uses F{r}+G{r}-H{r}
        dummy_xlsx = render_workpapers_xlsx_bytes(
            ws={"slug": slug, "display_name": "Test"},
            tax_year=2026,
            chain={"valid": True, "head_hash": "GENESIS"},
            readiness_verdict="READY",
            readiness_reasons=[],
            lead={"book_to_tax_bridge": {}, "lines": []},
            pnl={"income": []},
            bs={"assets": [], "liabilities": [], "posted_equity": []},
            cf={"net_cash_operating_cents": 0, "net_cash_investing_cents": 0, "net_cash_financing_cents": 0, "ending_cash_cents": 0},
            ws_1099={"vendors": [], "summary": {"total_reportable_rail_cents": 0, "total_excluded_card_or_tpso_cents": 0}},
            reconciliations=[
                {
                    "account_code": "1010",
                    "kind": "checking",
                    "period_start": "2026-01-01",
                    "period_end": "2026-01-31",
                    "status": "reconciled",
                    "opening_cents": 0,
                    "closing_cents": 10000,
                    "deposits_in_transit_cents": 2000,
                    "outstanding_checks_cents": 500,
                    "gl_closing_cents": 11500,
                    "variance_cents": 0,
                }
            ],
        )
        chk_cells = _sheet_cells(_read_xlsx_sheets(dummy_xlsx)["Recon_CashFlow"])
        self.assertEqual(chk_cells["I2"]["f"], "F2+G2-H2")
        self.assertEqual(chk_cells["I2"]["v"], "115.00")
        self.assertEqual(chk_cells["K2"]["f"], "I2-J2")
        self.assertEqual(chk_cells["K2"]["v"], "0.00")

    # ---------------- B5: Roll-forward preserves tax_profile, ext_meta policies, and account_tax_map overrides ----------------

    def test_b5_roll_forward_preserves_tax_profile_policies_and_tax_map_overrides(self) -> None:
        src = "b5-src-ty2026"
        tgt = "b5-tgt-ty2027"
        create_workspace(src, "Policy Co", tax_year=2026, filing_status="mfj", data_dir=self.data_dir)

        con = open_workspace_ledger(src, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                INSERT OR REPLACE INTO tax_profile(
                    tax_year, entity_type, filing_status, accounting_basis,
                    prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents,
                    is_sstb, updated_at
                ) VALUES (2026, 'schedule_c', 'mfj', 'accrual', 1234500, 21000000, 8500000, 1, '2026-12-31T00:00:00Z')
                """
            )
            for k, v in (
                ("require_two_step_signoff", "1"),
                ("de_minimis_threshold_cents", "500000"),
                ("de_minimis_safe_harbor_cents", "500000"),
                ("capitalization_threshold_cents", "500000"),
                ("accounting_basis", "accrual"),
            ):
                con.execute("INSERT OR REPLACE INTO ext_meta(key, value) VALUES (?, ?)", (k, v))
            # Customize an existing template account's tax_map row
            custom_acct_code = con.execute(
                "SELECT account_code FROM account_tax_map WHERE deductibility_bps = 10000 ORDER BY account_code ASC LIMIT 1"
            ).fetchone()["account_code"]
            con.execute(
                """
                UPDATE account_tax_map
                SET deductibility_bps = 5000, track_1099 = 1
                WHERE account_code = ?
                """,
                (custom_acct_code,),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        roll_forward_workspace(src, target_slug=tgt, target_tax_year=2027, data_dir=self.data_dir)

        tcon = open_workspace_ledger_ro(tgt, data_dir=self.data_dir)
        try:
            tp = dict(tcon.execute("SELECT * FROM tax_profile WHERE tax_year = 2027").fetchone())
            self.assertEqual(tp["filing_status"], "mfj")
            self.assertEqual(tp["accounting_basis"], "accrual")
            # v0.5.1: prior_year_tax_cents / prior_year_agi_cents reset to 0 on roll-forward (avoid 2-year-stale safe harbor)
            self.assertEqual(tp["prior_year_tax_cents"], 0)
            self.assertEqual(tp["prior_year_agi_cents"], 0)
            self.assertEqual(tp["w2_wages_cents"], 8500000)
            self.assertEqual(tp["is_sstb"], 1)

            meta = {
                r["key"]: r["value"]
                for r in tcon.execute("SELECT key, value FROM ext_meta").fetchall()
            }
            self.assertEqual(meta["require_two_step_signoff"], "1")
            self.assertEqual(meta["de_minimis_threshold_cents"], "500000")
            self.assertEqual(meta["de_minimis_safe_harbor_cents"], "500000")
            self.assertEqual(meta["capitalization_threshold_cents"], "500000")
            self.assertEqual(meta["accounting_basis"], "accrual")

            tmap = dict(
                tcon.execute(
                    "SELECT deductibility_bps, track_1099 FROM account_tax_map WHERE account_code = ?",
                    (custom_acct_code,),
                ).fetchone()
            )
            self.assertEqual(tmap["deductibility_bps"], 5000)
            self.assertEqual(tmap["track_1099"], 1)
        finally:
            tcon.close()

    # ---------------- B6: estimate_1040_es_safe_harbor dict keys ----------------

    def test_b6_estimate_1040_es_entity_w2_and_scorp_reasonable_comp_flag(self) -> None:
        # 1. Schedule C with L26_wages (account 6850 or mapped L26_wages)
        sc_slug = "b6-sched-c"
        create_workspace(sc_slug, "Sched C Wages", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        sc_paths = resolve_workspace_paths(sc_slug, data_dir=self.data_dir)
        # Find an account mapped to L26_wages
        con = open_workspace_ledger_ro(sc_slug, data_dir=self.data_dir)
        try:
            row = con.execute(
                "SELECT account_code FROM account_tax_map WHERE tax_line = 'L26_wages' LIMIT 1"
            ).fetchone()
            wages_code = row["account_code"]
            sc_rev_code = con.execute(
                "SELECT code FROM accounts WHERE acct_type = 'REVENUE' ORDER BY code ASC LIMIT 1"
            ).fetchone()["code"]
        finally:
            con.close()
        post_entry(
            sc_paths.books_db,
            entry_date="2026-06-01",
            fund_code="MAIN",
            description="Revenue",
            lines=[
                {"account_code": "1010", "debit": "300000.00"},
                {"account_code": sc_rev_code, "credit": "300000.00"},
            ],
        )
        post_entry(
            sc_paths.books_db,
            entry_date="2026-06-15",
            fund_code="MAIN",
            description="Employee payroll",
            lines=[
                {"account_code": wages_code, "debit": "50000.00"},
                {"account_code": "1010", "credit": "50000.00"},
            ],
        )
        est_sc = estimate_1040_es_safe_harbor(sc_slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(est_sc["entity_qbi_w2_wages_cents"], 5000000)

        # 2. S-Corp with distributions (3200), $0 officer comp (Line 7), and non-officer staff wages (L8_salaries_wages)
        s_slug = "b6-scorp"
        create_workspace(s_slug, "S Corp Advisory", template="s-corp-1120s", tax_year=2026, data_dir=self.data_dir)
        s_paths = resolve_workspace_paths(s_slug, data_dir=self.data_dir)
        con = open_workspace_ledger_ro(s_slug, data_dir=self.data_dir)
        try:
            l8_row = con.execute(
                "SELECT account_code FROM account_tax_map WHERE tax_line = 'L8_salaries_wages' LIMIT 1"
            ).fetchone()
            l8_code = l8_row["account_code"]
            s_rev_code = con.execute(
                "SELECT code FROM accounts WHERE acct_type = 'REVENUE' ORDER BY code ASC LIMIT 1"
            ).fetchone()["code"]
        finally:
            con.close()
        post_entry(
            s_paths.books_db,
            entry_date="2026-06-01",
            fund_code="MAIN",
            description="S-Corp Revenue",
            lines=[
                {"account_code": "1010", "debit": "150000.00"},
                {"account_code": s_rev_code, "credit": "150000.00"},
            ],
        )
        post_entry(
            s_paths.books_db,
            entry_date="2026-06-10",
            fund_code="MAIN",
            description="Staff wages",
            lines=[
                {"account_code": l8_code, "debit": "30000.00"},
                {"account_code": "1010", "credit": "30000.00"},
            ],
        )
        post_entry(
            s_paths.books_db,
            entry_date="2026-06-20",
            fund_code="MAIN",
            description="Shareholder distribution",
            lines=[
                {"account_code": "3200", "debit": "40000.00"},
                {"account_code": "1010", "credit": "40000.00"},
            ],
        )
        est_s = estimate_1040_es_safe_harbor(s_slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(est_s["entity_qbi_w2_wages_cents"], 3000000)
        self.assertTrue(
            any("Reasonable Compensation Warning" in adv for adv in est_s["advisories"]),
            f"Expected S-Corp Reasonable Compensation Warning in advisories: {est_s['advisories']}",
        )

    # ---------------- B7: export_workpapers_xlsx clamps 1099 year & scopes reconciliations ----------------

    def test_b7_export_workpapers_xlsx_ty2027_and_scoped_reconciliations(self) -> None:
        slug = "b7-ty2027-xlsx"
        create_workspace(slug, "Future Year Co", tax_year=2027, data_dir=self.data_dir)
        acct = add_bank_account(
            slug,
            account_code="1010",
            institution="Bank",
            last4="2222",
            kind="checking",
            data_dir=self.data_dir,
        )
        # Create one reconciliation in 2026 (out of TY2027 scope) and one in 2027 (in scope)
        finalize_reconciliation(
            slug,
            acct["id"],
            period_start="2026-12-01",
            period_end="2026-12-31",
            opening_cents=0,
            closing_cents=0,
            data_dir=self.data_dir,
        )
        finalize_reconciliation(
            slug,
            acct["id"],
            period_start="2027-01-01",
            period_end="2027-01-31",
            opening_cents=0,
            closing_cents=0,
            data_dir=self.data_dir,
        )

        # Must not crash on TY2027 (clamps effective_1099_year to SUPPORTED_TAX_YEARS)
        res = export_workpapers_xlsx(slug, tax_year=2027, data_dir=self.data_dir)
        sheets = _read_xlsx_sheets(Path(res["output_path"]).read_bytes())
        rc_cells = _sheet_cells(sheets["Recon_CashFlow"])
        period_starts = [
            v.get("text", "") for k, v in rc_cells.items() if k.startswith("B") and k != "B1"
        ]
        self.assertIn("2027-01-01", period_starts)
        self.assertNotIn("2026-12-01", period_starts)

    # ---------------- B8: Leap-day fiscal year shift & atomic roll-forward cleanup ----------------

    def test_b8_leap_day_fiscal_year_shift(self) -> None:
        # Non-leap Feb 28 -> leap Feb 29 when preserve_month_end=True
        self.assertEqual(_shift_iso_date_years("2026-02-28", 2, preserve_month_end=True), "2028-02-29")
        # Leap Feb 29 -> non-leap Feb 28
        self.assertEqual(_shift_iso_date_years("2028-02-29", 1, preserve_month_end=True), "2029-02-28")
        # get_workspace_fiscal_period across leap boundary
        ws = {
            "tax_year": 2026,
            "fiscal_year_start": "2025-03-01",
            "fiscal_year_end": "2026-02-28",
        }
        self.assertEqual(get_workspace_fiscal_period(ws, tax_year=2028), ("2027-03-01", "2028-02-29"))
        self.assertEqual(get_workspace_fiscal_period(ws, tax_year=2029), ("2028-03-01", "2029-02-28"))

        ws_leap = {
            "tax_year": 2028,
            "fiscal_year_start": "2027-03-01",
            "fiscal_year_end": "2028-02-29",
        }
        self.assertEqual(get_workspace_fiscal_period(ws_leap, tax_year=2029), ("2028-03-01", "2029-02-28"))
        self.assertEqual(get_workspace_fiscal_period(ws_leap, tax_year=2024), ("2023-03-01", "2024-02-29"))

    def test_b8_roll_forward_atomic_cleanup_on_step4_failure(self) -> None:
        src = "b8-src-ty2026"
        tgt = "b8-tgt-ty2027"
        create_workspace(src, "Atomic Roll Co", tax_year=2026, data_dir=self.data_dir)
        tgt_paths = resolve_workspace_paths(tgt, data_dir=self.data_dir)

        with patch(
            "local_cpa.roll_forward._select_closing_equity_account",
            side_effect=RuntimeError("Simulated step-4 failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "Simulated step-4 failure"):
                roll_forward_workspace(src, target_slug=tgt, target_tax_year=2027, data_dir=self.data_dir)

        # Target workspace directory must be cleaned up
        self.assertFalse(tgt_paths.root_dir.exists(), "Target workspace directory was left behind!")
        # Target workspace must NOT remain in firm.sqlite workspaces_registry
        slugs = [w["slug"] for w in list_workspaces(data_dir=self.data_dir)]
        self.assertNotIn(tgt, slugs, "Target workspace row remained in workspaces_registry!")
        with self.assertRaises(FileNotFoundError):
            get_workspace(tgt, data_dir=self.data_dir)


if __name__ == "__main__":
    unittest.main()
