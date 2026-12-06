"""
Tests for Wave 4: Non-Calendar Fiscal Years, Deterministic Year-Over-Year Roll-Forward,
and Wave 3B Client Q&A Web Routes.
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from local_cpa import cli
from local_cpa.agent_mcp import (
    SMB_AGENT_DRAFT_TOOLS,
    SMB_AGENT_FINALIZE_TOOLS,
    handle_smb_agent_tool_call,
)
from local_cpa.client_qa import import_client_answers, list_client_qa_history
from local_cpa.ledger import post_entry, verify_chain
from local_cpa.reports import (
    balance_sheet,
    cash_flow_direct,
    entity_lead_sheet,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from local_cpa.review import flag_ask_client, get_review_queue, list_rules, upsert_rule, upsert_vendor
from local_cpa.roll_forward import roll_forward_workspace
from local_cpa.schema_smb import set_period_lock
from local_cpa.smb_intake import import_bank_csv
from local_cpa.web import create_server
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    get_workspace,
    get_workspace_fiscal_period,
    list_bank_accounts,
    open_firm_db,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)


def _http_json(
    opener: urllib.request.OpenerDirector,
    base: str,
    path: str,
    token: str,
    body=None,
):
    headers = {"X-LocalCPA-Token": token}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with opener.open(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestNonCalendarFiscalYear(unittest.TestCase):
    def test_non_calendar_fiscal_year_reports_and_shift(self):
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            ws = create_workspace(
                "may-fy-corp",
                "May Fiscal Corp",
                template="s-corp-1120s",
                tax_year=2026,
                fiscal_year_start="2025-05-01",
                fiscal_year_end="2026-04-30",
                data_dir=ddir,
            )
            self.assertEqual(ws["fiscal_year_start"], "2025-05-01")
            self.assertEqual(ws["fiscal_year_end"], "2026-04-30")

            loaded = get_workspace("may-fy-corp", data_dir=ddir)
            self.assertEqual(
                get_workspace_fiscal_period(loaded),
                ("2025-05-01", "2026-04-30"),
            )
            self.assertEqual(
                get_workspace_fiscal_period(loaded, tax_year=2027),
                ("2026-05-01", "2027-04-30"),
            )

            # Validation errors: start >= end or only one bound provided
            with self.assertRaises(ValueError):
                create_workspace(
                    "bad-fy-1",
                    "Bad FY 1",
                    tax_year=2026,
                    fiscal_year_start="2026-05-01",
                    fiscal_year_end="2026-04-30",
                    data_dir=ddir,
                )
            with self.assertRaises(ValueError):
                create_workspace(
                    "bad-fy-2",
                    "Bad FY 2",
                    tax_year=2026,
                    fiscal_year_start="2025-05-01",
                    data_dir=ddir,
                )

            paths = resolve_workspace_paths("may-fy-corp", data_dir=ddir)
            # Post entries spanning both calendar years inside FY 2025-05-01..2026-04-30
            post_entry(
                paths.books_db,
                entry_date="2025-06-15",
                fund_code="MAIN",
                description="FY26 Q1 Revenue",
                lines=[
                    {"account_code": "1010", "debit": "10000.00"},
                    {"account_code": "4010", "credit": "10000.00"},
                ],
            )
            post_entry(
                paths.books_db,
                entry_date="2026-02-10",
                fund_code="MAIN",
                description="FY26 Q4 Rent Expense",
                lines=[
                    {"account_code": "6110", "debit": "2500.00"},
                    {"account_code": "1010", "credit": "2500.00"},
                ],
            )
            # Entry outside fiscal year (before start) should go to prior_years_retained_earnings
            post_entry(
                paths.books_db,
                entry_date="2025-04-15",
                fund_code="MAIN",
                description="Prior FY Revenue",
                lines=[
                    {"account_code": "1010", "debit": "1000.00"},
                    {"account_code": "4010", "credit": "1000.00"},
                ],
            )

            # Reports with omitted start_date/end_date/as_of must respect 2025-05-01..2026-04-30
            pnl = profit_and_loss("may-fy-corp", data_dir=ddir)
            self.assertEqual(pnl["start_date"], "2025-05-01")
            self.assertEqual(pnl["end_date"], "2026-04-30")
            self.assertEqual(pnl["total_income_cents"], 1_000_000)
            self.assertEqual(pnl["total_expenses_cents"], 250_000)
            self.assertEqual(pnl["book_net_income_cents"], 750_000)

            bs = balance_sheet("may-fy-corp", data_dir=ddir)
            self.assertEqual(bs["as_of"], "2026-04-30")
            self.assertEqual(bs["fiscal_year_start"], "2025-05-01")
            self.assertEqual(bs["prior_years_retained_earnings_cents"], 100_000)
            self.assertEqual(bs["current_year_net_income_cents"], 750_000)
            self.assertEqual(bs["total_assets_cents"], 850_000)
            self.assertTrue(bs["balanced"])
            self.assertEqual(bs["difference_cents"], 0)

            cf = cash_flow_direct("may-fy-corp", data_dir=ddir)
            self.assertEqual(cf["start_date"], "2025-05-01")
            self.assertEqual(cf["end_date"], "2026-04-30")
            self.assertEqual(cf["opening_cash_cents"], 100_000)
            self.assertEqual(cf["ending_cash_cents"], 850_000)
            self.assertTrue(cf["reconciles"])

            lead = entity_lead_sheet("may-fy-corp", data_dir=ddir)
            self.assertEqual(lead["start_date"], "2025-05-01")
            self.assertEqual(lead["end_date"], "2026-04-30")
            self.assertEqual(lead["line_21_ordinary_income_cents"], 750_000)

            # Roll forward should shift fiscal year by +1 year -> 2026-05-01..2027-04-30
            rf = roll_forward_workspace("may-fy-corp", data_dir=ddir)
            self.assertEqual(rf["target_slug"], "may-fy-corp-ty2027")
            self.assertEqual(rf["target_tax_year"], 2027)
            self.assertEqual(rf["fiscal_year_start"], "2026-05-01")
            self.assertEqual(rf["fiscal_year_end"], "2027-04-30")
            self.assertEqual(rf["closing_equity_account"], "3100")  # S-Corp Retained Earnings / AAA
            self.assertEqual(rf["net_income_closed_cents"], 850_000)  # prior + current P&L closed
            self.assertTrue(rf["balance_sheet_balanced"])
            self.assertTrue(rf["chain_valid"])

            tgt_bs = balance_sheet("may-fy-corp-ty2027", data_dir=ddir)
            self.assertTrue(tgt_bs["balanced"])
            self.assertEqual(tgt_bs["total_assets_cents"], 850_000)
            self.assertEqual(tgt_bs["total_posted_equity_cents"], 850_000)
            self.assertEqual(tgt_bs["current_year_net_income_cents"], 0)

    def test_legacy_firm_db_alter_table_migration(self):
        with tempfile.TemporaryDirectory() as td:
            firm_db = Path(td) / "firm" / "firm.sqlite"
            firm_db.parent.mkdir(parents=True, exist_ok=True)
            # Create a pre-Wave4 workspaces_registry without fiscal_year_start/end
            con = sqlite3.connect(firm_db)
            con.execute(
                """
                CREATE TABLE workspaces_registry (
                    slug TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    template TEXT NOT NULL,
                    tax_year INTEGER NOT NULL,
                    filing_status TEXT NOT NULL DEFAULT 'single',
                    industry TEXT NOT NULL DEFAULT '',
                    ein_last4 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                """
                INSERT INTO workspaces_registry(
                    slug, display_name, template, tax_year, created_at, updated_at
                ) VALUES ('legacy-co', 'Legacy Co', 'schedule-c-cash', 2025, '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z')
                """
            )
            con.commit()
            con.close()

            fcon = open_firm_db(firm_db)
            try:
                cols = {r[1] for r in fcon.execute("PRAGMA table_info(workspaces_registry)").fetchall()}
                self.assertIn("fiscal_year_start", cols)
                self.assertIn("fiscal_year_end", cols)
            finally:
                fcon.close()

            ws = get_workspace("legacy-co", data_dir=Path(td))
            self.assertEqual(ws["fiscal_year_start"], "2025-01-01")
            self.assertEqual(ws["fiscal_year_end"], "2025-12-31")


