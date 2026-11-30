"""
Tests for LocalCPA v0.4.0 Milestone 3:
  - Direct-Method Statement of Cash Flows (`cash_flow_direct` in `reports.py`)
  - CLI (`smb cash-flow`), HTTP (`GET /api/smb/reports/cash-flow`), `SMB_ASK_TOOLS` (<= 8 tools),
    and Year-End `.zip` packet (`03b_CASH_FLOW_DIRECT.md`)
  - Institutional `calc_tax1040` tool routing & small-model nudge in `web.py`
"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from local_cpa.cli import main as cli_main
from local_cpa.ledger import post_entry
from local_cpa.packet import build_year_end_packet
from local_cpa.reports import cash_flow_direct
from local_cpa.smb_chat_tools import SMB_ASK_TOOLS, dispatch_smb_ask_tool
from local_cpa.web import (
    _openai_tool_schemas,
    _select_institutional_tools,
    create_server,
    run_local_llm_chat,
)
from local_cpa.workspaces import create_workspace, resolve_workspace_paths


class TestV04M3CashFlowAndRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.slug = "cf-client"
        create_workspace(
            self.slug,
            display_name="Cash Flow Test LLC",
            tax_year=2026,
            filing_status="single",
            data_dir=self.data_dir,
        )
        self.db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db

        # 2025 Opening cash balance: $10,000.00 in 1010 Checking
        post_entry(
            self.db,
            "2025-12-31",
            "MAIN",
            "Opening cash balance",
            [
                {"account_code": "1010", "debit": "10000.00"},
                {"account_code": "3000", "credit": "10000.00"},
            ],
        )

        # 2026 Operating inflow (Stripe gross-up split: +$2,000 receipts, -$58 fees => +$1,942 cash)
        post_entry(
            self.db,
            "2026-02-10",
            "MAIN",
            "Stripe net payout gross-up",
            [
                {"account_code": "1010", "debit": "1942.00"},
                {"account_code": "6272", "debit": "58.00"},
                {"account_code": "4010", "credit": "2000.00"},
            ],
        )

        # 2026 Operating outflow: Supplies -$400.00
        post_entry(
            self.db,
            "2026-03-05",
            "MAIN",
            "Home Depot supplies",
            [
                {"account_code": "6220", "debit": "400.00"},
                {"account_code": "1010", "credit": "400.00"},
            ],
        )

        # 2026 Non-cash entry: Credit card purchase $250.00 (no cash account touched)
        post_entry(
            self.db,
            "2026-03-10",
            "MAIN",
            "Adobe CC on card",
            [
                {"account_code": "6271", "debit": "250.00"},
                {"account_code": "2110", "credit": "250.00"},
            ],
        )

        # 2026 Operating outflow: Pay credit card from checking -$250.00
        post_entry(
            self.db,
            "2026-03-20",
            "MAIN",
            "Credit card payment",
            [
                {"account_code": "2110", "debit": "250.00"},
                {"account_code": "1010", "credit": "250.00"},
            ],
        )

        # 2026 Investing outflow: Equipment purchase -$3,000.00
        post_entry(
            self.db,
            "2026-04-01",
            "MAIN",
            "Purchase commercial pipe cutter",
            [
                {"account_code": "1500", "debit": "3000.00"},
                {"account_code": "1010", "credit": "3000.00"},
            ],
        )

        # 2026 Financing inflow: Owner contribution +$5,000.00
        post_entry(
            self.db,
            "2026-05-01",
            "MAIN",
            "Owner capital contribution",
            [
                {"account_code": "1010", "debit": "5000.00"},
                {"account_code": "3100", "credit": "5000.00"},
            ],
        )

        # 2026 Mixed Financing + Operating split: Loan payment ($800 principal + $100 interest = $900 cash)
        post_entry(
            self.db,
            "2026-06-01",
            "MAIN",
            "Equipment loan payment",
            [
                {"account_code": "2500", "debit": "800.00"},
                {"account_code": "6162", "debit": "100.00"},
                {"account_code": "1010", "credit": "900.00"},
            ],
        )

        # 2026 Financing outflow: Owner draw -$1,200.00
        post_entry(
            self.db,
            "2026-07-01",
            "MAIN",
            "Owner draw",
            [
                {"account_code": "3200", "debit": "1200.00"},
                {"account_code": "1010", "credit": "1200.00"},
            ],
        )

        # 2026 Internal cash-to-cash transfer: Checking -> Savings $1,500.00 (net cash change = $0.00)
        post_entry(
            self.db,
            "2026-08-01",
            "MAIN",
            "Transfer to savings",
            [
                {"account_code": "1020", "debit": "1500.00"},
                {"account_code": "1010", "credit": "1500.00"},
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cash_flow_direct_exact_cent_tie_out(self) -> None:
        cf = cash_flow_direct(
            self.slug,
            start_date="2026-01-01",
            end_date="2026-12-31",
            data_dir=self.data_dir,
        )
        # Expected exact cents:
        # Opening Cash: $10,000.00 (1,000,000)
        # Operating: +2000 (4010) - 58 (6272) - 400 (6220) - 250 (2110) - 100 (6162) = +$1,192.00 (119,200)
        # Investing: -3000 (1500) = -$3,000.00 (-300,000)
        # Financing: +5000 (3100) - 800 (2500) - 1200 (3200) = +$3,000.00 (+300,000)
        # Net Change: +1,192 - 3,000 + 3,000 = +$1,192.00 (119,200)
        # Ending Cash: $10,000.00 + $1,192.00 = $11,192.00 (1,119,200)
        self.assertEqual(cf["opening_cash_cents"], 10000_00)
        self.assertEqual(cf["net_cash_operating_cents"], 1192_00)
        self.assertEqual(cf["net_cash_investing_cents"], -3000_00)
        self.assertEqual(cf["net_cash_financing_cents"], 3000_00)
        self.assertEqual(cf["net_change_in_cash_cents"], 1192_00)
        self.assertEqual(cf["ending_cash_cents"], 11192_00)
        self.assertEqual(cf["computed_ending_cash_cents"], 11192_00)
        self.assertEqual(cf["variance_cents"], 0)
        self.assertTrue(cf["reconciles"])
        self.assertEqual(cf["internal_cash_transfers_excluded_count"], 1)
        self.assertEqual(cf["non_cash_activity_entry_count"], 1)

    def test_smb_ask_tools_budget_and_dispatch(self) -> None:
        self.assertLessEqual(len(SMB_ASK_TOOLS), 8)
        schema_chars = len(json.dumps(SMB_ASK_TOOLS))
        # Rough upper bound (< 900 tokens ~ < 3600 chars)
        self.assertLess(schema_chars, 3600)
        res = dispatch_smb_ask_tool(
            "smb_cash_flow_direct",
            {"start_date": "2026-01-01", "end_date": "2026-12-31", "slug": "ignored-evil-slug"},
            slug=self.slug,
            data_dir=self.data_dir,
        )
        self.assertTrue(res["reconciles"])
        self.assertEqual(res["opening_cash"], "$10,000.00")
        self.assertEqual(res["ending_cash"], "$11,192.00")
        self.assertEqual(res["net_cash_operating"], "$1,192.00")

    def test_cli_http_and_packet_cash_flow(self) -> None:
        # CLI
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            cli_main([
                "smb", "--data-dir", str(self.data_dir),
                "cash-flow", "--slug", self.slug, "--tax-year", "2026",
            ])
        cli_out = json.loads(buf.getvalue())
        self.assertTrue(cli_out["reconciles"])
        self.assertEqual(cli_out["ending_cash_cents"], 11192_00)

        # Packet
        pkt = build_year_end_packet(self.slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            self.assertIn("03b_CASH_FLOW_DIRECT.md", zf.namelist())
            cf_md = zf.read("03b_CASH_FLOW_DIRECT.md").decode("utf-8")
            self.assertIn("$11,192.00", cf_md)
            self.assertIn("RECONCILED", cf_md)

        # HTTP
        srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
        port = srv.server_address[1]
        token = srv.session_token
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}/api/smb/reports/cash-flow?slug={self.slug}&tax_year=2026"
            req = urllib.request.Request(url, headers={"X-LocalCPA-Token": token})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["reconciles"])
            self.assertEqual(body["ending_cash_cents"], 11192_00)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_institutional_calc_tax1040_routing_and_nudge(self) -> None:
        all_tools = _openai_tool_schemas(allow_ledger_writes=False)
        prompts = [
            "For Tax Year 2026, calculate the exact federal ordinary-income bracket tax for a Single filer with Taxable Income of $112,400 (no capital gains or credits).",
            "Compute Form 1040 tax for a Married Filing Jointly couple with Taxable Income of $265,000.",
            "What is the 2025 ordinary-income bracket tax on $78,500 Taxable Income for Head of Household?",
        ]
        for q in prompts:
            selected = _select_institutional_tools(q, all_tools, max_tools=10)
            names = [t["function"]["name"] for t in selected]
            self.assertEqual(names[0], "calc_tax1040", f"calc_tax1040 should be ranked #1 for: {q}")

        # Verify run_local_llm_chat injects the mandatory Form 1040 routing nudge
        captured_payloads = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": "Done."}}]
                }).encode("utf-8")

        class _FakeOpener:
            def open(self, req, timeout=180):
                captured_payloads.append(json.loads(req.data.decode("utf-8")))
                return _FakeResp()

        with patch("local_cpa.web._build_strict_loopback_opener", return_value=_FakeOpener()):
            run_local_llm_chat(
                "http://127.0.0.1:8080/v1",
                "qwen3:8b",
                prompts[0],
                tool_scope="institutional",
            )
        self.assertEqual(len(captured_payloads), 1)
        sys_msg = captured_payloads[0]["messages"][0]["content"]
        self.assertIn("MANDATORY TOOL ROUTING", sys_msg)
        self.assertIn("calc_tax1040", sys_msg)


if __name__ == "__main__":
    unittest.main()
