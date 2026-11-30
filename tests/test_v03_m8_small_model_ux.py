"""
Test Suite for LocalCPA v0.3 Track M8:
  - Scoped Small-Model (4B–8B) 7-tool SMB Ask toolbelt (`SMB_ASK_TOOLS`, `dispatch_smb_ask_tool`)
  - Server-side `slug`/`db_path` confinement & `<think>` reasoning extraction in `run_local_llm_chat`
  - Enhanced `detect_local_llm_endpoints()` model discovery (Ollama `/api/tags`, OpenAI `/v1/models`, llama.cpp)
  - 1-Click Sample Shoebox Client Loader (`seed_demo_workspace` & `POST /api/smb/seed-demo`)
  - Strict CSP invariants (zero inline `style=`, `on*=`, `<script>`, `node --check app.js`)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List

from local_cpa.setup_wizard import detect_local_llm_endpoints
from local_cpa.smb_chat_tools import (
    DEMO_UNCOVERED_TRADE_PAYEES,
    SMB_ASK_TOOLS,
    SMB_SMALL_MODEL_SYSTEM_PROMPT,
    dispatch_smb_ask_tool,
    seed_demo_workspace,
)
from local_cpa.web import create_server, run_local_llm_chat

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "src" / "local_cpa" / "static"


def _http_json(
    opener: urllib.request.OpenerDirector,
    base: str,
    path: str,
    token: str,
    body: Any = None,
):
    headers = {"X-LocalCPA-Token": token}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with opener.open(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestM8SmbAskToolbeltAndSmallModelChat(unittest.TestCase):
    def test_smb_ask_tools_compact_and_read_only_schema(self):
        self.assertEqual(len(SMB_ASK_TOOLS), 8)
        schema_json = json.dumps(SMB_ASK_TOOLS)
        self.assertLess(
            len(schema_json),
            4500,
            f"SMB_ASK_TOOLS schema too large for 4B–8B context: {len(schema_json)} chars",
        )
        names = [t["function"]["name"] for t in SMB_ASK_TOOLS]
        self.assertEqual(
            names,
            [
                "smb_schedule_c_lead_sheet",
                "smb_profit_and_loss",
                "smb_balance_sheet",
                "smb_cash_flow_direct",
                "smb_1099_nec_worksheet",
                "smb_1040_es_safe_harbor",
                "smb_review_and_exceptions",
                "rag_search",
            ],
        )
        # Ensure slug & db_path are never exposed in tool parameters
        for tool in SMB_ASK_TOOLS:
            props = tool["function"]["parameters"].get("properties", {})
            self.assertNotIn("slug", props)
            self.assertNotIn("db_path", props)

        self.assertIn("IRC § 274(n)", SMB_SMALL_MODEL_SYSTEM_PROMPT)
        self.assertIn("OBBBA", SMB_SMALL_MODEL_SYSTEM_PROMPT)
        self.assertIn("IRC § 6654", SMB_SMALL_MODEL_SYSTEM_PROMPT)

    def test_run_local_llm_chat_smb_scope_blocks_overrides_and_strips_think(self):
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            seed_res = seed_demo_workspace(data_dir=ddir)
            slug = seed_res["slug"]

            # Direct dispatch blocks write tools & strips slug/db_path overrides
            blocked = dispatch_smb_ask_tool(
                "ledger_post",
                {"entry_date": "2026-01-01"},
                slug=slug,
                data_dir=ddir,
            )
            self.assertIn("error", blocked)
            self.assertIn("not permitted", blocked["error"].lower())

            pnl = dispatch_smb_ask_tool(
                "smb_profit_and_loss",
                {"slug": "../evil", "db_path": "/etc/passwd"},
                slug=slug,
                data_dir=ddir,
            )
            self.assertEqual(pnl["slug"], slug)
            self.assertIn("book_net_income", pnl)

            bs = dispatch_smb_ask_tool(
                "smb_balance_sheet",
                {"as_of": "2026-12-31"},
                slug=slug,
                data_dir=ddir,
            )
            self.assertTrue(bs["balanced"])

            es = dispatch_smb_ask_tool(
                "smb_1040_es_safe_harbor",
                {"tax_year": 2026},
                slug=slug,
                data_dir=ddir,
            )
            self.assertEqual(es["prior_year_safe_harbor_pct"], "110%")
            self.assertEqual(es["payments_made"], "$6,000.00")

            rev = dispatch_smb_ask_tool(
                "smb_review_and_exceptions",
                {"status": "all"},
                slug=slug,
                data_dir=ddir,
            )
            self.assertGreaterEqual(rev["counts_by_status"]["needs_review"], 10)
            self.assertEqual(rev["counts_by_status"]["ask_client"], 1)
            self.assertEqual(rev["reconciliations"]["finalized_count"], 1)

            # Live mock loopback OpenAI-compatible LLM server
            captured_payloads: List[Dict[str, Any]] = []
            turn = {"n": 0}

            class _MockSmallModelHandler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    return

                def do_POST(self):  # noqa: N802
                    clen = int(self.headers.get("Content-Length", "0"))
                    req_obj = json.loads(self.rfile.read(clen).decode("utf-8"))
                    captured_payloads.append(req_obj)
                    turn["n"] += 1

                    if turn["n"] == 1:
                        # Model calls 1099-NEC and Schedule C tools while attempting malicious slug/db_path overrides
                        resp_obj = {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "<think>Call 1099-NEC and Schedule C tools first.</think>",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "smb_1099_nec_worksheet",
                                                    "arguments": json.dumps(
                                                        {
                                                            "tax_year": 2026,
                                                            "slug": "../other-client",
                                                            "db_path": "/tmp/evil.sqlite",
                                                        }
                                                    ),
                                                },
                                            },
                                            {
                                                "id": "call_2",
                                                "type": "function",
                                                "function": {
                                                    "name": "smb_schedule_c_lead_sheet",
                                                    "arguments": json.dumps(
                                                        {
                                                            "tax_year": 2026,
                                                            "slug": "firm",
                                                            "db_path": "/etc/passwd",
                                                        }
                                                    ),
                                                },
                                            },
                                        ],
                                    }
                                }
                            ]
                        }
                    else:
                        # Verify tool outputs were fed back to the model
                        tool_msgs = [m for m in req_obj["messages"] if m.get("role") == "tool"]
                        t1 = json.loads(tool_msgs[0]["content"])
                        t2 = json.loads(tool_msgs[1]["content"])
                        rep_names = ", ".join(v["vendor_name"] for v in t1["reportable_vendors"])
                        reply_text = (
                            "<think>Verified exact figures from tools; formatting clean CPA reply.</think>"
                            f"Reportable TY2026 1099-NEC vendors (threshold {t1['threshold']}): {rep_names}. "
                            f"Schedule C Line 31 Net Profit: {t2['line_31_net_profit']} "
                            f"(includes {t2['book_to_tax_m1_bridge']['meals_50pct_disallowed']} 50% meals add-back per IRC § 274(n))."
                        )
                        resp_obj = {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": reply_text,
                                    }
                                }
                            ]
                        }

                    raw = json.dumps(resp_obj).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            llm_srv = HTTPServer(("127.0.0.1", 0), _MockSmallModelHandler)
            th = threading.Thread(target=llm_srv.serve_forever, daemon=True)
            th.start()
            try:
                res = run_local_llm_chat(
                    base_url=f"http://127.0.0.1:{llm_srv.server_address[1]}/v1",
                    model="qwen3:4b",
                    user_message="Who needs a 2026 1099-NEC and what is our Schedule C net profit?",
                    workspace_slug=slug,
                    data_dir=ddir,
                    rag_path=ddir / "rag.sqlite",
                    no_think=True,
                )
            finally:
                llm_srv.shutdown()
                llm_srv.server_close()
                th.join(timeout=2)

            # Verify compact 8-tool payload (<= 8) + /no_think + generous max_tokens
            self.assertEqual(len(captured_payloads), 2)
            first_req = captured_payloads[0]
            self.assertEqual(len(first_req["tools"]), 8)
            self.assertEqual(first_req["max_tokens"], 4096)
            self.assertTrue(first_req["messages"][0]["content"].startswith("/no_think"))

            # Verify tool_trace captured stripped args and exact workspace results
            self.assertEqual(res["tool_scope"], "smb")
            self.assertEqual(res["workspace_slug"], slug)
            self.assertEqual(len(res["tool_trace"]), 2)
            for tr in res["tool_trace"]:
                self.assertNotIn("slug", tr["args"])
                self.assertNotIn("db_path", tr["args"])
                self.assertEqual(tr["result"]["slug"], slug)

            # Verify 1099-NEC & Schedule C exact values in reply and trace
            w1099_res = res["tool_trace"][0]["result"]
            sc_res = res["tool_trace"][1]["result"]
            self.assertEqual(w1099_res["threshold"], "$2,000.00")
            self.assertEqual(
                sorted(v["vendor_name"] for v in w1099_res["reportable_vendors"]),
                ["Barker Tax & Legal PC", "Carlos Mendez Excavation"],
            )
            self.assertEqual(
                [v["vendor_name"] for v in w1099_res["excluded_card_tpso_vendors"]],
                ["Summit Trenching Services"],
            )
            self.assertEqual(sc_res["book_to_tax_m1_bridge"]["meals_50pct_disallowed"], "$720.00")

            # Verify `<think>` was stripped from reply and preserved in reasoning_trace
            self.assertNotIn("<think>", res["reply"])
            self.assertNotIn("</think>", res["reply"])
            self.assertIn("Carlos Mendez Excavation", res["reply"])
            self.assertIn("$720.00", res["reply"])
            self.assertEqual(len(res["reasoning_trace"]), 2)

            # Security: allow_private_lan=False blocks LAN IP; allow_private_lan=True still blocks public & metadata IPs
            with self.assertRaises(ValueError):
                run_local_llm_chat("http://192.168.1.50:11434/v1", "qwen3:8b", "hi", allow_private_lan=False)
            with self.assertRaises(ValueError):
                run_local_llm_chat("http://8.8.8.8:11434/v1", "qwen3:8b", "hi", allow_private_lan=True)
            with self.assertRaises(ValueError):
                run_local_llm_chat("http://169.254.169.254/v1", "qwen3:8b", "hi", allow_private_lan=True)


class TestM8EndpointModelDetection(unittest.TestCase):
    def test_detect_local_llm_endpoints_parses_ollama_and_openai_models(self):
        class _OllamaMock(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/api/tags":
                    body = {
                        "models": [
                            {"name": "qwen3:4b", "size": 2500000000},
                            {"name": "qwen3:8b", "size": 5200000000},
                        ]
                    }
                elif self.path == "/api/tags-empty":
                    body = {"models": []}
                elif self.path == "/v1/models":
                    body = {"data": [{"id": "local-qwen3-8b"}, {"id": "llama3.1:8b"}]}
                elif self.path == "/health":
                    body = {"status": "ok"}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _OllamaMock)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            eps = detect_local_llm_endpoints(
                candidates=[
                    {
                        "name": "Ollama Mock",
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "health_url": f"http://127.0.0.1:{port}/api/tags",
                        "models_url": None,
                    },
                    {
                        "name": "Ollama Empty Mock",
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "health_url": f"http://127.0.0.1:{port}/api/tags-empty",
                        "models_url": None,
                    },
                    {
                        "name": "llama.cpp Mock",
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "health_url": f"http://127.0.0.1:{port}/health",
                        "models_url": f"http://127.0.0.1:{port}/v1/models",
                    },
                ]
            )
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

        self.assertEqual(len(eps), 3)
        self.assertEqual(eps[0]["status"], "online")
        self.assertEqual(eps[0]["models"], ["qwen3:4b", "qwen3:8b"])
        self.assertEqual(eps[1]["status"], "online")
        self.assertEqual(eps[1]["models"], [])
        self.assertEqual(eps[2]["status"], "online")
        self.assertEqual(eps[2]["models"], ["local-qwen3-8b", "llama3.1:8b"])


class TestM8SeedDemoHTTPAndStrictCSP(unittest.TestCase):
    def test_seed_demo_http_route_tieouts_reports_and_uncovered_payees(self):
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
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Seed demo client over live HTTP
                st, demo = _http_json(opener, base, "/api/smb/seed-demo", token, {})
                self.assertEqual(st, 200)
                self.assertEqual(demo["slug"], "apex-plumbing-demo")
                self.assertEqual(demo["display_name"], "Apex Plumbing & Drain LLC")
                self.assertEqual(demo["batches_imported"], 8)
                self.assertTrue(demo["all_batches_tied_zero"])
                self.assertTrue(demo["q1_reconciled"])
                self.assertGreaterEqual(demo["total_rows_imported"], 80)

                # 2. Verify all 8 batches tied out to $0.00 via GET /api/smb/batches
                _, batches_resp = _http_json(
                    opener, base, "/api/smb/batches?slug=apex-plumbing-demo", token
                )
                self.assertEqual(len(batches_resp["batches"]), 8)
                for b in batches_resp["batches"]:
                    self.assertTrue(b["reconciled_tie_out"])
                    self.assertEqual(b["variance_cents"], 0)

                # 3. Schedule C Lead Sheet populated with exact M-1 bridge & owner draws memo
                _, sc = _http_json(
                    opener, base, "/api/smb/reports/schedule-c?slug=apex-plumbing-demo&tax_year=2026", token
                )
                self.assertGreater(sc["line_1_gross_receipts_cents"], 10_000_000)
                self.assertGreater(sc["line_31_tentative_profit_cents"], 5_000_000)
                self.assertEqual(sc["book_to_tax_bridge"]["meals_50pct_disallowed_cents"], 72_000)
                self.assertTrue(sc["book_to_tax_bridge"]["reconciles"])
                self.assertEqual(sc["owner_equity_memo"]["owner_draws_cents"], 18_500)

                # 4. 1099-NEC worksheet populated with OBBBA $2,000 threshold, W-9 chase, card exclusion & legal override
                _, w1099 = _http_json(
                    opener, base, "/api/smb/reports/1099-nec?slug=apex-plumbing-demo&tax_year=2026", token
                )
                self.assertEqual(w1099["threshold_cents"], 200_000)
                self.assertEqual(
                    sorted(v["vendor_name"] for v in w1099["reportable_vendors"]),
                    ["Barker Tax & Legal PC", "Carlos Mendez Excavation"],
                )
                self.assertEqual(
                    [w["vendor_name"] for w in w1099["w9_chase_list"]],
                    ["Carlos Mendez Excavation"],
                )
                summit = next(v for v in w1099["vendors"] if v["vendor_name"] == "Summit Trenching Services")
                self.assertFalse(summit["requires_1099_nec"])
                self.assertEqual(summit["excluded_card_or_tpso_cents"], 260_000)

                # 5. 1040-ES safe harbor populated ($24,000 prior tax, $155,000 AGI -> 110%, $6,000 Q1 paid)
                _, es = _http_json(
                    opener, base, "/api/smb/reports/1040-es?slug=apex-plumbing-demo&tax_year=2026", token
                )
                self.assertEqual(es["prior_year_safe_harbor_pct"], "110%")
                self.assertEqual(es["prior_year_safe_harbor_cents"], 2_640_000)
                self.assertEqual(es["payments_made_cents"], 600_000)
                self.assertGreater(es["quarterly_installment_cents"], 0)

                # 6. Review queue has all 8 uncovered trade payees (`suggestion_source == 'none'`) + de_minimis + ask_client
                _, nr_q = _http_json(
                    opener, base, "/api/smb/review-queue?slug=apex-plumbing-demo&status=needs_review", token
                )
                uncovered_payees = {
                    g["norm_payee"]
                    for g in nr_q["groups"]
                    if g["suggestion_source"] == "none"
                }
                for expected_payee in DEMO_UNCOVERED_TRADE_PAYEES:
                    self.assertIn(
                        expected_payee,
                        uncovered_payees,
                        f"Missing uncovered trade payee {expected_payee} for Local AI Classifier demo",
                    )
                self.assertTrue(
                    any(g.get("has_de_minimis_flag") for g in nr_q["groups"]),
                    "Expected $3,850 sewer camera de_minimis flag in needs_review queue",
                )
                _, ask_q = _http_json(
                    opener, base, "/api/smb/review-queue?slug=apex-plumbing-demo&status=ask_client", token
                )
                self.assertEqual(ask_q["total_groups"], 1)

                # 7. Calling seed-demo again with overwrite=False rejects; overwrite=True recreates cleanly
                with self.assertRaises(urllib.error.HTTPError) as err_dup:
                    _http_json(opener, base, "/api/smb/seed-demo", token, {"overwrite": False})
                self.assertEqual(err_dup.exception.code, 400)
                err_dup.exception.close()

                st2, demo2 = _http_json(opener, base, "/api/smb/seed-demo", token, {"overwrite": True})
                self.assertEqual(st2, 200)
                self.assertEqual(demo2["slug"], "apex-plumbing-demo")
                self.assertTrue(demo2["all_batches_tied_zero"])
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)

    def test_strict_csp_zero_inline_handlers_and_node_syntax_check(self):
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
        js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

        # Strict CSP checks on HTML
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE))
        self.assertIsNone(re.search(r"<style\b", html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE))

        # Strict CSP & offline checks on CSS & JS
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)
        self.assertIsNone(re.search(r"\sstyle\s*=", js, re.IGNORECASE))
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", js, re.IGNORECASE))
        self.assertNotIn("alert(", js)

        # Verify key M8 UX elements exist
        for marker in (
            'id="btn-seed-demo"',
            'id="llm-onboarding-bar"',
            'id="detected-llm-models"',
            'id="classify-allow-lan"',
            'id="chat-allow-lan"',
            'id="chat-no-think"',
            'id="chat-auto-send-chip"',
            'id="ask-starter-chips"',
            "Load Sample Client (Apex Plumbing Demo)",
        ):
            self.assertIn(marker, html)

        # Verify JS syntax via `node --check`
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Expected `node` to be available for JS syntax check")
        proc = subprocess.run(
            [node_bin, "--check", str(STATIC_DIR / "app.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")
        self.assertIn("renderMarkdownSafe(", js)
        self.assertIn(".md-prose", css)
        self.assertIn(".adv-panel:not(.active) { display: none !important; }", css)

    def test_ollama_native_chat_no_think_and_prefix_think_stripping(self):
        from local_cpa.web import _extract_think_blocks

        # Prefix-injected `...</think>` (Qwen3-4B-Thinking-2507 template style) + truncated `<think>`
        clean, thoughts = _extract_think_blocks("Thinking before closing tag.\n</think>\n\nExact CPA answer.<think>cutoff")
        self.assertEqual(clean, "Exact CPA answer.")
        self.assertEqual(thoughts, ["Thinking before closing tag.", "cutoff"])

        with tempfile.TemporaryDirectory() as tmp:
            ddir = Path(tmp)
            seed_demo_workspace(slug="apex-plumbing-demo", data_dir=ddir)
            seen_paths: list[str] = []
            seen_payloads: list[dict] = []

            class _NativeOllamaChatHandler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    return

                def do_POST(self):  # noqa: N802
                    seen_paths.append(self.path)
                    ln = int(self.headers.get("Content-Length", "0"))
                    req_obj = json.loads(self.rfile.read(ln).decode("utf-8"))
                    seen_payloads.append(req_obj)
                    if len(seen_payloads) == 1:
                        resp_obj = {
                            "message": {
                                "role": "assistant",
                                "content": "Checking 1099-NEC...</think>\n\n",
                                "tool_calls": [
                                    {
                                        "id": "call_ollama_1",
                                        "function": {
                                            "index": 0,
                                            "name": "smb_1099_nec_worksheet",
                                            "arguments": {"tax_year": 2026, "slug": "../bad"},
                                        },
                                    }
                                ],
                            }
                        }
                    else:
                        tool_msg = [m for m in req_obj["messages"] if m.get("role") == "tool"][0]
                        self.server.last_tool_msg = tool_msg  # type: ignore[attr-defined]
                        t_data = json.loads(tool_msg["content"])
                        resp_obj = {
                            "message": {
                                "role": "assistant",
                                "content": f"TY2026 threshold is {t_data['threshold']}.",
                            }
                        }
                    raw = json.dumps(resp_obj).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = HTTPServer(("127.0.0.1", 0), _NativeOllamaChatHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                res = run_local_llm_chat(
                    base_url=f"http://127.0.0.1:{srv.server_address[1]}/api",
                    model="qwen3:8b",
                    user_message="What is the 2026 1099-NEC threshold?",
                    workspace_slug="apex-plumbing-demo",
                    data_dir=ddir,
                    no_think=True,
                )
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)

            self.assertEqual(seen_paths, ["/api/chat", "/api/chat"])
            self.assertFalse(seen_payloads[0]["think"])
            self.assertFalse(seen_payloads[0]["stream"])
            self.assertEqual(seen_payloads[1]["messages"][-1]["tool_name"], "smb_1099_nec_worksheet")
            self.assertIsInstance(
                seen_payloads[1]["messages"][-2]["tool_calls"][0]["function"]["arguments"],
                dict,
            )
            self.assertEqual(res["reply"], "TY2026 threshold is $2,000.00.")
            self.assertEqual(res["reasoning_trace"], ["Checking 1099-NEC..."])

    def test_chat_stream_ndjson_progress_and_deltas(self):
        with tempfile.TemporaryDirectory() as tmp:
            ddir = Path(tmp)
            seed_demo_workspace(slug="apex-plumbing-demo", data_dir=ddir)
            turn = {"n": 0}

            class _StreamOllamaMock(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    return

                def do_POST(self):  # noqa: N802
                    ln = int(self.headers.get("Content-Length", "0"))
                    _ = json.loads(self.rfile.read(ln).decode("utf-8"))
                    turn["n"] += 1
                    if turn["n"] == 1:
                        lines = [
                            json.dumps({"message": {"role": "assistant", "thinking": "Checking schedule C..."}, "done": False}),
                            json.dumps({
                                "message": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "id": "call_s1",
                                            "function": {"index": 0, "name": "smb_schedule_c_lead_sheet", "arguments": {"tax_year": 2026}},
                                        }
                                    ],
                                },
                                "done": True,
                            }),
                        ]
                    else:
                        lines = [
                            json.dumps({"message": {"role": "assistant", "content": "**Line 31:** "}, "done": False}),
                            json.dumps({"message": {"role": "assistant", "content": "$90,627.00"}, "done": True}),
                        ]
                    raw = ("\n".join(lines) + "\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            ollama_srv = HTTPServer(("127.0.0.1", 0), _StreamOllamaMock)
            th_o = threading.Thread(target=ollama_srv.serve_forever, daemon=True)
            th_o.start()

            srv = create_server(
                host="127.0.0.1",
                port=0,
                ledger_path=ddir / "legacy.sqlite",
                rag_path=ddir / "rag.sqlite",
                data_dir=ddir,
            )
            token = srv.session_token
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                req = urllib.request.Request(
                    base + "/api/chat/stream",
                    data=json.dumps({
                        "base_url": f"http://127.0.0.1:{ollama_srv.server_address[1]}/api",
                        "model": "qwen3:8b",
                        "message": "Summarize Schedule C Line 31",
                        "slug": "apex-plumbing-demo",
                        "no_think": True,
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-LocalCPA-Token": token,
                    },
                )
                with opener.open(req, timeout=15) as r:
                    events = [json.loads(line.decode("utf-8")) for line in r if line.strip()]
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)
                ollama_srv.shutdown()
                ollama_srv.server_close()
                th_o.join(timeout=2)

            event_types = [e["event"] for e in events]
            self.assertIn("start", event_types)
            self.assertIn("tool_start", event_types)
            self.assertIn("tool_done", event_types)
            self.assertIn("delta", event_types)
            self.assertEqual(event_types[-1], "done")
            done_ev = events[-1]["result"]
            self.assertEqual(done_ev["reply"], "**Line 31:** $90,627.00")
            self.assertEqual(done_ev["tool_trace"][0]["tool"], "smb_schedule_c_lead_sheet")

    def test_institutional_asc842_tool_selection_num_ctx_and_empty_reply_guard(self):
        from local_cpa.web import _openai_tool_schemas, _select_institutional_tools

        all_tools = _openai_tool_schemas(allow_ledger_writes=False)
        self.assertEqual(len(all_tools), 32)

        # 1. Verify all 7 Institutional demo chip prompts select the exact target calculator(s) in <= 10 compact tools
        demo_cases = [
            (
                "Calculate an ASC 842 operating lease commencement JE and amortization schedule for a 5-year lease with $50,000 annual payments, 6% discount rate, paid at period end.",
                {"calc_lease"},
            ),
            (
                "Under the 2024 OMB 2 CFR Part 200 revision, if an entity expends $12,000,000 in federal awards and is a low-risk auditee, what is the Type A threshold and required percentage-of-coverage?",
                {"calc_single_audit"},
            ),
            (
                "Compute 2026 Schedule SE tax and IRC § 199A QBI deduction for a single non-SSTB consultant with $160,000 net Schedule C profit and $140,000 taxable income before QBI.",
                {"calc_schedule_se", "calc_qbi_199a"},
            ),
            (
                "Compute 2026 federal ordinary income tax for a Married Filing Jointly couple with $320,000 wages, $38,000 state and local taxes paid, and $18,000 charitable gifts.",
                {"calc_tax1040"},
            ),
            (
                "For a 3-year municipal GASB 96 SBITA ($40,000/yr at 4% rate) with $5,000 preliminary project cost, $12,000 initial implementation, and $3,000 training, what is capitalized vs. expensed?",
                {"calc_sbita"},
            ),
            (
                "Compute a Monetary Unit Sample (AU-C 530) for a $2,500,000 AR population with $75,000 tolerable misstatement, $10,000 expected misstatement, and 5% risk of incorrect acceptance.",
                {"calc_audit_sample"},
            ),
            (
                "Generate the IRS Pub. 946 MACRS 5-year Half-Year depreciation schedule for $85,000 of plumbing service equipment.",
                {"calc_macrs"},
            ),
        ]
        for prompt_text, expected_tools in demo_cases:
            selected = _select_institutional_tools(prompt_text, all_tools, max_tools=10)
            selected_names = {t["function"]["name"] for t in selected}
            self.assertLessEqual(len(selected), 10)
            self.assertLess(len(json.dumps(selected)), 8000)
            self.assertTrue(
                expected_tools.issubset(selected_names),
                f"Expected {expected_tools} in {selected_names} for prompt: {prompt_text}",
            )

        # 2. Verify Ollama num_ctx >= 16384 + end-to-end Institutional ASC 842 calc_lease execution + post-tool empty fallback
        seen_reqs: list[dict] = []
        mode = {"behavior": "normal"}

        class _InstOllamaMock(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_POST(self):  # noqa: N802
                ln = int(self.headers.get("Content-Length", "0"))
                req_obj = json.loads(self.rfile.read(ln).decode("utf-8"))
                seen_reqs.append(req_obj)

                if mode["behavior"] == "empty_first_turn":
                    # Simulates truncated/broken upstream returning empty content & zero tool_calls
                    body = json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}) + "\n"
                elif len(seen_reqs) == 1:
                    body = json.dumps({
                        "message": {
                            "role": "assistant",
                            "tool_calls": [{
                                "id": "call_lease_1",
                                "function": {
                                    "index": 0,
                                    "name": "calc_lease",
                                    "arguments": {
                                        "pmt": 50000,
                                        "years": 5,
                                        "rate": 0.06,
                                        "due": False,
                                        "std": "ASC 842",
                                        "schedule": True,
                                    },
                                },
                            }],
                        },
                        "done": True,
                    }) + "\n"
                elif mode["behavior"] == "empty_after_tool":
                    body = json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}) + "\n"
                else:
                    tool_msg = [m for m in req_obj["messages"] if m.get("role") == "tool"][0]
                    lease_res = json.loads(tool_msg["content"])
                    body = json.dumps({
                        "message": {
                            "role": "assistant",
                            "content": f"ASC 842 Lease Liability: ${lease_res['lease_liability']:,.2f}",
                        },
                        "done": True,
                    }) + "\n"

                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        ollama_srv = HTTPServer(("127.0.0.1", 0), _InstOllamaMock)
        th_o = threading.Thread(target=ollama_srv.serve_forever, daemon=True)
        th_o.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ddir = Path(tmp)
                asc842_q = demo_cases[0][0]

                # 2a. Normal Institutional ASC 842 run
                res = run_local_llm_chat(
                    base_url=f"http://127.0.0.1:{ollama_srv.server_address[1]}/api",
                    model="qwen3:8b",
                    user_message=asc842_q,
                    ledger_path=ddir / "legacy.sqlite",
                    rag_path=ddir / "rag.sqlite",
                    no_think=True,
                )
                self.assertEqual(res["tool_scope"], "institutional")
                self.assertGreaterEqual(seen_reqs[0]["options"]["num_ctx"], 16384)
                self.assertLessEqual(len(seen_reqs[0]["tools"]), 10)
                self.assertEqual(res["tool_trace"][0]["tool"], "calc_lease")
                self.assertIn("210,618.19", res["reply"])

                # 2b. Empty final turn after tool call falls back to deterministic Markdown summary (never empty!)
                seen_reqs.clear()
                mode["behavior"] = "empty_after_tool"
                res_fb = run_local_llm_chat(
                    base_url=f"http://127.0.0.1:{ollama_srv.server_address[1]}/api",
                    model="qwen3:8b",
                    user_message=asc842_q,
                    ledger_path=ddir / "legacy.sqlite",
                    rag_path=ddir / "rag.sqlite",
                    no_think=True,
                )
                self.assertIn("calc_lease", res_fb["reply"])
                self.assertTrue(len(res_fb["reply"]) > 20)

                # 2c. Empty first turn with zero tool calls MUST raise RuntimeError / stream error (never blank green card!)
                seen_reqs.clear()
                mode["behavior"] = "empty_first_turn"
                with self.assertRaises(RuntimeError):
                    run_local_llm_chat(
                        base_url=f"http://127.0.0.1:{ollama_srv.server_address[1]}/api",
                        model="qwen3:8b",
                        user_message=asc842_q,
                        ledger_path=ddir / "legacy.sqlite",
                        rag_path=ddir / "rag.sqlite",
                        no_think=True,
                    )

                srv = create_server(
                    host="127.0.0.1",
                    port=0,
                    ledger_path=ddir / "legacy.sqlite",
                    rag_path=ddir / "rag.sqlite",
                    data_dir=ddir,
                )
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{srv.server_address[1]}/api/chat/stream",
                        data=json.dumps({
                            "base_url": f"http://127.0.0.1:{ollama_srv.server_address[1]}/api",
                            "model": "qwen3:8b",
                            "message": asc842_q,
                            "no_think": True,
                        }).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-LocalCPA-Token": srv.session_token,
                        },
                    )
                    with opener.open(req, timeout=15) as r:
                        events = [json.loads(line.decode("utf-8")) for line in r if line.strip()]
                    self.assertEqual(events[-1]["event"], "error")
                    self.assertNotIn("done", [e["event"] for e in events])
                finally:
                    srv.shutdown()
                    srv.server_close()
                    th.join(timeout=2)
        finally:
            ollama_srv.shutdown()
            ollama_srv.server_close()
            th_o.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