class TestFullRollForwardWorkflow(unittest.TestCase):
    def _seed_source_workspace(self, ddir: Path, slug: str = "acme-ty2026") -> None:
        create_workspace(
            slug,
            "Acme Consulting LLC",
            template="schedule-c-cash",
            tax_year=2026,
            filing_status="mfj",
            industry="Consulting",
            ein_last4="4321",
            data_dir=ddir,
        )
        ba = add_bank_account(
            slug,
            account_code="1010",
            institution="Chase",
            last4="9901",
            kind="checking",
            opening_balance_cents=500_000,  # $5,000.00
            opening_date="2026-01-01",
            data_dir=ddir,
        )
        add_bank_account(
            slug,
            account_code="2110",
            institution="Amex",
            last4="1008",
            kind="credit_card",
            opening_balance_cents=100_000,  # $1,000.00 liability
            opening_date="2026-01-01",
            data_dir=ddir,
        )

        # Add a custom Chart of Accounts row
        con = open_workspace_ledger(slug, data_dir=ddir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO accounts(code, name, acct_type, normal_side, gasb34_class) "
                "VALUES ('6285', 'Custom AI Tooling', 'EXPENSE', 'DR', 'operating')"
            )
            con.execute("COMMIT")
        finally:
            con.close()

        # Add vendor + payee alias + active client rule
        v = upsert_vendor(
            slug,
            name="Cloud Nine Hosting",
            tax_classification="c_corp",
            w9_status="exempt",
            default_account_code="6271",
            data_dir=ddir,
        )
        con = open_workspace_ledger(slug, data_dir=ddir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO payee_aliases(norm_payee, vendor_id) VALUES (?, ?)",
                ("CLOUD NINE HOSTING", v["id"]),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        upsert_rule(
            slug,
            pattern="CLOUD NINE",
            match_type="contains",
            target_account_code="6271",
            vendor_id=v["id"],
            data_dir=ddir,
        )

        # Import a bank txn and attach a client_qa record
        csv_bytes = (
            b"Date,Description,Amount\n"
            b"2026-03-10,MYSTERY VENDOR LLC,-450.00\n"
        )
        import_bank_csv(
            slug,
            ba["id"],
            csv_bytes,
            "mar_2026.csv",
            opening_balance_cents=500_000,
            closing_balance_cents=455_000,
            data_dir=ddir,
        )
        q = get_review_queue(slug, data_dir=ddir)
        tid = q["groups"][0]["bank_txn_ids"][0]
        flag_ask_client(slug, [tid], "What was this $450 charge for?", data_dir=ddir)
        qa_csv = f"staged_id,payee_key,client_answer,suggested_account_hint\n{tid},MYSTERY VENDOR LLC,Annual domain renewal,6271\n"
        import_client_answers(slug, qa_csv, data_dir=ddir)

        # Post revenue, expense, and liability payment to GL
        paths = resolve_workspace_paths(slug, data_dir=ddir)
        post_entry(
            paths.books_db,
            entry_date="2026-04-01",
            fund_code="MAIN",
            description="Client Retainer Revenue",
            lines=[
                {"account_code": "1010", "debit": "12000.00"},
                {"account_code": "4010", "credit": "12000.00"},
            ],
        )
        post_entry(
            paths.books_db,
            entry_date="2026-05-01",
            fund_code="MAIN",
            description="Custom AI Tooling Expense",
            lines=[
                {"account_code": "6285", "debit": "3000.00"},
                {"account_code": "1010", "credit": "3000.00"},
            ],
        )

    def test_roll_forward_carries_balances_rules_banks_coa_qa_and_verifies_chain(self):
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            self._seed_source_workspace(ddir, "acme-ty2026")

            # require_closed=True should fail before period lock
            with self.assertRaises(ValueError):
                roll_forward_workspace("acme-ty2026", require_closed=True, data_dir=ddir)

            # Lock through 2026-12-31
            src_paths = resolve_workspace_paths("acme-ty2026", data_dir=ddir)
            set_period_lock(src_paths.books_db, "hard_lock", "2026-12-31", "Year-end close")

            res = roll_forward_workspace("acme-ty2026", require_closed=True, data_dir=ddir)
            self.assertEqual(res["source_slug"], "acme-ty2026")
            self.assertEqual(res["target_slug"], "acme-ty2027")
            self.assertEqual(res["target_tax_year"], 2027)
            self.assertEqual(res["fiscal_year_start"], "2027-01-01")
            self.assertEqual(res["fiscal_year_end"], "2027-12-31")
            self.assertIsNotNone(res["opening_entry_id"])
            self.assertEqual(res["closing_equity_account"], "3000")
            # Revenue $12,000 - Expense $3,000 = $9,000.00 net income closed
            self.assertEqual(res["net_income_closed_cents"], 900_000)
            self.assertEqual(res["carried_accounts"], 1)  # 6285 Custom AI Tooling
            self.assertEqual(res["carried_bank_accounts"], 2)  # 1010 + 2110
            self.assertEqual(res["carried_rules"], 1)
            self.assertEqual(res["carried_qa_count"], 1)
            self.assertTrue(res["balance_sheet_balanced"])
            self.assertTrue(res["chain_valid"])

            # Verify target ledger hash chain directly
            tgt_paths = resolve_workspace_paths("acme-ty2027", data_dir=ddir)
            chain = verify_chain(tgt_paths.books_db)
            self.assertTrue(chain["valid"])
            self.assertEqual(chain["head_hash"], res["head_hash"])

            # Verify opening Balance Sheet in target:
            # Assets: 1010 = 5000 + 12000 - 3000 = $14,000.00
            # Liabilities: 2110 = $1,000.00
            # Equity: 3000 = (5000 - 1000) + 9000 = $13,000.00
            tgt_bs = balance_sheet("acme-ty2027", as_of="2027-01-01", data_dir=ddir)
            self.assertTrue(tgt_bs["balanced"])
            self.assertEqual(tgt_bs["difference_cents"], 0)
            self.assertEqual(tgt_bs["total_assets_cents"], 1_400_000)
            self.assertEqual(tgt_bs["total_liabilities_cents"], 100_000)
            self.assertEqual(tgt_bs["total_posted_equity_cents"], 1_300_000)
            self.assertEqual(tgt_bs["current_year_net_income_cents"], 0)

            # Verify bank accounts, rules, payee_aliases, custom COA, and client_qa carried forward
            tgt_banks = list_bank_accounts("acme-ty2027", data_dir=ddir)
            self.assertEqual([b["account_code"] for b in tgt_banks], ["1010", "2110"])
            self.assertEqual(tgt_banks[0]["institution"], "Chase")
            self.assertEqual(tgt_banks[1]["last4"], "1008")

            tgt_rules = list_rules("acme-ty2027", include_firm=False, data_dir=ddir)
            self.assertEqual(len(tgt_rules), 1)
            self.assertEqual(tgt_rules[0]["pattern"], "CLOUD NINE")

            tgt_qa = list_client_qa_history("acme-ty2027", data_dir=ddir)
            self.assertEqual(len(tgt_qa), 1)
            self.assertEqual(tgt_qa[0]["client_answer"], "Annual domain renewal")
            self.assertEqual(tgt_qa[0]["tax_year"], 2026)

            tcon = open_workspace_ledger_ro("acme-ty2027", data_dir=ddir)
            try:
                custom_acct = tcon.execute("SELECT name FROM accounts WHERE code = '6285'").fetchone()
                self.assertIsNotNone(custom_acct)
                self.assertEqual(custom_acct["name"], "Custom AI Tooling")
                alias = tcon.execute(
                    "SELECT norm_payee FROM payee_aliases WHERE norm_payee = 'CLOUD NINE HOSTING'"
                ).fetchone()
                self.assertIsNotNone(alias)
            finally:
                tcon.close()


class TestCLIWebAndMCPWiring(unittest.TestCase):
    def test_cli_init_client_fiscal_year_and_roll_forward(self):
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.main(
                    [
                        "smb",
                        "init-client",
                        "--data-dir",
                        str(ddir),
                        "--slug",
                        "cli-fy-client",
                        "--name",
                        "CLI FY Client",
                        "--tax-year",
                        "2026",
                        "--fiscal-year-start",
                        "2025-07-01",
                        "--fiscal-year-end",
                        "2026-06-30",
                    ]
                )
            init_out = json.loads(buf.getvalue())
            self.assertEqual(init_out["fiscal_year_start"], "2025-07-01")
            self.assertEqual(init_out["fiscal_year_end"], "2026-06-30")

            # Post a journal entry in FY26
            paths = resolve_workspace_paths("cli-fy-client", data_dir=ddir)
            post_entry(
                paths.books_db,
                entry_date="2025-10-15",
                fund_code="MAIN",
                description="Service Revenue",
                lines=[
                    {"account_code": "1010", "debit": "4000.00"},
                    {"account_code": "4010", "credit": "4000.00"},
                ],
            )

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                cli.main(
                    [
                        "smb",
                        "roll-forward",
                        "--data-dir",
                        str(ddir),
                        "--slug",
                        "cli-fy-client",
                    ]
                )
            rf_out = json.loads(buf2.getvalue())
            self.assertEqual(rf_out["target_slug"], "cli-fy-client-ty2027")
            self.assertEqual(rf_out["fiscal_year_start"], "2026-07-01")
            self.assertEqual(rf_out["fiscal_year_end"], "2027-06-30")
            self.assertEqual(rf_out["net_income_closed_cents"], 400_000)
            self.assertTrue(rf_out["balance_sheet_balanced"])

    def test_web_roll_forward_and_qa_routes(self):
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            srv = create_server(
                host="127.0.0.1",
                port=0,
                ledger_path=ddir / "legacy.sqlite",
                rag_path=ddir / "rag.sqlite",
                data_dir=ddir,
            )
            port = srv.server_address[1]
            token = srv.session_token
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            try:
                # Create workspace with non-calendar fiscal year over HTTP
                st, ws = _http_json(
                    opener,
                    base,
                    "/api/smb/workspaces",
                    token,
                    {
                        "slug": "web-client",
                        "display_name": "Web Client LLC",
                        "tax_year": 2026,
                        "fiscal_year_start": "2025-05-01",
                        "fiscal_year_end": "2026-04-30",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(ws["fiscal_year_start"], "2025-05-01")

                # Add bank account & import a bank txn for Q&A import test
                ba = add_bank_account(
                    "web-client",
                    account_code="1010",
                    institution="Mercury",
                    last4="5555",
                    kind="checking",
                    opening_balance_cents=200_000,
                    opening_date="2025-05-01",
                    data_dir=ddir,
                )
                import_bank_csv(
                    "web-client",
                    ba["id"],
                    b"Date,Description,Amount\n2025-08-10,BETA LABS INC,-150.00\n",
                    "aug_2025.csv",
                    opening_balance_cents=200_000,
                    closing_balance_cents=185_000,
                    data_dir=ddir,
                )
                q = get_review_queue("web-client", data_dir=ddir)
                tid = q["groups"][0]["bank_txn_ids"][0]
                flag_ask_client("web-client", [tid], "Business expense?", data_dir=ddir)

                # POST /api/smb/qa/import
                qa_csv = f"staged_id,payee_key,client_answer,suggested_account_hint\n{tid},BETA LABS INC,Testing software license,6271\n"
                st, imp_res = _http_json(
                    opener,
                    base,
                    "/api/smb/qa/import",
                    token,
                    {
                        "slug": "web-client",
                        "csv_content": qa_csv,
                        "source_filename": "answers.csv",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(imp_res["imported_count"], 1)
                qa_id = imp_res["qa_ids"][0]

                # POST /api/smb/qa/promote
                st, prom_res = _http_json(
                    opener,
                    base,
                    "/api/smb/qa/promote",
                    token,
                    {
                        "slug": "web-client",
                        "qa_id": qa_id,
                        "account_code": "6271",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(prom_res["account_code"], "6271")

                # GET /api/smb/qa/history
                st, hist_res = _http_json(
                    opener,
                    base,
                    "/api/smb/qa/history?slug=web-client",
                    token,
                )
                self.assertEqual(st, 200)
                self.assertEqual(hist_res["count"], 1)
                self.assertEqual(hist_res["history"][0]["promoted_rule_id"], prom_res["promoted_rule_id"])

                # POST /api/smb/roll-forward (without CSRF token -> 403)
                req_no_csrf = urllib.request.Request(
                    base + "/api/smb/roll-forward",
                    data=json.dumps({"source_slug": "web-client"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_no_csrf, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                # POST /api/smb/roll-forward (with CSRF token -> 200)
                st, rf_res = _http_json(
                    opener,
                    base,
                    "/api/smb/roll-forward",
                    token,
                    {"source_slug": "web-client"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(rf_res["target_slug"], "web-client-ty2027")
                self.assertEqual(rf_res["fiscal_year_start"], "2026-05-01")
                self.assertEqual(rf_res["fiscal_year_end"], "2027-04-30")
                self.assertEqual(rf_res["carried_qa_count"], 1)
                self.assertEqual(rf_res["carried_rules"], 1)
                self.assertTrue(rf_res["balance_sheet_balanced"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_mcp_smb_roll_forward(self):
        self.assertNotIn("smb_roll_forward", SMB_AGENT_DRAFT_TOOLS)
        self.assertIn("smb_roll_forward", SMB_AGENT_FINALIZE_TOOLS)
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            handle_smb_agent_tool_call(
                "smb_create_workspace",
                {
                    "slug": "mcp-fy",
                    "display_name": "MCP Fiscal LLC",
                    "tax_year": 2026,
                    "fiscal_year_start": "2025-05-01",
                    "fiscal_year_end": "2026-04-30",
                },
                data_dir=ddir,
            )
            paths = resolve_workspace_paths("mcp-fy", data_dir=ddir)
            post_entry(
                paths.books_db,
                entry_date="2025-11-01",
                fund_code="MAIN",
                description="Advisory Fee",
                lines=[
                    {"account_code": "1010", "debit": "6000.00"},
                    {"account_code": "4010", "credit": "6000.00"},
                ],
            )

            with self.assertRaises(PermissionError):
                handle_smb_agent_tool_call(
                    "smb_roll_forward",
                    {"source_slug": "mcp-fy"},
                    data_dir=ddir,
                    allow_ledger_writes=False,
                )

            rf = handle_smb_agent_tool_call(
                "smb_roll_forward",
                {"source_slug": "mcp-fy"},
                data_dir=ddir,
                allow_ledger_writes=True,
            )
            self.assertEqual(rf["target_slug"], "mcp-fy-ty2027")
            self.assertEqual(rf["fiscal_year_start"], "2026-05-01")
            self.assertEqual(rf["fiscal_year_end"], "2027-04-30")
            self.assertEqual(rf["net_income_closed_cents"], 600_000)
            self.assertTrue(rf["balance_sheet_balanced"])
            self.assertTrue(rf["chain_valid"])


if __name__ == "__main__":
    unittest.main()
