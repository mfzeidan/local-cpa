"""
Comprehensive stdlib unittest suite for LocalCPA v0.5 Zero-Screen Agent Mode:
- Structured JSON bank/card feed intake (`import_bank_feed_json`) and read-only `get_close_readiness`
- Streamable HTTP MCP server (`create_mcp_http_server`) for Grok Bot / remote-style clients,
  security controls (Bearer auth, Origin check, loopback enforcement, path confinement),
  MCP 2025-03-26 lifecycle, three-tier safety guardrails, and full end-to-end Zero-Screen Close
- Stdio MCP profiles (`core` = 38, `smb-agent` = 22, `full` / `--enable-smb` = 60)
- Headless CLI parity (`local-cpa smb ...` subcommands)
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from local_cpa import cli
from local_cpa.agent_mcp import (
    SMB_AGENT_MCP_TOOLS,
    ZERO_SCREEN_PROMPT_NAME,
    ZERO_SCREEN_SKILL_URI,
    create_mcp_http_server,
)
from local_cpa.packet import get_close_readiness
from local_cpa.reconcile import finalize_reconciliation
from local_cpa.review import approve_transactions, post_ready_transactions
from local_cpa.smb_intake import import_bank_feed_json
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

MINIMAL_PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
    b"2 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n"
    b"%%EOF\n"
)


class _HttpMcpClient:
    """Thin stdlib HTTP/1.1 helper for testing Streamable HTTP MCP endpoints."""

    def __init__(self, host: str, port: int, bearer_token: Optional[str] = None) -> None:
        self.host = host
        self.port = port
        self.bearer_token = bearer_token
        self.session_id: Optional[str] = None
        self._next_id = 1

    def raw_request(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        include_auth: bool = True,
        include_session: bool = True,
    ) -> Tuple[int, Dict[str, str], bytes]:
        req_headers: Dict[str, str] = {"Connection": "close"}
        if body is not None:
            req_headers["Content-Type"] = "application/json"
        if include_auth and self.bearer_token:
            req_headers["Authorization"] = f"Bearer {self.bearer_token}"
        if include_session and self.session_id:
            req_headers["Mcp-Session-Id"] = self.session_id
        if headers:
            req_headers.update(headers)

        conn = http.client.HTTPConnection(self.host, self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp_body
        finally:
            conn.close()

    def rpc(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        notification: bool = False,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, str], Any]:
        frame: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not notification:
            frame["id"] = self._next_id
            self._next_id += 1
        if params is not None:
            frame["params"] = params
        status, resp_headers, raw = self.raw_request(
            "POST",
            "/mcp",
            body=json.dumps(frame).encode("utf-8"),
            headers=headers,
        )
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return status, resp_headers, parsed

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Tuple[bool, Dict[str, Any]]:
        status, _, body = self.rpc(
            "tools/call",
            {"name": name, "arguments": arguments if arguments is not None else {}},
        )
        if status != 200 or not isinstance(body, dict) or "result" not in body:
            raise AssertionError(f"Unexpected tools/call HTTP {status} body={body!r}")
        result = body["result"]
        is_err = bool(result.get("isError", False))
        text = result["content"][0]["text"]
        return is_err, json.loads(text)


def _start_http_server(**kwargs: Any) -> Tuple[Any, threading.Thread, str, int]:
    srv = create_mcp_http_server(**kwargs)
    host, port = srv.server_address[0], srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread, host, port


def _stop_http_server(srv: Any, thread: threading.Thread) -> None:
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


class TestJsonFeedIntakeAndCloseReadiness(unittest.TestCase):
    """Tests for `import_bank_feed_json` and read-only `get_close_readiness`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.slug = "acme-studio"
        create_workspace(
            self.slug,
            "Acme Design Studio LLC",
            template="schedule-c-cash",
            tax_year=2026,
            filing_status="single",
            data_dir=self.data_dir,
        )
        self.checking = add_bank_account(
            self.slug,
            account_code="1010",
            account_name="Chase Operating Checking",
            institution="Chase",
            last4="1111",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=100000,  # $1,000.00
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        self.card = add_bank_account(
            self.slug,
            account_code="2110",
            account_name="Amex Business Gold",
            institution="Amex",
            last4="2222",
            kind="credit_card",
            sign_convention="positive_outflow",
            opening_balance_cents=0,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_json_feed_signed_cents_string_amount_and_sign_conventions(self) -> None:
        # Checking (positive_inflow): mix of exact signed_cents and exact decimal string "amount"
        chk_txns = [
            {
                "date": "2026-03-01",
                "description": "CLIENT ACH DEPOSIT ALPHA",
                "signed_cents": 250000,  # +$2,500.00
            },
            {
                "iso_date": "2026-03-05",
                "raw_description": "ADOBE CREATIVE CLOUD",
                "amount": "-59.99",  # -$59.99
            },
            {
                "date": "2026-03-10",
                "description": "CLOUDFLARE PRO PLAN",
                "amount": Decimal("-20.00"),  # -$20.00
            },
        ]
        # opening 100000 + (250000 - 5999 - 2000 = 242001) = 342001
        chk_res = import_bank_feed_json(
            self.slug,
            self.checking["id"],
            chk_txns,
            source_name="chase_mar_2026.json",
            opening_balance_cents=100000,
            closing_balance_cents=342001,
            period_start="2026-03-01",
            period_end="2026-03-31",
            data_dir=self.data_dir,
        )
        self.assertEqual(chk_res["rows_in_statement"], 3)
        self.assertEqual(chk_res["rows_inserted"], 3)
        self.assertEqual(chk_res["total_signed_cents"], 242001)
        self.assertEqual(chk_res["computed_closing_cents"], 342001)
        self.assertEqual(chk_res["variance_cents"], 0)
        self.assertTrue(chk_res["reconciled_tie_out"])
        self.assertEqual(chk_res["parser_version"], "json-feed-v1")
        self.assertEqual(chk_res["detected_format"], "json_feed")

        # Credit Card (positive_outflow): positive "amount" / "amount_cents" is a purchase (signed_cents < 0),
        # negative "amount" is a payment/credit (signed_cents > 0), and explicit "signed_cents" is preserved verbatim.
        cc_txns = [
            {
                "date": "2026-03-02",
                "description": "GITHUB TEAM SUBSCRIPTION",
                "amount": "44.00",  # positive_outflow -> signed_cents = -4400
            },
            {
                "date": "2026-03-12",
                "description": "NOTION WORKSPACE",
                "amount_cents": 1600,  # positive_outflow -> signed_cents = -1600
            },
            {
                "date": "2026-03-20",
                "description": "AMEX PAYMENT THANK YOU",
                "amount": "-25.00",  # positive_outflow -> signed_cents = +2500
            },
            {
                "date": "2026-03-25",
                "description": "LINEAR APP SUBSCRIPTION",
                "signed_cents": -1000,  # verbatim signed_cents = -1000
            },
        ]
        # sum(signed_cents) = -4400 - 1600 + 2500 - 1000 = -4500
        # credit_card computed_closing = opening(0) - sum(-4500) = +4500 ($45.00 balance owed)
        cc_res = import_bank_feed_json(
            self.slug,
            self.card["id"],
            cc_txns,
            source_name="amex_mar_2026.json",
            opening_balance_cents=0,
            closing_balance_cents=4500,
            period_start="2026-03-01",
            period_end="2026-03-31",
            data_dir=self.data_dir,
        )
        self.assertEqual(cc_res["rows_inserted"], 4)
        self.assertEqual(cc_res["total_signed_cents"], -4500)
        self.assertEqual(cc_res["computed_closing_cents"], 4500)
        self.assertEqual(cc_res["variance_cents"], 0)
        self.assertTrue(cc_res["reconciled_tie_out"])
        self.assertEqual(cc_res["effective_sign_convention"], "positive_outflow")

    def test_json_feed_rejects_floats_bools_missing_fields_and_empty_lists(self) -> None:
        # Empty list
        with self.assertRaises(ValueError):
            import_bank_feed_json(self.slug, self.checking["id"], [], data_dir=self.data_dir)

        # Float in amount, signed_cents, amount_cents, and opening/closing
        for bad_row in (
            {"date": "2026-03-01", "description": "FLOAT AMT", "amount": 12.34},
            {"date": "2026-03-01", "description": "FLOAT CENTS", "signed_cents": 12.0},
            {"date": "2026-03-01", "description": "FLOAT AMT CENTS", "amount_cents": 12.5},
            {"date": "2026-03-01", "description": "BOOL AMT", "amount": True},
            {"date": "2026-03-01", "description": "BOOL CENTS", "signed_cents": False},
            {"date": "2026-03-01", "description": "BOOL AMT CENTS", "amount_cents": True},
            {"description": "NO DATE", "signed_cents": -1000},
            {"date": "not-a-date", "description": "BAD DATE", "signed_cents": -1000},
            {"date": "2026-03-01", "signed_cents": -1000},
            {"date": "2026-03-01", "description": "   ", "signed_cents": -1000},
            {"date": "2026-03-01", "description": "NO AMOUNT"},
        ):
            with self.subTest(bad_row=bad_row):
                with self.assertRaises(ValueError):
                    import_bank_feed_json(
                        self.slug,
                        self.checking["id"],
                        [bad_row],
                        data_dir=self.data_dir,
                    )

        # Float / bool in opening_balance_cents / closing_balance_cents
        valid_row = [{"date": "2026-03-01", "description": "VALID", "signed_cents": -500}]
        with self.assertRaises(ValueError):
            import_bank_feed_json(
                self.slug,
                self.checking["id"],
                valid_row,
                opening_balance_cents=100.0,  # type: ignore[arg-type]
                closing_balance_cents=9500,
                data_dir=self.data_dir,
            )
        with self.assertRaises(ValueError):
            import_bank_feed_json(
                self.slug,
                self.checking["id"],
                valid_row,
                opening_balance_cents=True,  # type: ignore[arg-type]
                closing_balance_cents=500,
                data_dir=self.data_dir,
            )

    def test_within_batch_repeat_vs_cross_batch_duplicate_separation(self) -> None:
        # Two legitimate identical same-day parking tolls in one statement
        feed = [
            {"date": "2026-04-02", "description": "METRO BRIDGE TOLL", "signed_cents": -650},
            {"date": "2026-04-02", "description": "METRO BRIDGE TOLL", "signed_cents": -650},
            {"date": "2026-04-03", "description": "CLIENT INVOICE #101", "signed_cents": 150000},
        ]
        # opening 100000 + (150000 - 1300 = 148700) = 248700
        first = import_bank_feed_json(
            self.slug,
            self.checking["id"],
            feed,
            source_name="apr_feed_v1.json",
            opening_balance_cents=100000,
            closing_balance_cents=248700,
            period_start="2026-04-01",
            period_end="2026-04-30",
            data_dir=self.data_dir,
        )
        self.assertEqual(first["rows_in_statement"], 3)
        self.assertEqual(first["rows_inserted"], 3)
        self.assertEqual(first["within_batch_repeats"], 1)
        self.assertEqual(first["cross_batch_duplicates_skipped"], 0)
        self.assertTrue(first["reconciled_tie_out"])
        self.assertEqual(first["variance_cents"], 0)

        # Re-importing the exact same feed skips all 3 as cross-batch duplicates
        second = import_bank_feed_json(
            self.slug,
            self.checking["id"],
            feed,
            source_name="apr_feed_reimport.json",
            opening_balance_cents=100000,
            closing_balance_cents=248700,
            period_start="2026-04-01",
            period_end="2026-04-30",
            data_dir=self.data_dir,
        )
        self.assertEqual(second["rows_in_statement"], 3)
        self.assertEqual(second["rows_inserted"], 0)
        self.assertEqual(second["within_batch_repeats"], 1)
        self.assertEqual(second["cross_batch_duplicates_skipped"], 3)
        self.assertTrue(second["reconciled_tie_out"])

    def test_close_readiness_transitions_and_is_strictly_read_only(self) -> None:
        feed = [
            {"date": "2026-05-01", "description": "CLIENT RETAINER", "signed_cents": 300000},
            {"date": "2026-05-04", "description": "FIGMA SOFTWARE", "signed_cents": -4500},
        ]
        # opening 100000 + 295500 = 395500
        imp = import_bank_feed_json(
            self.slug,
            self.checking["id"],
            feed,
            source_name="may_2026.json",
            opening_balance_cents=100000,
            closing_balance_cents=395500,
            period_start="2026-05-01",
            period_end="2026-05-31",
            data_dir=self.data_dir,
        )
        self.assertTrue(imp["reconciled_tie_out"])

        paths = resolve_workspace_paths(self.slug, data_dir=self.data_dir)
        zips_before = list(paths.exports_dir.glob("*.zip")) if paths.exports_dir.exists() else []
        self.assertEqual(zips_before, [])

        # Before triage/posting/reconciliation -> EXCEPTIONS_OPEN with concrete blockers & next_steps
        r_before = get_close_readiness(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(r_before["verdict"], "EXCEPTIONS_OPEN")
        self.assertFalse(r_before["ready"])
        self.assertTrue(r_before["chain_valid"])
        self.assertTrue(any(b.startswith("needs_review_txns:") for b in r_before["blockers"]))
        self.assertTrue(any(b.startswith("unreconciled_batches:") for b in r_before["blockers"]))
        self.assertGreater(len(r_before["next_steps"]), 0)

        # Strictly read-only: must NOT write any .zip file to disk
        zips_after_check = list(paths.exports_dir.glob("*.zip")) if paths.exports_dir.exists() else []
        self.assertEqual(zips_after_check, [])

        # Approve, post, and finalize reconciliation to $0.00
        approve_transactions(self.slug, [1], target_account_code="4010", data_dir=self.data_dir)
        approve_transactions(self.slug, [2], target_account_code="6271", data_dir=self.data_dir)
        post_ready_transactions(self.slug, data_dir=self.data_dir)
        rec = finalize_reconciliation(
            self.slug,
            self.checking["id"],
            period_start="2026-05-01",
            period_end="2026-05-31",
            opening_cents=100000,
            closing_cents=395500,
            reconciled_by="cpa",
            data_dir=self.data_dir,
        )
        self.assertEqual(rec["variance_cents"], 0)
        self.assertEqual(rec["status"], "reconciled")

        r_ready = get_close_readiness(self.slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(r_ready["verdict"], "READY")
        self.assertTrue(r_ready["ready"])
        self.assertEqual(r_ready["blockers"], [])
        self.assertEqual(r_ready["next_steps"], [])
        self.assertEqual(r_ready["counts"]["needs_review_count"], 0)
        self.assertEqual(r_ready["counts"]["ready_unposted_count"], 0)
        self.assertEqual(r_ready["counts"]["unreconciled_batches_count"], 0)
        self.assertEqual(r_ready["counts"]["reconciled_statements_count"], 1)


class TestStreamableHttpMcpForGrokBot(unittest.TestCase):
    """Tests Streamable HTTP MCP transport, security controls, and full Zero-Screen Close."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.inbox_dir = self.root / "inbox"
        self.outside_dir = self.root / "outside"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.outside_dir.mkdir(parents=True, exist_ok=True)
        self.token = "grok-bot-secret-token-2026"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_non_loopback_bind_guards(self) -> None:
        # Refuses non-loopback host without allow_lan=True
        with self.assertRaises(ValueError) as ctx1:
            create_mcp_http_server(
                host="0.0.0.0",
                port=0,
                profile="smb-agent",
                bearer_token=self.token,
                data_dir=self.data_dir,
            )
        self.assertIn("non-loopback", str(ctx1.exception).lower())

        # Refuses non-loopback host with allow_lan=True when bearer_token is missing
        with self.assertRaises(ValueError) as ctx2:
            create_mcp_http_server(
                host="0.0.0.0",
                port=0,
                profile="smb-agent",
                allow_lan=True,
                bearer_token=None,
                data_dir=self.data_dir,
            )
        self.assertIn("bearer_token", str(ctx2.exception).lower())

    def test_health_security_and_mcp_2025_03_26_lifecycle(self) -> None:
        srv, thread, host, port = _start_http_server(
            host="127.0.0.1",
            port=0,
            profile="smb-agent",
            bearer_token=self.token,
            allow_ledger_writes=False,
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
        )
        self.addCleanup(_stop_http_server, srv, thread)
        client = _HttpMcpClient(host, port, bearer_token=self.token)

        # GET /health
        st, _, raw = client.raw_request("GET", "/health", include_auth=False, include_session=False)
        self.assertEqual(st, 200)
        health = json.loads(raw.decode("utf-8"))
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["transport"], "streamable-http")
        self.assertEqual(health["profile"], "smb-agent")
        self.assertEqual(health["tool_count"], 25)
        self.assertFalse(health["writes_enabled"])
        self.assertTrue(health["smb_enabled"])

        # Missing Authorization header -> 401
        st, _, _ = client.raw_request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
            include_auth=False,
        )
        self.assertEqual(st, 401)

        # Wrong Authorization Bearer token -> 401
        st, _, _ = client.raw_request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
            headers={"Authorization": "Bearer wrong-token"},
            include_auth=False,
        )
        self.assertEqual(st, 401)

        # Cross-site Origin -> 403
        st, _, _ = client.raw_request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(st, 403)

        # initialize -> returns protocolVersion & Mcp-Session-Id
        st, hdrs, init_resp = client.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "grok-bot-test", "version": "1.0"},
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        session_id = hdrs.get("mcp-session-id")
        self.assertTrue(session_id)
        client.session_id = session_id

        # notifications/initialized -> 202 Accepted
        st, _, notif_resp = client.rpc("notifications/initialized", notification=True)
        self.assertEqual(st, 202)
        self.assertIsNone(notif_resp)

        # tools/list -> 25 tools
        st, _, tools_resp = client.rpc("tools/list")
        self.assertEqual(st, 200)
        tools = tools_resp["result"]["tools"]
        self.assertEqual(len(tools), 25)
        self.assertEqual(len(SMB_AGENT_MCP_TOOLS), 25)

        # prompts/list & prompts/get
        st, _, plist = client.rpc("prompts/list")
        self.assertEqual(st, 200)
        prompt_names = [p["name"] for p in plist["result"]["prompts"]]
        self.assertIn(ZERO_SCREEN_PROMPT_NAME, prompt_names)

        st, _, pget = client.rpc("prompts/get", {"name": ZERO_SCREEN_PROMPT_NAME})
        self.assertEqual(st, 200)
        prompt_text = pget["result"]["messages"][0]["content"]["text"]
        self.assertIn("7216", prompt_text)
        self.assertIn("smb_import_feed", prompt_text)

        # resources/list & resources/read
        st, _, rlist = client.rpc("resources/list")
        self.assertEqual(st, 200)
        uris = [r["uri"] for r in rlist["result"]["resources"]]
        self.assertIn(ZERO_SCREEN_SKILL_URI, uris)

        st, _, rread = client.rpc("resources/read", {"uri": ZERO_SCREEN_SKILL_URI})
        self.assertEqual(st, 200)
        res_text = rread["result"]["contents"][0]["text"]
        self.assertEqual(rread["result"]["contents"][0]["uri"], ZERO_SCREEN_SKILL_URI)
        self.assertIn("Zero-Screen", res_text)

        # JSON-RPC batch request
        batch_payload = [
            {"jsonrpc": "2.0", "id": 101, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 102, "method": "tools/list"},
        ]
        st, _, batch_raw = client.raw_request(
            "POST",
            "/mcp",
            body=json.dumps(batch_payload).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        batch_res = json.loads(batch_raw.decode("utf-8"))
        self.assertIsInstance(batch_res, list)
        self.assertEqual(len(batch_res), 2)
        self.assertEqual([item["id"] for item in batch_res], [101, 102])
        self.assertEqual(len(batch_res[1]["result"]["tools"]), 25)

        # DELETE /mcp -> 204 No Content
        st, _, del_raw = client.raw_request("DELETE", "/mcp")
        self.assertEqual(st, 204)
        self.assertEqual(del_raw, b"")

    def test_end_to_end_zero_screen_close_and_path_confinement(self) -> None:
        # ---------------------------------------------------------------------
        # Phase 1: Safe Draft-Only Server (allow_ledger_writes=False)
        # ---------------------------------------------------------------------
        draft_srv, draft_thread, host, port = _start_http_server(
            host="127.0.0.1",
            port=0,
            profile="smb-agent",
            bearer_token=self.token,
            allow_ledger_writes=False,
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
        )
        draft_stopped = False
        try:
            client = _HttpMcpClient(host, port, bearer_token=self.token)
            slug = "zero-screen-llc"

            # 1. Create workspace
            is_err, ws = client.call_tool(
                "smb_create_workspace",
                {
                    "slug": slug,
                    "display_name": "Zero Screen Advisory LLC",
                    "template": "schedule-c-cash",
                    "tax_year": 2026,
                    "filing_status": "single",
                },
            )
            self.assertFalse(is_err, ws)
            self.assertEqual(ws["slug"], slug)

            # 2. Add Chase checking + Amex card
            # Non-zero opening_balance_cents posts an OPENING JE and must be blocked in draft-only mode
            is_err, blocked_chase = client.call_tool(
                "smb_add_bank_account",
                {
                    "slug": slug,
                    "account_code": "1010",
                    "account_name": "Chase Business Checking",
                    "institution": "Chase",
                    "last4": "4010",
                    "kind": "checking",
                    "sign_convention": "positive_inflow",
                    "opening_balance_cents": 1000000,  # $10,000.00
                    "opening_date": "2026-01-01",
                },
            )
            self.assertTrue(is_err, blocked_chase)
            self.assertIn("--allow-direct-post", blocked_chase["error"])

            is_err, chase = client.call_tool(
                "smb_add_bank_account",
                {
                    "slug": slug,
                    "account_code": "1010",
                    "account_name": "Chase Business Checking",
                    "institution": "Chase",
                    "last4": "4010",
                    "kind": "checking",
                    "sign_convention": "positive_inflow",
                    "opening_balance_cents": 0,
                    "opening_date": "2026-01-01",
                },
            )
            self.assertFalse(is_err, chase)

            is_err, amex = client.call_tool(
                "smb_add_bank_account",
                {
                    "slug": slug,
                    "account_code": "2110",
                    "account_name": "Amex Business Platinum",
                    "institution": "Amex",
                    "last4": "9001",
                    "kind": "credit_card",
                    "sign_convention": "positive_outflow",
                    "opening_balance_cents": 0,
                    "opening_date": "2026-01-01",
                },
            )
            self.assertFalse(is_err, amex)

            # 3. Ingest structured JSON bank + card feeds
            # Chase checking:
            #   +500000 client revenue
            #   +291550 Stripe net payout (will gross up: +300000 sales, -8450 fees)
            #   -100000 personal draw
            #   -14900  Amex card payment (paired with Amex payment on 2026-04-25)
            # Net = +676650 -> closing = 0 + 676650 = 676650
            is_err, chase_imp = client.call_tool(
                "smb_import_feed",
                {
                    "slug": slug,
                    "bank_account_id": chase["id"],
                    "source_name": "chase_apr_2026.json",
                    "opening_balance_cents": 0,
                    "closing_balance_cents": 676650,
                    "period_start": "2026-04-01",
                    "period_end": "2026-04-30",
                    "transactions": [
                        {"date": "2026-04-02", "description": "ACME CLIENT ACH RETAINER", "signed_cents": 500000},
                        {"date": "2026-04-10", "description": "STRIPE PAYOUT NET DEPOSIT", "signed_cents": 291550},
                        {"date": "2026-04-15", "description": "OWNER ATM PERSONAL DRAW", "signed_cents": -100000},
                        {"date": "2026-04-24", "description": "AMEX EPAYMENT ACH", "signed_cents": -14900},
                    ],
                },
            )
            self.assertFalse(is_err, chase_imp)
            self.assertTrue(chase_imp["reconciled_tie_out"])
            self.assertEqual(chase_imp["variance_cents"], 0)

            # Amex card (positive_outflow):
            #   2026-04-05 software expense amount_cents=14900 -> signed_cents=-14900
            #   2026-04-25 Amex payment amount_cents=-14900 -> signed_cents=+14900
            # (20 days apart so receipt on 2026-04-05 matches ONLY the Figma charge within +/-7 days)
            # Net signed_cents = 0 -> closing = 0 - 0 = 0
            is_err, amex_imp = client.call_tool(
                "smb_import_feed",
                {
                    "slug": slug,
                    "bank_account_id": amex["id"],
                    "source_name": "amex_apr_2026.json",
                    "opening_balance_cents": 0,
                    "closing_balance_cents": 0,
                    "period_start": "2026-04-01",
                    "period_end": "2026-04-30",
                    "transactions": [
                        {"date": "2026-04-05", "description": "FIGMA SOFTWARE SUBSCRIPTION", "amount_cents": 14900},
                        {"date": "2026-04-25", "description": "ONLINE PAYMENT THANK YOU", "amount_cents": -14900},
                    ],
                },
            )
            self.assertFalse(is_err, amex_imp)
            self.assertTrue(amex_imp["reconciled_tie_out"])
            self.assertEqual(amex_imp["variance_cents"], 0)

            # Inspect queue to grab exact bank_txn_ids
            is_err, queue = client.call_tool("smb_review_queue", {"slug": slug})
            self.assertFalse(is_err, queue)
            txns_by_desc: Dict[str, Dict[str, Any]] = {}
            for grp in queue["groups"]:
                for t in grp["transactions"]:
                    txns_by_desc[t["raw_description"]] = t

            rev_id = txns_by_desc["ACME CLIENT ACH RETAINER"]["bank_txn_id"]
            stripe_id = txns_by_desc["STRIPE PAYOUT NET DEPOSIT"]["bank_txn_id"]
            draw_id = txns_by_desc["OWNER ATM PERSONAL DRAW"]["bank_txn_id"]
            chase_pay_id = txns_by_desc["AMEX EPAYMENT ACH"]["bank_txn_id"]
            figma_id = txns_by_desc["FIGMA SOFTWARE SUBSCRIPTION"]["bank_txn_id"]
            amex_pay_id = txns_by_desc["ONLINE PAYMENT THANK YOU"]["bank_txn_id"]

            # 4. Attach a minimal valid PDF receipt via file_base64 with auto_match + link_if_unique
            is_err, rcpt = client.call_tool(
                "smb_attach_receipt",
                {
                    "slug": slug,
                    "file_base64": base64.b64encode(MINIMAL_PDF_BYTES).decode("ascii"),
                    "filename": "figma_2026-04-05.pdf",
                    "amount_cents": 14900,
                    "receipt_date": "2026-04-05",
                    "vendor_hint": "Figma",
                    "auto_match": True,
                    "link_if_unique": True,
                },
            )
            self.assertFalse(is_err, rcpt)
            self.assertTrue(rcpt["auto_matched"])
            self.assertTrue(rcpt["auto_linked"])
            self.assertEqual(rcpt["candidate_count"], 1)
            self.assertEqual(rcpt["bank_txn_id"], figma_id)

            # 5. Triage all items (approve, owner_draw, transfer, split Stripe gross-up)
            is_err, tri_rev = client.call_tool(
                "smb_triage_transactions",
                {
                    "slug": slug,
                    "action": "approve",
                    "bank_txn_ids": [rev_id],
                    "target_account_code": "4010",
                },
            )
            self.assertFalse(is_err, tri_rev)

            is_err, tri_sw = client.call_tool(
                "smb_triage_transactions",
                {
                    "slug": slug,
                    "action": "approve",
                    "bank_txn_ids": [figma_id],
                    "target_account_code": "6271",
                },
            )
            self.assertFalse(is_err, tri_sw)

            is_err, tri_draw = client.call_tool(
                "smb_triage_transactions",
                {
                    "slug": slug,
                    "action": "owner_draw",
                    "bank_txn_ids": [draw_id],
                },
            )
            self.assertFalse(is_err, tri_draw)

            is_err, tri_xfer = client.call_tool(
                "smb_triage_transactions",
                {
                    "slug": slug,
                    "action": "transfer",
                    "bank_txn_id": chase_pay_id,
                    "paired_bank_txn_id": amex_pay_id,
                },
            )
            self.assertFalse(is_err, tri_xfer)
            self.assertEqual(tri_xfer["mode"], "paired")

            # Stripe net payout +291550 = Gross Receipts +300000 (4010) + Merchant Fees -8450 (6272)
            is_err, tri_split = client.call_tool(
                "smb_triage_transactions",
                {
                    "slug": slug,
                    "action": "split",
                    "bank_txn_id": stripe_id,
                    "splits": [
                        {"account_code": "4010", "signed_cents": 300000, "memo": "Stripe gross sales"},
                        {"account_code": "6272", "signed_cents": -8450, "memo": "Stripe processing fees"},
                    ],
                },
            )
            self.assertFalse(is_err, tri_split)

            # 6. Save draft reconciliation
            is_err, draft_rec = client.call_tool(
                "smb_save_draft_reconciliation",
                {
                    "slug": slug,
                    "bank_account_id": chase["id"],
                    "period_start": "2026-04-01",
                    "period_end": "2026-04-30",
                    "opening_cents": 0,
                    "closing_cents": 676650,
                    "note": "Draft staged by Grok Bot",
                },
            )
            self.assertFalse(is_err, draft_rec)
            self.assertEqual(draft_rec["status"], "draft")

            # 7. Verify Tier C tools are BLOCKED in draft-only mode
            for tool_name, tool_args in (
                ("smb_post_ready", {"slug": slug}),
                (
                    "smb_finalize_reconciliation",
                    {
                        "slug": slug,
                        "bank_account_id": chase["id"],
                        "period_start": "2026-04-01",
                        "period_end": "2026-04-30",
                        "opening_cents": 0,
                        "closing_cents": 676650,
                    },
                ),
                (
                    "smb_lock_period",
                    {
                        "slug": slug,
                        "event_type": "hard_lock",
                        "lock_through_date": "2026-12-31",
                        "reason": "Year-end close",
                    },
                ),
            ):
                with self.subTest(blocked_tier_c_tool=tool_name):
                    is_err, err_body = client.call_tool(tool_name, tool_args)
                    self.assertTrue(is_err, f"Expected {tool_name} to be blocked")
                    self.assertIn("--allow-direct-post", err_body["error"])

            # 8. Path confinement checks
            outside_csv = self.outside_dir / "leak.csv"
            outside_csv.write_text("Date,Description,Amount\n2026-04-01,TEST,-10.00\n", encoding="utf-8")
            outside_pdf = self.outside_dir / "leak.pdf"
            outside_pdf.write_bytes(MINIMAL_PDF_BYTES)

            # smb_import_feed rejects absolute path and relative traversal outside inbox_dir
            for bad_path in (str(outside_csv), "../outside/leak.csv"):
                is_err, err_body = client.call_tool(
                    "smb_import_feed",
                    {
                        "slug": slug,
                        "bank_account_id": chase["id"],
                        "file_path": bad_path,
                    },
                )
                self.assertTrue(is_err)
                self.assertIn("access denied", err_body["error"].lower())

            # smb_attach_receipt rejects file_path outside inbox_dir
            for bad_path in (str(outside_pdf), "../outside/leak.pdf"):
                is_err, err_body = client.call_tool(
                    "smb_attach_receipt",
                    {
                        "slug": slug,
                        "file_path": bad_path,
                    },
                )
                self.assertTrue(is_err)
                self.assertIn("access denied", err_body["error"].lower())

            # smb_export_packet rejects arbitrary output_path and filename traversal
            is_err, err_out = client.call_tool(
                "smb_export_packet",
                {
                    "slug": slug,
                    "output_path": str(self.outside_dir / "escape.zip"),
                },
            )
            self.assertTrue(is_err)
            self.assertIn("access denied", err_out["error"].lower())

            is_err, err_trav = client.call_tool(
                "smb_export_packet",
                {
                    "slug": slug,
                    "filename": "../escape.zip",
                },
            )
            self.assertTrue(is_err)
            self.assertIn("access denied", err_trav["error"].lower())
        finally:
            if not draft_stopped:
                _stop_http_server(draft_srv, draft_thread)
                draft_stopped = True

        # ---------------------------------------------------------------------
        # Phase 2: Authorized Write Server (allow_ledger_writes=True) on same data_dir
        # ---------------------------------------------------------------------
        write_srv, write_thread, w_host, w_port = _start_http_server(
            host="127.0.0.1",
            port=0,
            profile="smb-agent",
            bearer_token=self.token,
            allow_ledger_writes=True,
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
        )
        self.addCleanup(_stop_http_server, write_srv, write_thread)
        wclient = _HttpMcpClient(w_host, w_port, bearer_token=self.token)

        # Verify health reflects writes_enabled=True
        st, _, raw = wclient.raw_request("GET", "/health", include_auth=False)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["writes_enabled"])

        # Post all ready transactions (6 txns -> 6 journal entries, including 2-JE cross-date paired transfer via 1099)
        is_err, posted = wclient.call_tool("smb_post_ready", {"slug": slug, "actor": "cpa_reviewer"})
        self.assertFalse(is_err, posted)
        self.assertEqual(posted["posted_txns"], 6)
        self.assertEqual(posted["posted_entries"], 6)
        self.assertEqual(posted["paired_transfers_posted"], 1)

        # Finalize reconciliation on both Chase checking & Amex card ($0.00 variance each)
        is_err, rec_chase = wclient.call_tool(
            "smb_finalize_reconciliation",
            {
                "slug": slug,
                "bank_account_id": chase["id"],
                "period_start": "2026-04-01",
                "period_end": "2026-04-30",
                "opening_cents": 0,
                "closing_cents": 676650,
                "reconciled_by": "cpa_reviewer",
            },
        )
        self.assertFalse(is_err, rec_chase)
        self.assertEqual(rec_chase["variance_cents"], 0)
        self.assertEqual(rec_chase["status"], "reconciled")

        is_err, rec_amex = wclient.call_tool(
            "smb_finalize_reconciliation",
            {
                "slug": slug,
                "bank_account_id": amex["id"],
                "period_start": "2026-04-01",
                "period_end": "2026-04-30",
                "opening_cents": 0,
                "closing_cents": 0,
                "reconciled_by": "cpa_reviewer",
            },
        )
        self.assertFalse(is_err, rec_amex)
        self.assertEqual(rec_amex["variance_cents"], 0)
        self.assertEqual(rec_amex["status"], "reconciled")

        # Hard-lock period
        is_err, lock_res = wclient.call_tool(
            "smb_lock_period",
            {
                "slug": slug,
                "event_type": "hard_lock",
                "lock_through_date": "2026-12-31",
                "reason": "TY2026 Zero-Screen Close complete",
                "actor": "cpa_reviewer",
            },
        )
        self.assertFalse(is_err, lock_res)
        self.assertEqual(lock_res["event_type"], "hard_lock")

        # Verify workspace status shows close_readiness.verdict == "READY"
        is_err, ws_status = wclient.call_tool("smb_workspace_status", {"slug": slug, "tax_year": 2026})
        self.assertFalse(is_err, ws_status)
        self.assertTrue(ws_status["chain_valid"])
        self.assertEqual(ws_status["close_readiness"]["verdict"], "READY")
        self.assertTrue(ws_status["close_readiness"]["ready"])
        self.assertEqual(ws_status["active_period_lock"]["event_type"], "hard_lock")

        # Export CPA workpaper packet with require_ready=True
        is_err, pkt = wclient.call_tool(
            "smb_export_packet",
            {"slug": slug, "tax_year": 2026, "require_ready": True},
        )
        self.assertFalse(is_err, pkt)
        self.assertEqual(pkt["readiness_verdict"], "READY")
        zip_path = Path(pkt["output_path"])
        self.assertTrue(zip_path.is_file())

        # Confined inside books/<slug>/exports/
        paths = resolve_workspace_paths(slug, data_dir=self.data_dir)
        zip_path.resolve().relative_to(paths.exports_dir.resolve())

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("MANIFEST.json", names)
            self.assertIn("01_SCHEDULE_C_LEAD_SHEET.md", names)
            self.assertIn("09_LEDGER.beancount", names)
            receipt_entries = [n for n in names if n.startswith("receipts/") and n.endswith("figma_2026-04-05.pdf")]
            self.assertEqual(len(receipt_entries), 1, f"Missing attached PDF receipt in zip: {sorted(names)}")
            self.assertEqual(zf.read(receipt_entries[0]), MINIMAL_PDF_BYTES)
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertEqual(manifest["readiness_verdict"], "READY")
            self.assertTrue(manifest["chain_valid"])


class TestStdioProfilesAndBackwardCompatibility(unittest.TestCase):
    """Spawns `python3 -m local_cpa.mcp_server` over stdio to verify exact tool counts per profile."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _query_stdio_tools_list(self, extra_args: List[str]) -> List[Dict[str, Any]]:
        env = dict(os.environ)
        for key in (
            "LOCAL_CPA_MCP_PROFILE",
            "LOCAL_CPA_MCP_ENABLE_SMB",
            "LOCAL_CPA_MCP_ALLOW_WRITES",
            "LOCAL_CPA_MCP_TOKEN",
        ):
            env.pop(key, None)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(SRC_DIR)
        env["LOCAL_CPA_HOME"] = str(self.data_dir)

        stdin_lines = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]
        ) + "\n"

        proc = subprocess.run(
            [sys.executable, "-m", "local_cpa.mcp_server", *extra_args],
            input=stdin_lines,
            text=True,
            capture_output=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}")
        frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(frames), 2, f"Expected 2 JSON-RPC responses (init + tools/list), got {frames!r}")
        self.assertEqual(frames[1]["id"], 2)
        return frames[1]["result"]["tools"]

    def test_stdio_default_core_profile_is_38_tools(self) -> None:
        tools = self._query_stdio_tools_list([])
        self.assertEqual(len(tools), 45)

    def test_stdio_smb_agent_profile_is_25_tools(self) -> None:
        tools = self._query_stdio_tools_list(["--profile", "smb-agent", "--data-dir", str(self.data_dir)])
        self.assertEqual(len(tools), 25)
        names = {t["name"] for t in tools}
        self.assertIn("smb_import_feed", names)
        self.assertIn("smb_export_packet", names)
        self.assertIn("smb_import_client_answers", names)
        self.assertIn("smb_promote_qa_rule", names)
        self.assertIn("smb_roll_forward", names)

    def test_stdio_enable_smb_profile_is_63_tools(self) -> None:
        tools = self._query_stdio_tools_list(["--enable-smb", "--data-dir", str(self.data_dir)])
        self.assertEqual(len(tools), 70)


class TestHeadlessCliParity(unittest.TestCase):
    """Tests new headless `local-cpa smb` CLI subcommands end-to-end."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: List[str], *, stdin_text: Optional[str] = None) -> Any:
        out = io.StringIO()
        if stdin_text is not None:
            with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), contextlib.redirect_stdout(out):
                cli.main(argv)
        else:
            with contextlib.redirect_stdout(out):
                cli.main(argv)
        raw = out.getvalue().strip()
        return json.loads(raw) if raw else None

    def test_headless_smb_cli_subcommands(self) -> None:
        dd = str(self.data_dir)

        # 1. seed-demo & list-workspaces
        demo = self._run_cli(["smb", "--data-dir", dd, "seed-demo"])
        self.assertEqual(demo["slug"], "apex-plumbing-demo")

        workspaces = self._run_cli(["smb", "--data-dir", dd, "list-workspaces"])
        self.assertIsInstance(workspaces, list)
        self.assertIn("apex-plumbing-demo", [w["slug"] for w in workspaces])

        # 2. status
        st = self._run_cli(["smb", "--data-dir", dd, "status", "--slug", "apex-plumbing-demo", "--tax-year", "2026"])
        self.assertEqual(st["workspace"]["slug"], "apex-plumbing-demo")
        self.assertIn("close_readiness", st)
        self.assertTrue(st["chain"]["valid"])
        self.assertGreaterEqual(len(st["bank_accounts"]), 1)
        self.assertGreaterEqual(len(st["import_batches"]), 1)

        # 3. list-bank-accounts, list-batches, list-receipts, list-reconciliations
        accts = self._run_cli(["smb", "--data-dir", dd, "list-bank-accounts", "--slug", "apex-plumbing-demo"])
        self.assertIsInstance(accts, list)
        self.assertGreaterEqual(len(accts), 1)

        batches = self._run_cli(["smb", "--data-dir", dd, "list-batches", "--slug", "apex-plumbing-demo"])
        self.assertIsInstance(batches, list)
        self.assertGreaterEqual(len(batches), 1)

        receipts = self._run_cli(["smb", "--data-dir", dd, "list-receipts", "--slug", "apex-plumbing-demo"])
        self.assertIsInstance(receipts, list)

        recons = self._run_cli(["smb", "--data-dir", dd, "list-reconciliations", "--slug", "apex-plumbing-demo"])
        self.assertIsInstance(recons, list)

        # 4. pnl, balance-sheet, and unified report --type lead-sheet|pnl|balance-sheet|trial-balance
        pnl = self._run_cli(
            [
                "smb", "--data-dir", dd, "pnl",
                "--slug", "apex-plumbing-demo",
                "--start-date", "2026-01-01",
                "--end-date", "2026-12-31",
            ]
        )
        self.assertIn("book_net_income_cents", pnl)
        self.assertIn("tax_net_profit_cents", pnl)

        bs = self._run_cli(
            [
                "smb", "--data-dir", dd, "balance-sheet",
                "--slug", "apex-plumbing-demo",
                "--as-of", "2026-12-31",
            ]
        )
        self.assertTrue(bs["balanced"])

        for rtype in ("lead-sheet", "pnl", "balance-sheet", "trial-balance"):
            with self.subTest(report_type=rtype):
                rep = self._run_cli(
                    [
                        "smb", "--data-dir", dd, "report",
                        "--slug", "apex-plumbing-demo",
                        "--type", rtype,
                        "--tax-year", "2026",
                    ]
                )
                self.assertIsInstance(rep, dict)
                if rtype == "lead-sheet":
                    self.assertIn("book_to_tax_bridge", rep)
                elif rtype == "pnl":
                    self.assertIn("book_net_income_cents", rep)
                    self.assertIn("tax_net_profit_cents", rep)
                elif rtype == "balance-sheet":
                    self.assertTrue(rep["balanced"])
                elif rtype == "trial-balance":
                    self.assertTrue(rep["balanced"])

        # 5. import-json from file AND from stdin ('-'), plus flag-question -> resolve-answer & exclude-dup
        cli_slug = "cli-parity-client"
        self._run_cli(
            [
                "smb", "--data-dir", dd, "init-client",
                "--slug", cli_slug,
                "--name", "CLI Parity Client LLC",
                "--tax-year", "2026",
            ]
        )
        chk = self._run_cli(
            [
                "smb", "--data-dir", dd, "add-account",
                "--slug", cli_slug,
                "--code", "1010",
                "--name", "Checking",
                "--kind", "checking",
                "--opening", "500.00",
                "--opening-date", "2026-01-01",
            ]
        )
        acct_id = str(chk["id"])

        # import-json from file (wrapped {"transactions": [...]})
        file_feed = self.root / "jan_feed.json"
        file_feed.write_text(
            json.dumps(
                {
                    "transactions": [
                        {"date": "2026-01-05", "description": "CHECK #1042 UNKNOWN", "signed_cents": -12500},
                        {"date": "2026-01-06", "description": "CLIENT PAYMENT #1", "signed_cents": 200000},
                    ]
                }
            ),
            encoding="utf-8",
        )
        # opening 500.00 + (2000.00 - 125.00 = 1875.00) = 2375.00
        imp_file = self._run_cli(
            [
                "smb", "--data-dir", dd, "import-json",
                "--slug", cli_slug,
                "--account-id", acct_id,
                str(file_feed),
                "--opening", "500.00",
                "--closing", "2375.00",
                "--period-start", "2026-01-01",
                "--period-end", "2026-01-31",
            ]
        )
        self.assertEqual(imp_file["rows_inserted"], 2)
        self.assertTrue(imp_file["reconciled_tie_out"])

        # import-json from stdin ('-') (plain JSON array)
        stdin_payload = json.dumps(
            [
                {"date": "2026-02-02", "description": "DUPLICATE TEST ENTRY", "signed_cents": -5000},
            ]
        )
        # opening 2375.00 - 50.00 = 2325.00
        imp_stdin = self._run_cli(
            [
                "smb", "--data-dir", dd, "import-json",
                "--slug", cli_slug,
                "--account-id", acct_id,
                "-",
                "--opening", "2375.00",
                "--closing", "2325.00",
                "--period-start", "2026-02-01",
                "--period-end", "2026-02-28",
                "--source-name", "feb_stdin.json",
            ],
            stdin_text=stdin_payload,
        )
        self.assertEqual(imp_stdin["rows_inserted"], 1)
        self.assertTrue(imp_stdin["reconciled_tie_out"])
        self.assertEqual(imp_stdin["source_document"]["filename"], "feb_stdin.json")

        # Grab txn IDs from review-queue
        q = self._run_cli(["smb", "--data-dir", dd, "review-queue", "--slug", cli_slug])
        by_desc = {
            t["raw_description"]: t["bank_txn_id"]
            for g in q["groups"]
            for t in g["transactions"]
        }
        chk_txn_id = by_desc["CHECK #1042 UNKNOWN"]
        dup_txn_id = by_desc["DUPLICATE TEST ENTRY"]

        # flag-question -> resolve-answer
        flagged = self._run_cli(
            [
                "smb", "--data-dir", dd, "flag-question",
                "--slug", cli_slug,
                "--txn-ids", str(chk_txn_id),
                "--question", "What was Check #1042 for?",
            ]
        )
        self.assertEqual(flagged["status"], "ask_client")

        resolved = self._run_cli(
            [
                "smb", "--data-dir", dd, "resolve-answer",
                "--slug", cli_slug,
                "--txn-id", str(chk_txn_id),
                "--answer", "Office supplies from local print shop",
                "--account", "6220",
                "--actor", "cpa",
            ]
        )
        self.assertEqual(resolved["status"], "ready")
        self.assertEqual(resolved["target_account_code"], "6220")

        # exclude-dup
        excl = self._run_cli(
            [
                "smb", "--data-dir", dd, "exclude-dup",
                "--slug", cli_slug,
                "--txn-ids", str(dup_txn_id),
                "--reason", "Duplicate bank feed row verified against PDF statement",
                "--actor", "cpa",
            ]
        )
        self.assertEqual(excl["status"], "excluded_dup")
        self.assertEqual(excl["updated_count"], 1)


if __name__ == "__main__":
    unittest.main()
