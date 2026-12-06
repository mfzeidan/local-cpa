"""Comprehensive unit tests for LocalCPA v0.3 Track M4 (Reports, 1099-NEC & Year-End Packet)."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path

from local_cpa.ledger import (
    add_account,
    init_ledger,
    open_ledger_ro,
    post_entry,
    reverse_entry,
    verify_chain,
)
from local_cpa.packet import build_year_end_packet
from local_cpa.reports import (
    balance_sheet,
    estimate_1040_es_safe_harbor,
    firm_overview_dashboard,
    general_ledger_detail,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from local_cpa.schema_smb import has_smb_schema, set_period_lock
from local_cpa.tax_1099 import compute_1099_nec_worksheet, export_ask_client_sheet
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    resolve_workspace_paths,
    store_source_document,
)


def _insert_vendor(
    con,
    *,
    name: str,
    tax_classification: str = "individual_sole_prop",
    w9_status: str = "missing",
    tin_last4: str = "",
    is_legal_or_medical: int = 0,
    default_account_code: str | None = "6110",
) -> int:
    cur = con.execute(
        """
        INSERT INTO vendors(
            name, tax_classification, w9_status, tin_last4,
            is_legal_or_medical, default_account_code, notes, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, '', '2026-01-01T00:00:00Z')
        """,
        (
            name,
            tax_classification,
            w9_status,
            tin_last4,
            is_legal_or_medical,
            default_account_code,
        ),
    )
    return int(cur.lastrowid)


def _insert_batch_and_txn(
    con,
    *,
    bank_account_id: int,
    source_document_id: int,
    txn_date: str,
    raw_description: str,
    norm_payee: str,
    signed_cents: int,
    fingerprint: str,
    status: str = "posted",
    client_question: str = "",
    client_answer: str = "",
    vendor_id: int | None = None,
    posted_entry_id: int | None = None,
    batch_id: int | None = None,
) -> tuple[int, int]:
    if batch_id is None:
        cur = con.execute(
            """
            INSERT INTO import_batches(
                bank_account_id, source_document_id, period_start, period_end,
                opening_cents, closing_cents, computed_closing_cents, variance_cents,
                reconciled_tie_out, continuity_status, continuity_note, row_count, created_at
            ) VALUES (?, ?, ?, ?, 0, ?, ?, 0, 1, 'first_statement', '', 1, '2026-01-31T00:00:00Z')
            """,
            (bank_account_id, source_document_id, txn_date[:8] + "01", txn_date, signed_cents, signed_cents),
        )
        batch_id = int(cur.lastrowid)
    cur = con.execute(
        """
        INSERT INTO bank_txns(
            batch_id, bank_account_id, row_num, txn_date, raw_description,
            norm_payee, signed_cents, duplicate_ordinal, within_batch_repeat,
            fingerprint, created_at
        ) VALUES (?, ?, 1, ?, ?, ?, ?, 1, 0, ?, '2026-01-31T00:00:00Z')
        """,
        (batch_id, bank_account_id, txn_date, raw_description, norm_payee, signed_cents, fingerprint),
    )
    txn_id = int(cur.lastrowid)
    con.execute(
        """
        INSERT INTO txn_review(
            bank_txn_id, status, vendor_id, client_question, client_answer,
            posted_entry_id, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, '2026-01-31T00:00:00Z')
        """,
        (txn_id, status, vendor_id, client_question, client_answer, posted_entry_id),
    )
    return batch_id, txn_id


class TestStandaloneImports(unittest.TestCase):
    def test_m4_modules_import_cleanly_without_circular_imports(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        for mod in ("local_cpa.reports", "local_cpa.tax_1099", "local_cpa.packet"):
            proc = subprocess.run(
                [sys.executable, "-c", f"import {mod}"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"Standalone import {mod} failed: {proc.stderr}")


class TestPnLAndScheduleCLeadSheet(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)
        self.slug = "apex-plumbing"
        create_workspace(
            self.slug,
            "Apex Plumbing & Drain LLC",
            template="schedule-c-cash",
            tax_year=2026,
            filing_status="single",
            industry="Plumbing & HVAC Services",
            ein_last4="4821",
            data_dir=self.data_dir,
        )
        self.db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db

        # Income: Gross receipts $100,000.00, Returns $1,500.00, Other income $500.00
        post_entry(
            self.db,
            "2026-03-10",
            "MAIN",
            "Customer service receipts",
            [
                {"account_code": "1010", "debit": "100000.00"},
                {"account_code": "4010", "credit": "100000.00"},
            ],
        )
        post_entry(
            self.db,
            "2026-04-02",
            "MAIN",
            "Customer refund",
            [
                {"account_code": "4020", "debit": "1500.00"},
                {"account_code": "1010", "credit": "1500.00"},
            ],
        )
        post_entry(
            self.db,
            "2026-05-15",
            "MAIN",
            "Scrap copper recycling rebate",
            [
                {"account_code": "1010", "debit": "500.00"},
                {"account_code": "4090", "credit": "500.00"},
            ],
        )
        # COGS: Purchases $12,000.00, Materials $3,000.00
        post_entry(
            self.db,
            "2026-03-20",
            "MAIN",
            "Wholesale pipe inventory",
            [
                {"account_code": "5010", "debit": "12000.00"},
                {"account_code": "5020", "debit": "3000.00"},
                {"account_code": "1010", "credit": "15000.00"},
            ],
        )
        # Expenses:
        #   6150 Business Insurance $4,000.00 (100%)
        #   6242 Business Meals $1,000.01 (50% -> ROUND_HALF_UP = $500.01 tax, $500.00 disallowed)
        #   6271 Software $1,200.00 (Part V L27a)
        #   6272 Merchant Fees $800.00 (Part V L27a)
        #   6990 Nondeductible City Fine $350.00 (0% deductible)
        post_entry(
            self.db,
            "2026-06-01",
            "MAIN",
            "General liability insurance",
            [
                {"account_code": "6150", "debit": "4000.00"},
                {"account_code": "1010", "credit": "4000.00"},
            ],
        )
        post_entry(
            self.db,
            "2026-06-15",
            "MAIN",
            "Client business lunch (odd cent rounding check)",
            [
                {"account_code": "6242", "debit": "1000.01"},
                {"account_code": "1010", "credit": "1000.01"},
            ],
        )
        post_entry(
            self.db,
            "2026-07-01",
            "MAIN",
            "Cloud dispatch & Stripe fees",
            [
                {"account_code": "6271", "debit": "1200.00"},
                {"account_code": "6272", "debit": "800.00"},
                {"account_code": "1010", "credit": "2000.00"},
            ],
        )
        post_entry(
            self.db,
            "2026-08-01",
            "MAIN",
            "Municipal parking citation penalty",
            [
                {"account_code": "6990", "debit": "350.00"},
                {"account_code": "1010", "credit": "350.00"},
            ],
        )
        # Owner Equity activity (MUST NOT affect P&L or Schedule C!)
        post_entry(
            self.db,
            "2026-01-15",
            "MAIN",
            "Owner capital contribution",
            [
                {"account_code": "1010", "debit": "10000.00"},
                {"account_code": "3100", "credit": "10000.00"},
            ],
        )
        post_entry(
            self.db,
            "2026-09-01",
            "MAIN",
            "Owner personal draw",
            [
                {"account_code": "3200", "debit": "25000.00"},
                {"account_code": "1010", "credit": "25000.00"},
            ],
        )
        post_entry(
            self.db,
            "2026-09-15",
            "MAIN",
            "Owner Q3 federal estimated tax",
            [
                {"account_code": "3300", "debit": "5000.00"},
                {"account_code": "1010", "credit": "5000.00"},
            ],
        )

    def tearDown(self):
        self.td.cleanup()

    def test_profit_and_loss_book_vs_tax_and_rounding(self):
        pnl = profit_and_loss(
            self.slug,
            start_date="2026-01-01",
            end_date="2026-12-31",
            data_dir=self.data_dir,
        )
        # Income: 100,000 - 1,500 + 500 = 99,000.00
        self.assertEqual(pnl["total_income_cents"], 99000_00)
        # COGS: 12,000 + 3,000 = 15,000.00
        self.assertEqual(pnl["total_cogs_cents"], 15000_00)
        self.assertEqual(pnl["gross_profit_cents"], 84000_00)

        # Operating Expenses Book: 4,000 + 1,000.01 + 1,200 + 800 = 7,000.01
        self.assertEqual(pnl["total_operating_expenses_cents"], 7000_01)
        # Operating Expenses Tax: 4,000 + 500.01 (ROUND_HALF_UP of 1000.01*0.5) + 1,200 + 800 = 6,500.01
        self.assertEqual(pnl["tax_total_operating_expenses_cents"], 6500_01)
        # Nondeductible Expenses: 6990 = 350.00
        self.assertEqual(pnl["total_nondeductible_expenses_cents"], 350_00)
        self.assertEqual(len(pnl["nondeductible_expenses"]), 1)
        self.assertEqual(pnl["nondeductible_expenses"][0]["account_code"], "6990")
        self.assertEqual(pnl["nondeductible_expenses"][0]["tax_deductible_cents"], 0)

        # Book Net Income: 84,000.00 - 7,000.01 - 350.00 = 76,649.99
        self.assertEqual(pnl["book_net_income_cents"], 76649_99)
        # Add-back: 500.00 (50% meals disallowed) + 350.00 (penalty) = 850.00
        self.assertEqual(pnl["non_deductible_addback_cents"], 850_00)
        # Tax Net Profit: 76,649.99 + 850.00 = 77,499.99
        self.assertEqual(pnl["tax_net_profit_cents"], 77499_99)
        self.assertEqual(
            pnl["book_net_income_cents"] + pnl["non_deductible_addback_cents"],
            pnl["tax_net_profit_cents"],
        )
        # Exact int types for cents + formatted strings present
        self.assertIs(type(pnl["book_net_income_cents"]), int)
        self.assertEqual(pnl["tax_net_profit_formatted"], "$77,499.99")

    def test_schedule_c_lead_sheet_m1_bridge_and_equity_exclusion(self):
        lead = schedule_c_lead_sheet(self.slug, tax_year=2026, data_dir=self.data_dir)

        self.assertEqual(lead["line_1_gross_receipts_cents"], 100000_00)
        self.assertEqual(lead["line_2_returns_allowances_cents"], 1500_00)
        self.assertEqual(lead["line_3_net_receipts_cents"], 98500_00)
        self.assertEqual(lead["line_4_cogs_cents"], 15000_00)
        self.assertEqual(lead["line_5_gross_profit_cents"], 83500_00)
        self.assertEqual(lead["line_6_other_income_cents"], 500_00)
        self.assertEqual(lead["line_7_gross_income_cents"], 84000_00)

        # Part V itemized per account
        part_v_codes = [a["account_code"] for a in lead["part_v_other_expenses"]]
        self.assertEqual(part_v_codes, ["6271", "6272"])
        self.assertEqual(lead["line_27a_other_expenses_cents"], 2000_00)

        # Line 28 Total Expenses (Tax): 4,000 + 500.01 + 2,000 = 6,500.01
        self.assertEqual(lead["line_28_total_expenses_cents"], 6500_01)
        # Line 31 Tentative Profit: 84,000.00 - 6,500.01 = 77,499.99 (owner draws excluded!)
        self.assertEqual(lead["line_31_tentative_profit_cents"], 77499_99)

        # M-1 Book-to-Tax Bridge
        bridge = lead["book_to_tax_bridge"]
        self.assertEqual(bridge["book_net_income_cents"], 76649_99)
        self.assertEqual(bridge["meals_50pct_disallowed_cents"], 500_00)
        self.assertEqual(bridge["nondeductible_penalties_cents"], 350_00)
        self.assertEqual(bridge["other_disallowed_cents"], 0)
        self.assertEqual(bridge["line_31_tentative_profit_cents"], 77499_99)
        self.assertTrue(bridge["reconciles"])

        # Owner Equity Memo
        eq = lead["owner_equity_memo"]
        self.assertEqual(eq["owner_contributions_cents"], 10000_00)
        self.assertEqual(eq["owner_draws_cents"], 25000_00)
        self.assertEqual(eq["owner_est_taxes_paid_cents"], 5000_00)

        # Verify L24b meals line breakdown
        meals_line = next(x for x in lead["part_ii_expenses"] if x["tax_line"] == "L24b_meals")
        self.assertEqual(meals_line["form_line"], "24b")
        self.assertEqual(meals_line["book_cents"], 1000_01)
        self.assertEqual(meals_line["disallowed_cents"], 500_00)
        self.assertEqual(meals_line["tax_cents"], 500_01)
        self.assertEqual(meals_line["entry_count"], 1)


class TestBalanceSheetVirtualCloseAcrossTwoYears(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)
        self.slug = "two-year-co"
        create_workspace(self.slug, "Two Year Design LLC", data_dir=self.data_dir)
        self.db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db

        # Add a fixed asset + contra-asset to verify CONTRA_ASSET reduces Assets
        add_account(self.db, "1500", "Equipment", "ASSET")
        add_account(self.db, "1505", "Accumulated Depreciation", "CONTRA_ASSET")

        # 2025 activity (prior year):
        #   Opening contribution $20,000
        #   2025 Revenue $60,000, 2025 Expenses $25,000 -> 2025 Net Income = $35,000
        #   2025 Equipment purchase $10,000; 2025 Depreciation $2,000 -> Net 2025 NI = $33,000
        post_entry(
            self.db,
            "2025-01-05",
            "MAIN",
            "Initial capital",
            [{"account_code": "1010", "debit": "20000.00"}, {"account_code": "3100", "credit": "20000.00"}],
        )
        post_entry(
            self.db,
            "2025-06-15",
            "MAIN",
            "2025 Consulting revenue",
            [{"account_code": "1010", "debit": "60000.00"}, {"account_code": "4010", "credit": "60000.00"}],
        )
        post_entry(
            self.db,
            "2025-09-20",
            "MAIN",
            "2025 Office rent",
            [{"account_code": "6202", "debit": "25000.00"}, {"account_code": "1010", "credit": "25000.00"}],
        )
        post_entry(
            self.db,
            "2025-10-01",
            "MAIN",
            "Buy equipment",
            [{"account_code": "1500", "debit": "10000.00"}, {"account_code": "1010", "credit": "10000.00"}],
        )
        post_entry(
            self.db,
            "2025-12-31",
            "MAIN",
            "2025 Depreciation",
            [{"account_code": "6130", "debit": "2000.00"}, {"account_code": "1505", "credit": "2000.00"}],
        )

        # 2026 activity (current year):
        #   2026 Revenue $80,000, 2026 CC Expense $12,000 -> 2026 YTD Net Income = $68,000
        #   2026 Owner Draw $15,000 (negative posted equity!)
        post_entry(
            self.db,
            "2026-02-10",
            "MAIN",
            "2026 Client retainer",
            [{"account_code": "1010", "debit": "80000.00"}, {"account_code": "4010", "credit": "80000.00"}],
        )
        post_entry(
            self.db,
            "2026-04-05",
            "MAIN",
            "2026 Software on credit card",
            [{"account_code": "6271", "debit": "12000.00"}, {"account_code": "2110", "credit": "12000.00"}],
        )
        post_entry(
            self.db,
            "2026-06-01",
            "MAIN",
            "2026 Owner draw",
            [{"account_code": "3200", "debit": "15000.00"}, {"account_code": "1010", "credit": "15000.00"}],
        )

    def tearDown(self):
        self.td.cleanup()

    def test_balance_sheet_2025_retained_plus_2026_ytd_balances_exactly(self):
        bs = balance_sheet(self.slug, as_of="2026-12-31", data_dir=self.data_dir)
        self.assertTrue(bs["balanced"])
        self.assertEqual(bs["difference_cents"], 0)
        self.assertEqual(bs["fiscal_year_start"], "2026-01-01")

        # Virtual close split:
        #   Prior year (2025): 60,000 - 25,000 - 2,000 = 33,000.00
        #   Current year (2026): 80,000 - 12,000 = 68,000.00
        self.assertEqual(bs["prior_years_retained_earnings_cents"], 33000_00)
        self.assertEqual(bs["current_year_net_income_cents"], 68000_00)

        # Assets:
        #   Cash 1010: 20,000 + 60,000 - 25,000 - 10,000 + 80,000 - 15,000 = 110,000.00
        #   Equip 1500: +10,000.00
        #   Accum Depr 1505 (CONTRA_ASSET): -2,000.00
        #   Total Assets = 118,000.00
        self.assertEqual(bs["total_assets_cents"], 118000_00)
        contra = next(a for a in bs["assets"] if a["account_code"] == "1505")
        self.assertEqual(contra["balance_cents"], -2000_00)
        self.assertTrue(contra["is_contra"])

        # Liabilities: Credit Card 2110 = 12,000.00
        self.assertEqual(bs["total_liabilities_cents"], 12000_00)

        # Posted Equity: 3100 (+20,000) + 3200 (-15,000) = +5,000.00
        self.assertEqual(bs["total_posted_equity_cents"], 5000_00)
        draw_line = next(e for e in bs["posted_equity"] if e["account_code"] == "3200")
        self.assertEqual(draw_line["balance_cents"], -15000_00)

        # Total Equity: 5,000 + 33,000 + 68,000 = 106,000.00
        self.assertEqual(bs["total_equity_cents"], 106000_00)
        # Total L + E: 12,000 + 106,000 = 118,000.00 == Total Assets
        self.assertEqual(bs["total_liabilities_and_equity_cents"], bs["total_assets_cents"])


class TestGeneralLedgerDetailLineage(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)
        self.slug = "gl-lineage"
        create_workspace(self.slug, "Lineage Test Co", data_dir=self.data_dir)
        self.db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db
        self.chk = add_bank_account(
            self.slug, account_code="1010", institution="Chase", last4="1111", kind="checking", data_dir=self.data_dir
        )
        self.cc = add_bank_account(
            self.slug, account_code="2110", institution="Amex", last4="2222", kind="credit_card", data_dir=self.data_dir
        )
        self.doc = store_source_document(
            self.slug, b"date,desc,amount\n2026-03-01,CONTRACTOR,-1500\n", "stmt.csv", data_dir=self.data_dir
        )

    def tearDown(self):
        self.td.cleanup()

    def test_gl_drilldown_with_entry_links_and_no_duplication_on_paired_transfer(self):
        # 1. Single expense JE linked to bank_txn + vendor + source_document
        e1 = post_entry(
            self.db,
            "2026-03-01",
            "MAIN",
            "Subcontractor payment",
            [
                {"account_code": "6110", "debit": "1500.00"},
                {"account_code": "1010", "credit": "1500.00"},
            ],
            reference="TXN:fp1",
        )
        # 2. Paired transfer JE (2 bank_txns linked to ONE journal entry!)
        e2 = post_entry(
            self.db,
            "2026-03-15",
            "MAIN",
            "Credit card autopay transfer",
            [
                {"account_code": "2110", "debit": "500.00"},
                {"account_code": "1010", "credit": "500.00"},
            ],
            reference="XFER:fp2a:fp2b",
        )

        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            vid = _insert_vendor(con, name="Bob's Welding LLC", tax_classification="single_member_llc")
            _, txn1 = _insert_batch_and_txn(
                con,
                bank_account_id=self.chk["id"],
                source_document_id=self.doc["id"],
                txn_date="2026-03-01",
                raw_description="ZELLE BOB WELDING #881",
                norm_payee="BOBS WELDING",
                signed_cents=-1500_00,
                fingerprint="fp1",
                vendor_id=vid,
                posted_entry_id=e1["entry_id"],
            )
            con.execute(
                """
                INSERT INTO entry_links(entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at)
                VALUES (?, ?, ?, ?, 'bank_post', '2026-03-02T00:00:00Z')
                """,
                (e1["entry_id"], txn1, self.doc["id"], vid),
            )
            _, txn2a = _insert_batch_and_txn(
                con,
                bank_account_id=self.chk["id"],
                source_document_id=self.doc["id"],
                txn_date="2026-03-15",
                raw_description="AMEX EPAYMENT",
                norm_payee="AMEX EPAYMENT",
                signed_cents=-500_00,
                fingerprint="fp2a",
                posted_entry_id=e2["entry_id"],
            )
            _, txn2b = _insert_batch_and_txn(
                con,
                bank_account_id=self.cc["id"],
                source_document_id=self.doc["id"],
                txn_date="2026-03-15",
                raw_description="AUTOPAY PAYMENT - THANK YOU",
                norm_payee="AUTOPAY PAYMENT",
                signed_cents=500_00,
                fingerprint="fp2b",
                posted_entry_id=e2["entry_id"],
            )
            for tid in (txn2a, txn2b):
                con.execute(
                    """
                    INSERT INTO entry_links(entry_id, bank_txn_id, source_document_id, link_type, created_at)
                    VALUES (?, ?, ?, 'transfer_pair', '2026-03-16T00:00:00Z')
                    """,
                    (e2["entry_id"], tid, self.doc["id"]),
                )
            con.execute("COMMIT")
        finally:
            con.close()

        # Drill down by tax_line = L11_contract_labor
        gl_11 = general_ledger_detail(self.slug, tax_line="L11_contract_labor", data_dir=self.data_dir)
        self.assertEqual(gl_11["line_count"], 1)
        self.assertEqual(gl_11["total_debit_cents"], 1500_00)
        ln = gl_11["lines"][0]
        self.assertEqual(ln["bank_txn_id"], txn1)
        self.assertEqual(ln["raw_description"], "ZELLE BOB WELDING #881")
        self.assertEqual(ln["vendor_name"], "Bob's Welding LLC")
        self.assertEqual(ln["source_document_id"], self.doc["id"])

        # Drill down on Checking 1010: paired transfer MUST NOT duplicate lines!
        gl_1010 = general_ledger_detail(self.slug, account_code="1010", data_dir=self.data_dir)
        self.assertEqual(gl_1010["line_count"], 2)
        self.assertEqual(gl_1010["total_credit_cents"], 2000_00)
        xfer_line = next(x for x in gl_1010["lines"] if x["entry_id"] == e2["entry_id"])
        self.assertEqual(len(xfer_line["links"]), 2)


class Test1099NecWorksheetAndAskClient(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)
        self.slug = "contractor-shop"
        create_workspace(self.slug, "Contractor Shop LLC", data_dir=self.data_dir)
        self.db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db
        self.chk = add_bank_account(
            self.slug, account_code="1010", institution="Chase", last4="1001", kind="checking", data_dir=self.data_dir
        )
        self.cc = add_bank_account(
            self.slug, account_code="2110", institution="Amex", last4="9009", kind="credit_card", data_dir=self.data_dir
        )
        self.doc = store_source_document(self.slug, b"csv", "2026.csv", data_dir=self.data_dir)

    def tearDown(self):
        self.td.cleanup()

    def test_1099_thresholds_rails_exemptions_reversals_and_w9_chase(self):
        # Post payments for both TY2025 ($600 threshold) and TY2026 ($2,000 threshold)
        # 1. Sole prop paid $1,500 via checking in 2025 AND $1,500 via checking in 2026 (missing W-9):
        #    - TY2025: >= $600 -> REPORTABLE + HIGH W-9 chase!
        #    - TY2026: < $2,000 but >= $1,000 (50%) -> NOT reportable yet, MEDIUM W-9 chase!
        e_2025_sp = post_entry(
            self.db,
            "2025-07-01",
            "MAIN",
            "Zelle Jane Freelance",
            [{"account_code": "6110", "debit": "1500.00"}, {"account_code": "1010", "credit": "1500.00"}],
        )
        e_2026_sp = post_entry(
            self.db,
            "2026-02-01",
            "MAIN",
            "Zelle Jane Freelance",
            [{"account_code": "6110", "debit": "1500.00"}, {"account_code": "1010", "credit": "1500.00"}],
        )

        # 2. Sole prop paid $2,400 via checking in 2026 (missing W-9) + $800 via credit card:
        #    - reportable_rail = $2,400, excluded_card_or_tpso = $800 -> REPORTABLE + HIGH W-9 chase
        e_2026_ach = post_entry(
            self.db,
            "2026-03-01",
            "MAIN",
            "ACH Marco Plumbing Sub",
            [{"account_code": "6110", "debit": "2400.00"}, {"account_code": "1010", "credit": "2400.00"}],
        )
        e_2026_cc = post_entry(
            self.db,
            "2026-03-10",
            "MAIN",
            "Card Marco Plumbing Sub",
            [{"account_code": "6110", "debit": "800.00"}, {"account_code": "2110", "credit": "800.00"}],
        )

        # 3. Credit-card-only contractor paid $3,500 on 2110 -> EXCLUDED (1099-K per IRC 6050W)
        e_2026_card_only = post_entry(
            self.db,
            "2026-04-01",
            "MAIN",
            "Amex CardOnly Design",
            [{"account_code": "6110", "debit": "3500.00"}, {"account_code": "2110", "credit": "3500.00"}],
        )

        # 4. S-Corp regular vendor paid $5,000 via checking -> EXEMPT
        e_2026_scorp = post_entry(
            self.db,
            "2026-05-01",
            "MAIN",
            "Check Acme Corp Services",
            [{"account_code": "6110", "debit": "5000.00"}, {"account_code": "1010", "credit": "5000.00"}],
        )

        # 5. S-Corp LAW FIRM (`is_legal_or_medical = 1`) paid $3,000 via checking -> REPORTABLE (IRC 6045(f))!
        e_2026_law = post_entry(
            self.db,
            "2026-06-01",
            "MAIN",
            "Check Smith Legal PC",
            [{"account_code": "6170", "debit": "3000.00"}, {"account_code": "1010", "credit": "3000.00"}],
        )

        # 6. Reversed payment of $4,000 -> MUST BE EXCLUDED!
        e_2026_rev_orig = post_entry(
            self.db,
            "2026-07-01",
            "MAIN",
            "Mistaken contractor entry",
            [{"account_code": "6110", "debit": "4000.00"}, {"account_code": "1010", "credit": "4000.00"}],
        )
        reverse_entry(self.db, e_2026_rev_orig["entry_id"], "2026-07-02", reason="Duplicate payment")

        # 7. Unmapped payee on track_1099=1 account (vendor_id IS NULL) paid $2,200 via checking
        post_entry(
            self.db,
            "2026-08-01",
            "MAIN",
            "ZELLE MYSTERY HANDYMAN",
            [{"account_code": "6210", "debit": "2200.00"}, {"account_code": "1010", "credit": "2200.00"}],
        )

        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            v_jane = _insert_vendor(con, name="Jane Freelance", tax_classification="individual_sole_prop", w9_status="missing")
            v_marco = _insert_vendor(con, name="Marco Plumbing Sub", tax_classification="single_member_llc", w9_status="requested")
            v_card = _insert_vendor(con, name="CardOnly Design", tax_classification="individual_sole_prop", w9_status="missing")
            v_scorp = _insert_vendor(con, name="Acme Corp Services Inc", tax_classification="s_corp", w9_status="exempt", is_legal_or_medical=0)
            v_law = _insert_vendor(
                con, name="Smith Legal PC", tax_classification="s_corp", w9_status="received", tin_last4="9876", is_legal_or_medical=1, default_account_code="6170"
            )
            v_rev = _insert_vendor(con, name="Reversed Vendor", tax_classification="individual_sole_prop", w9_status="missing")

            links = [
                (e_2025_sp["entry_id"], v_jane),
                (e_2026_sp["entry_id"], v_jane),
                (e_2026_ach["entry_id"], v_marco),
                (e_2026_cc["entry_id"], v_marco),
                (e_2026_card_only["entry_id"], v_card),
                (e_2026_scorp["entry_id"], v_scorp),
                (e_2026_law["entry_id"], v_law),
                (e_2026_rev_orig["entry_id"], v_rev),
            ]
            for eid, vid in links:
                con.execute(
                    "INSERT INTO entry_links(entry_id, vendor_id, link_type, created_at) VALUES (?, ?, 'manual', '2026-08-02T00:00:00Z')",
                    (eid, vid),
                )
            con.execute("COMMIT")
        finally:
            con.close()

        # TY2025 ($600 threshold): Jane ($1,500) IS reportable!
        ws25 = compute_1099_nec_worksheet(self.slug, tax_year=2025, data_dir=self.data_dir)
        self.assertEqual(ws25["threshold_cents"], 600_00)
        self.assertEqual(len(ws25["reportable_vendors"]), 1)
        self.assertEqual(ws25["reportable_vendors"][0]["vendor_name"], "Jane Freelance")
        self.assertEqual(ws25["w9_chase_list"][0]["priority"], "HIGH")

        # TY2026 ($2,000 OBBBA threshold):
        ws26 = compute_1099_nec_worksheet(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(ws26["threshold_cents"], 2000_00)

        by_name = {v["vendor_name"]: v for v in ws26["vendors"]}
        # Reversed vendor must not appear at all
        self.assertNotIn("Reversed Vendor", by_name)

        # Marco: $2,400 reportable, $800 excluded card -> requires 1099-NEC, W-9 chase HIGH
        self.assertEqual(by_name["Marco Plumbing Sub"]["reportable_rail_cents"], 2400_00)
        self.assertEqual(by_name["Marco Plumbing Sub"]["excluded_card_or_tpso_cents"], 800_00)
        self.assertTrue(by_name["Marco Plumbing Sub"]["requires_1099_nec"])

        # CardOnly Design: $0 reportable, $3,500 excluded card -> NOT reportable, NOT on W-9 chase
        self.assertEqual(by_name["CardOnly Design"]["reportable_rail_cents"], 0)
        self.assertEqual(by_name["CardOnly Design"]["excluded_card_or_tpso_cents"], 3500_00)
        self.assertFalse(by_name["CardOnly Design"]["requires_1099_nec"])
        self.assertFalse(by_name["CardOnly Design"]["w9_action_needed"])

        # Acme Corp (S-Corp, non-legal): EXEMPT
        self.assertTrue(by_name["Acme Corp Services Inc"]["is_exempt"])
        self.assertFalse(by_name["Acme Corp Services Inc"]["requires_1099_nec"])

        # Smith Legal PC (S-Corp, is_legal_or_medical=1): REPORTABLE, W-9 received -> NOT on chase list
        self.assertFalse(by_name["Smith Legal PC"]["is_exempt"])
        self.assertTrue(by_name["Smith Legal PC"]["requires_1099_nec"])
        self.assertFalse(by_name["Smith Legal PC"]["w9_action_needed"])

        # Jane Freelance ($1,500 in TY2026): < $2,000 -> NOT reportable, approaching >= $1,000 -> MEDIUM W-9 chase
        self.assertFalse(by_name["Jane Freelance"]["requires_1099_nec"])
        self.assertTrue(by_name["Jane Freelance"]["approaching_threshold"])
        self.assertTrue(by_name["Jane Freelance"]["w9_action_needed"])

        chase_by_name = {c["vendor_name"]: c for c in ws26["w9_chase_list"]}
        self.assertEqual(set(chase_by_name.keys()), {"Marco Plumbing Sub", "Jane Freelance"})
        self.assertEqual(chase_by_name["Marco Plumbing Sub"]["priority"], "HIGH")
        self.assertEqual(chase_by_name["Jane Freelance"]["priority"], "MEDIUM")

        # Unmapped payee surfaced!
        self.assertEqual(len(ws26["unmapped_payees"]), 1)
        self.assertEqual(ws26["unmapped_payees"][0]["payee"], "ZELLE MYSTERY HANDYMAN")
        self.assertEqual(ws26["unmapped_payees"][0]["reportable_rail_cents"], 2200_00)
        self.assertTrue(ws26["unmapped_payees"][0]["exceeds_threshold"])

    def test_ask_client_export_markdown_and_csv_formula_neutralization(self):
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            _insert_batch_and_txn(
                con,
                bank_account_id=self.chk["id"],
                source_document_id=self.doc["id"],
                txn_date="2026-04-12",
                raw_description='=HYPERLINK("http://evil.example","Click") | Check #104',
                norm_payee="+CMD|' /C calc'!A0",
                signed_cents=-450_00,
                fingerprint="ask-1",
                status="ask_client",
                client_question="@SUM(1+1) Business or personal?",
                client_answer="-1+1",
            )
            con.execute("COMMIT")
        finally:
            con.close()

        csv_out = export_ask_client_sheet(self.slug, fmt="csv", data_dir=self.data_dir)
        rows = list(csv.DictReader(io.StringIO(csv_out)))
        self.assertEqual(len(rows), 1)
        r = rows[0]
        # Formula prefixes MUST be neutralized with leading single quote
        self.assertTrue(r["payee_or_description"].startswith("'+CMD"))
        self.assertTrue(r["raw_description"].startswith("'=HYPERLINK"))
        self.assertTrue(r["cpa_question"].startswith("'@SUM"))
        self.assertTrue(r["your_answer"].startswith("'-1+1"))
        self.assertEqual(r["amount"], "-450.00")

        md_out = export_ask_client_sheet(self.slug, fmt="markdown", data_dir=self.data_dir)
        self.assertIn("| Date | Account | Payee / Bank Description | Amount | CPA Question | Your Answer |", md_out)
        # Raw pipe inside bank description must be escaped so table columns remain intact
        self.assertIn("\\|", md_out)


class Test1040EsSafeHarborAndFirmDashboard(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_1040_es_safe_harbor_100pct_vs_110pct_and_annualization(self):
        slug = "es-planner"
        create_workspace(slug, "Solo Consultant LLC", tax_year=2026, filing_status="single", data_dir=self.data_dir)
        db = resolve_workspace_paths(slug, data_dir=self.data_dir).books_db

        # Net Schedule C profit = $120,000.00
        post_entry(
            db,
            "2026-06-01",
            "MAIN",
            "Consulting revenue",
            [{"account_code": "1010", "debit": "140000.00"}, {"account_code": "4010", "credit": "140000.00"}],
        )
        post_entry(
            db,
            "2026-06-02",
            "MAIN",
            "Business expenses",
            [{"account_code": "6271", "debit": "20000.00"}, {"account_code": "1010", "credit": "20000.00"}],
        )

        # Case 1: Prior AGI <= $150k -> 100% prior-year safe harbor ($20,000 prior tax) + $8,000 federal paid
        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                UPDATE tax_profile
                SET prior_year_tax_cents = ?, prior_year_agi_cents = ?, w2_wages_cents = 0, is_sstb = 0
                WHERE tax_year = 2026
                """,
                (20000_00, 140000_00),
            )
            con.execute(
                """
                INSERT INTO est_tax_payments(tax_year, quarter, paid_date, amount_cents, jurisdiction, reference, created_at)
                VALUES (2026, 1, '2026-04-15', 500000, 'federal', 'EFTPS-Q1', '2026-04-15T00:00:00Z'),
                       (2026, 2, '2026-06-15', 300000, 'federal', 'EFTPS-Q2', '2026-06-15T00:00:00Z'),
                       (2026, 1, '2026-04-15', 200000, 'state', 'STATE-Q1', '2026-04-15T00:00:00Z')
                """
            )
            con.execute("COMMIT")
        finally:
            con.close()

        est_100 = estimate_1040_es_safe_harbor(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(est_100["banner"], "Planning Worksheet — Not a Tax Return")
        self.assertGreater(len(est_100["scope_limitations"]), 0)
        self.assertEqual(est_100["prior_year_safe_harbor_bps"], 10000)
        self.assertEqual(est_100["prior_year_safe_harbor_cents"], 20000_00)
        self.assertEqual(est_100["payments_made_cents"], 8000_00)  # state payment excluded
        # Prior-year safe harbor ($20k) < 90% current year (~$28k) -> binding = prior_year_safe_harbor
        self.assertEqual(est_100["required_annual_payment_cents"], 20000_00)
        self.assertEqual(est_100["remaining_due_cents"], 12000_00)

        # Case 2: Prior AGI > $150k -> 110% prior-year safe harbor ($22,000)
        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE tax_profile SET prior_year_agi_cents = ? WHERE tax_year = 2026",
                (175000_00,),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        est_110 = estimate_1040_es_safe_harbor(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(est_110["prior_year_safe_harbor_bps"], 11000)
        self.assertEqual(est_110["prior_year_safe_harbor_cents"], 22000_00)
        self.assertEqual(est_110["required_annual_payment_cents"], 22000_00)
        self.assertEqual(est_110["remaining_due_cents"], 14000_00)

        # Case 3: Prior tax unknown (0) + annualization_factor = "2" -> uses 90% of annualized tax
        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE tax_profile SET prior_year_tax_cents = 0 WHERE tax_year = 2026"
            )
            con.execute("COMMIT")
        finally:
            con.close()

        est_ann = estimate_1040_es_safe_harbor(
            slug, tax_year=2026, annualization_factor=Decimal("2"), data_dir=self.data_dir
        )
        self.assertFalse(est_ann["prior_year_safe_harbor_known"])
        self.assertEqual(est_ann["projected_schedule_c_profit_cents"], 240000_00)
        self.assertEqual(est_ann["required_annual_payment_cents"], est_ann["current_year_90pct_target_cents"])
        self.assertEqual(est_ann["binding_safe_harbor"], "current_year_90pct")

    def test_firm_overview_dashboard_aggregates_all_clients_readonly(self):
        create_workspace("alpha-co", "Alpha Co", tax_year=2026, data_dir=self.data_dir)
        create_workspace("beta-co", "Beta Co", tax_year=2026, data_dir=self.data_dir)

        alpha_db = resolve_workspace_paths("alpha-co", data_dir=self.data_dir).books_db
        chk = add_bank_account("alpha-co", account_code="1010", kind="checking", data_dir=self.data_dir)
        doc = store_source_document("alpha-co", b"csv", "jan.csv", data_dir=self.data_dir)
        e1 = post_entry(
            alpha_db,
            "2026-01-20",
            "MAIN",
            "Contractor ACH",
            [{"account_code": "6110", "debit": "2500.00"}, {"account_code": "1010", "credit": "2500.00"}],
        )
        con = open_workspace_ledger("alpha-co", data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            vid = _insert_vendor(con, name="Unpaid W9 Sub", w9_status="missing")
            con.execute(
                "INSERT INTO entry_links(entry_id, vendor_id, link_type, created_at) VALUES (?, ?, 'manual', '2026-01-20T00:00:00Z')",
                (e1["entry_id"], vid),
            )
            batch_id, _ = _insert_batch_and_txn(
                con,
                bank_account_id=chk["id"],
                source_document_id=doc["id"],
                txn_date="2026-01-21",
                raw_description="UNKNOWN",
                norm_payee="UNKNOWN",
                signed_cents=-100_00,
                fingerprint="f1",
                status="needs_review",
            )
            _insert_batch_and_txn(
                con,
                bank_account_id=chk["id"],
                source_document_id=doc["id"],
                txn_date="2026-01-22",
                raw_description="READY ITEM",
                norm_payee="READY",
                signed_cents=-50_00,
                fingerprint="f2",
                status="ready",
                batch_id=batch_id,
            )
            _insert_batch_and_txn(
                con,
                bank_account_id=chk["id"],
                source_document_id=doc["id"],
                txn_date="2026-01-23",
                raw_description="ASK ITEM",
                norm_payee="ASK",
                signed_cents=-75_00,
                fingerprint="f3",
                status="ask_client",
                client_question="What was this?",
                batch_id=batch_id,
            )
            con.execute("COMMIT")
        finally:
            con.close()

        set_period_lock(alpha_db, "soft_lock", "2026-01-31", "Jan close")

        dash = firm_overview_dashboard(data_dir=self.data_dir)
        self.assertEqual(dash["client_count"], 2)
        self.assertTrue(dash["all_chains_valid"])
        by_slug = {c["slug"]: c for c in dash["clients"]}
        a = by_slug["alpha-co"]
        self.assertEqual(a["needs_review_count"], 1)
        self.assertEqual(a["ready_unposted_count"], 1)
        self.assertEqual(a["ask_client_count"], 1)
        self.assertEqual(a["unreconciled_batches_count"], 1)
        self.assertEqual(a["reconciled_statements_count"], 0)
        self.assertEqual(a["missing_w9_1099_count"], 1)
        self.assertEqual(a["active_period_lock"]["event_type"], "soft_lock")
        self.assertTrue(a["chain_valid"])


class TestLegacyV02ReadOnlySafety(unittest.TestCase):
    def test_pre_v03_commercial_ledger_opens_readonly_without_error(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "legacy_v02.sqlite"
            init_ledger(db, template="commercial")
            post_entry(
                db,
                "2025-05-01",
                "MAIN",
                "Legacy 2025 sale",
                [{"account_code": "1000", "debit": "10000.00"}, {"account_code": "4000", "credit": "10000.00"}],
            )
            post_entry(
                db,
                "2026-02-01",
                "MAIN",
                "Legacy 2026 sale and COGS",
                [{"account_code": "1000", "debit": "5000.00"}, {"account_code": "4000", "credit": "5000.00"}],
            )
            post_entry(
                db,
                "2026-02-02",
                "MAIN",
                "Legacy COGS & Opex",
                [
                    {"account_code": "5000", "debit": "1200.00"},
                    {"account_code": "5100", "debit": "800.00"},
                    {"account_code": "1000", "credit": "2000.00"},
                ],
            )

            # Confirm this DB truly has NO SMB sidecar tables
            con = open_ledger_ro(db)
            try:
                self.assertFalse(has_smb_schema(con))
            finally:
                con.close()

            orig_bytes = db.read_bytes()

            pnl = profit_and_loss(db, start_date="2026-01-01", end_date="2026-12-31")
            self.assertFalse(pnl["has_smb_schema"])
            self.assertEqual(pnl["total_income_cents"], 5000_00)
            self.assertEqual(pnl["total_cogs_cents"], 1200_00)
            self.assertEqual(pnl["total_operating_expenses_cents"], 800_00)
            self.assertEqual(pnl["book_net_income_cents"], 3000_00)

            bs = balance_sheet(db, as_of="2026-12-31")
            self.assertFalse(bs["has_smb_schema"])
            self.assertTrue(bs["balanced"])
            self.assertEqual(bs["prior_years_retained_earnings_cents"], 10000_00)
            self.assertEqual(bs["current_year_net_income_cents"], 3000_00)
            self.assertEqual(bs["total_assets_cents"], 13000_00)

            lead = schedule_c_lead_sheet(db, tax_year=2026)  # type: ignore[arg-type]
            self.assertFalse(lead["has_smb_schema"])
            self.assertEqual(lead["line_31_tentative_profit_cents"], 3000_00)

            gl = general_ledger_detail(db, start_date="2026-01-01", end_date="2026-12-31")  # type: ignore[arg-type]
            self.assertFalse(gl["has_smb_schema"])
            self.assertEqual(gl["entry_count"], 2)

            ws_1099 = compute_1099_nec_worksheet(db, tax_year=2026)
            self.assertFalse(ws_1099["has_smb_schema"])
            self.assertEqual(ws_1099["vendors"], [])

            ask_md = export_ask_client_sheet(db, fmt="markdown")
            self.assertIn("No open client questions", ask_md)

            est = estimate_1040_es_safe_harbor(db, tax_year=2026)  # type: ignore[arg-type]
            self.assertFalse(est["has_smb_schema"])
            self.assertEqual(est["ytd_schedule_c_profit_cents"], 3000_00)

            # Strictly read-only: DB bytes untouched
            self.assertEqual(db.read_bytes(), orig_bytes)


class TestYearEndCpaPacket(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)
        self.slug = "binder-client"
        create_workspace(
            self.slug,
            "Binder Client LLC",
            tax_year=2026,
            industry="Software Consulting",
            ein_last4="7732",
            data_dir=self.data_dir,
        )
        self.db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db
        self.chk = add_bank_account(
            self.slug, account_code="1010", institution="Mercury", last4="4455", kind="checking", data_dir=self.data_dir
        )
        self.doc = store_source_document(self.slug, b"date,desc,amt\n", "jan.csv", data_dir=self.data_dir)

        post_entry(
            self.db,
            "2026-02-15",
            "MAIN",
            "Client invoice",
            [{"account_code": "1010", "debit": "50000.00"}, {"account_code": "4010", "credit": "50000.00"}],
        )
        post_entry(
            self.db,
            "2026-03-10",
            "MAIN",
            "Client dinner",
            [{"account_code": "6242", "debit": "400.00"}, {"account_code": "1010", "credit": "400.00"}],
        )
        e_sub = post_entry(
            self.db,
            "2026-04-01",
            "MAIN",
            "Contractor ACH",
            [{"account_code": "6110", "debit": "2500.00"}, {"account_code": "1010", "credit": "2500.00"}],
        )
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            # Formula injection test inside vendor name!
            vid = _insert_vendor(con, name="=EVIL_SUBCONTRACTOR", w9_status="missing")
            con.execute(
                "INSERT INTO entry_links(entry_id, vendor_id, link_type, created_at) VALUES (?, ?, 'manual', '2026-04-01T00:00:00Z')",
                (e_sub["entry_id"], vid),
            )
            batch_id, _ = _insert_batch_and_txn(
                con,
                bank_account_id=self.chk["id"],
                source_document_id=self.doc["id"],
                txn_date="2026-04-05",
                raw_description="MYSTERY CHECK #99",
                norm_payee="CHECK 99",
                signed_cents=-300_00,
                fingerprint="pkt-ask-1",
                status="ask_client",
                client_question="Who was Check #99 paid to?",
            )
            chain_now = verify_chain(self.db)
            con.execute(
                """
                INSERT INTO recon_statements(
                    bank_account_id, batch_id, period_start, period_end,
                    opening_cents, closing_cents, gl_closing_cents, variance_cents,
                    status, head_hash, reconciled_by, note, reconciled_at
                ) VALUES (?, ?, '2026-01-01', '2026-04-30', 0, 4710000, 4710000, 0, 'reconciled', ?, 'cpa', 'Tied out', '2026-05-01T00:00:00Z')
                """,
                (self.chk["id"], batch_id, chain_now["head_hash"]),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        set_period_lock(self.db, "hard_lock", "2026-12-31", "Year-end sign-off")

    def tearDown(self):
        self.td.cleanup()

    def test_build_year_end_packet_contents_manifest_perms_and_determinism(self):
        res1 = build_year_end_packet(self.slug, tax_year=2026, data_dir=self.data_dir)
        zip_path = Path(res1["output_path"])
        expected_path = (
            resolve_workspace_paths(self.slug, data_dir=self.data_dir).exports_dir
            / f"{self.slug}_ty2026_cpa_packet.zip"
        )
        self.assertEqual(zip_path, expected_path)
        self.assertTrue(zip_path.is_file())

        # Verify 0600 permissions on Unix
        if os.name == "posix":
            mode = stat.S_IMODE(zip_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

        expected_members = [
            "00_COVER_AND_INTEGRITY.md",
            "01_SCHEDULE_C_LEAD_SHEET.csv",
            "01_SCHEDULE_C_LEAD_SHEET.md",
            "02_PROFIT_AND_LOSS.md",
            "03_BALANCE_SHEET.md",
            "03b_CASH_FLOW_DIRECT.md",
            "04_TRIAL_BALANCE.md",
            "05_GENERAL_LEDGER.csv",
            "06_RECONCILIATIONS.json",
            "07_1099_NEC_WORKSHEET.csv",
            "08_OPEN_CLIENT_QUESTIONS.md",
            "09_LEDGER.beancount",
            "10_WORKPAPERS.xlsx",
            "POSITIONS.md",
            "MANIFEST.json",
        ]

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            self.assertEqual(names, expected_members)

            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertEqual(manifest["slug"], self.slug)
            self.assertEqual(manifest["tax_year"], 2026)
            self.assertEqual(manifest["schema_version"], 2)
            self.assertTrue(manifest["chain_valid"])
            self.assertEqual(manifest["ledger_head_hash"], verify_chain(self.db)["head_hash"])

            # Every included workpaper file SHA-256 & byte size must match MANIFEST.json!
            manifest_files = manifest["files"]
            self.assertEqual([f["filename"] for f in manifest_files], sorted(expected_members[:-1]))
            for entry in manifest_files:
                raw = zf.read(entry["filename"])
                self.assertEqual(len(raw), entry["byte_size"])
                self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["sha256"])

            # Verify formula injection neutralization inside 07_1099_NEC_WORKSHEET.csv
            csv_1099 = zf.read("07_1099_NEC_WORKSHEET.csv").decode("utf-8")
            rows_1099 = list(csv.DictReader(io.StringIO(csv_1099)))
            self.assertEqual(rows_1099[0]["vendor_name"], "'=EVIL_SUBCONTRACTOR")

            # Verify Cover contains period lock & chain head hash
            cover = zf.read("00_COVER_AND_INTEGRITY.md").decode("utf-8")
            self.assertIn("hard_lock", cover)
            self.assertIn(manifest["ledger_head_hash"], cover)

            # Verify Reconciliations JSON includes reconciled statement
            recon_data = json.loads(zf.read("06_RECONCILIATIONS.json").decode("utf-8"))
            self.assertEqual(len(recon_data["reconciliations"]), 1)
            self.assertEqual(recon_data["reconciliations"][0]["status"], "reconciled")

            # Verify Open Client Questions included
            ask_md = zf.read("08_OPEN_CLIENT_QUESTIONS.md").decode("utf-8")
            self.assertIn("Who was Check #99 paid to?", ask_md)

        # Determinism check: rebuilding yields identical packet_sha256
        res2 = build_year_end_packet(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(res1["packet_sha256"], res2["packet_sha256"])


if __name__ == "__main__":
    unittest.main()
