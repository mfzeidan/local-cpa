"""Regression tests for v0.5.1 Security, MCP, Net-Guard, Web, Corpus & RAG hardening."""
from __future__ import annotations

import http.client
import io
import json
import os
import socket
import sqlite3
import stat
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from local_cpa import agent_mcp, corpus, net_guard, rag, setup_wizard, web
from local_cpa.agent_mcp import create_mcp_http_server, handle_smb_agent_tool_call
from local_cpa.workspaces import create_workspace, resolve_workspace_paths


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        payload = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


class TestSetupWizardHardening(unittest.TestCase):
    def test_cloud_clients_require_acknowledge_cloud_egress(self) -> None:
        for client in ("grok", "codex", "claude", "cursor"):
            with self.assertRaises(PermissionError):
                setup_wizard.configure_mcp_client(client)

        codex_cfg = setup_wizard.configure_mcp_client("codex", acknowledge_cloud_egress=True)
        self.assertEqual(codex_cfg["client"], "codex")
        self.assertIn("irc_7216_warning", codex_cfg)
        self.assertIn("IRC § 7216", codex_cfg["irc_7216_warning"])
        self.assertTrue(codex_cfg["cloud_egress_acknowledged"])

        grok_cfg = setup_wizard.configure_mcp_client("grok", acknowledge_cloud_egress=True)
        self.assertEqual(grok_cfg["client"], "grok")
        self.assertIn("irc_7216_warning", grok_cfg)
        self.assertTrue(grok_cfg["cloud_egress_acknowledged"])

    def test_probe_json_and_http_block_non_loopback_via_net_guard(self) -> None:
        with mock.patch("local_cpa.net_guard._connect_pinned_socket") as m_conn:
            for bad_url in (
                "http://169.254.169.254/latest/meta-data/",
                "https://example.com/api/tags",
                "http://10.0.0.1:11434/api/tags",
                "file:///etc/passwd",
            ):
                ok, payload = setup_wizard._probe_json(bad_url, timeout=0.5)
                self.assertFalse(ok, f"_probe_json should reject {bad_url}")
                self.assertIsNone(payload)
                self.assertFalse(setup_wizard._probe_http(bad_url, timeout=0.5))
            m_conn.assert_not_called()


class TestNetGuardDualStack(unittest.TestCase):
    def test_resolve_and_validate_ips_deduplicates_and_preserves_order(self) -> None:
        fake_infos = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 11434, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11434)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 11434, 0, 0)),
        ]
        with mock.patch("socket.getaddrinfo", return_value=fake_infos):
            ips, host, port = net_guard.resolve_and_validate_ips("http://localhost:11434/api/tags")
        self.assertEqual(ips, ["::1", "127.0.0.1"])
        self.assertEqual(host, "localhost")
        self.assertEqual(port, 11434)

    def test_build_pinned_opener_falls_back_across_dual_stack_ips(self) -> None:
        srv = HTTPServer(("127.0.0.1", 0), _OkHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # First IP (::1) will fail (server is IPv4-only on 127.0.0.1), second IP (127.0.0.1) succeeds
            opener = net_guard.build_pinned_opener(["::1", "127.0.0.1"], "localhost")
            with opener.open(f"http://localhost:{port}/health", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

            # Backward compat: single IP string still works
            single_opener = net_guard.build_pinned_opener("127.0.0.1", "localhost")
            with single_opener.open(f"http://localhost:{port}/health", timeout=3) as resp2:
                self.assertEqual(resp2.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


class TestAgentMcpHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.token = "v051-test-token"
        self.srv = create_mcp_http_server(
            host="127.0.0.1",
            port=0,
            profile="smb-agent",
            allow_ledger_writes=False,
            bearer_token=self.token,
            data_dir=self.data_dir,
        )
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _post_raw(self, body: bytes, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/mcp", body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_seed_demo_blocked_in_draft_mode_writes_zero_rows(self) -> None:
        with self.assertRaises(PermissionError) as ctx:
            handle_smb_agent_tool_call(
                "smb_create_workspace",
                {"slug": "draft-demo", "seed_demo": True},
                allow_ledger_writes=False,
                data_dir=self.data_dir,
            )
        self.assertIn("OPENING", str(ctx.exception))
        self.assertFalse((self.data_dir / "books" / "draft-demo").exists())

    def test_batch_rejects_unknown_session_id_even_with_initialize(self) -> None:
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ]
        status, _, raw = self._post_raw(
            json.dumps(batch).encode("utf-8"),
            {
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Mcp-Session-Id": "00000000000000000000000000000000",
            },
        )
        self.assertEqual(status, 404)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["error"]["code"], -32004)

    def test_sessions_lock_released_before_send_json_on_invalid_session(self) -> None:
        lock_held_during_send: list[bool] = []
        orig_send_json = self.srv.RequestHandlerClass._send_json

        def _spy_send_json(handler_self, payload, status, extra_headers=None):
            # Try acquiring sessions_lock non-blocking: if it succeeds, lock was properly released
            acquired = self.srv.sessions_lock.acquire(blocking=False)
            if acquired:
                self.srv.sessions_lock.release()
            lock_held_during_send.append(not acquired)
            return orig_send_json(handler_self, payload, status, extra_headers=extra_headers)

        with mock.patch.object(self.srv.RequestHandlerClass, "_send_json", _spy_send_json):
            status, _, _ = self._post_raw(
                json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode("utf-8"),
                {
                    "Host": f"127.0.0.1:{self.port}",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.token}",
                    "Mcp-Session-Id": "deadbeefdeadbeefdeadbeefdeadbeef",
                },
            )
        self.assertEqual(status, 404)
        self.assertEqual(lock_held_during_send, [False])

    def test_surrogate_escaped_bearer_token_returns_401_not_500(self) -> None:
        # Send raw HTTP bytes containing a non-UTF-8 byte (0xff) in Authorization header
        # Python's http.server decodes headers with iso-8859-1 or surrogateescape; also test
        # direct surrogateescape on server bearer_token.
        self.srv.bearer_token = "tok-\udcff"
        status, _, raw = self._post_raw(
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}).encode("utf-8"),
            {
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "Authorization": "Bearer wrong-token",
            },
        )
        self.assertEqual(status, 401)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["error"]["code"], -32001)

    def test_tool_count_docstrings_updated_to_25(self) -> None:
        self.assertIn("25", agent_mcp.__doc__ or "")
        self.assertNotIn("22", agent_mcp.__doc__ or "")
        self.assertIn("25", handle_smb_agent_tool_call.__doc__ or "")
        self.assertNotIn("22", handle_smb_agent_tool_call.__doc__ or "")


class TestWebHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        create_workspace("acme-web", "Acme Web LLC", data_dir=self.data_dir)
        self.ledger_path = self.data_dir / "ledger.sqlite"
        self.rag_path = self.data_dir / "rag.sqlite"
        self.srv = web.create_server(
            host="127.0.0.1",
            port=0,
            ledger_path=self.ledger_path,
            rag_path=self.rag_path,
            data_dir=self.data_dir,
        )
        self.port = self.srv.server_address[1]
        self.token = self.srv.session_token
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {
                "Host": f"127.0.0.1:{self.port}",
                "X-LocalCPA-Token": self.token,
            }
            raw_body = b""
            if body is not None:
                raw_body = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
                headers["Origin"] = f"http://127.0.0.1:{self.port}"
            conn.request(method, path, body=raw_body if body is not None else None, headers=headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_reclass_and_reverse_reopen_forward_reviewed_by(self) -> None:
        with mock.patch("local_cpa.web.reclass_posted_entry", return_value={"ok": True}) as m_reclass:
            status, _, _ = self._req(
                "POST",
                "/api/smb/reclass",
                {
                    "slug": "acme-web",
                    "entry_id": 1,
                    "from_account_code": "5000",
                    "to_account_code": "5100",
                    "amount_cents": 1000,
                    "reclass_date": "2026-03-01",
                    "reason": "fix class",
                    "actor": "staff",
                    "reviewed_by": "partner_cpa",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(m_reclass.call_args.kwargs["reviewed_by"], "partner_cpa")

        with mock.patch("local_cpa.web.reverse_and_reopen_txn", return_value={"ok": True}) as m_rev:
            status, _, _ = self._req(
                "POST",
                "/api/smb/reverse-reopen",
                {
                    "slug": "acme-web",
                    "bank_txn_id": 42,
                    "reversal_date": "2026-03-02",
                    "reason": "reopen",
                    "actor": "staff",
                    "reviewed_by": "partner_cpa",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(m_rev.call_args.kwargs["reviewed_by"], "partner_cpa")

    def test_institutional_chat_passes_data_dir_to_handle_tool_call(self) -> None:
        responses = [
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "calc_expr",
                                            "arguments": json.dumps({"expr": "1 + 1"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            ).encode("utf-8"),
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "The answer is 2.",
                            }
                        }
                    ]
                }
            ).encode("utf-8"),
        ]

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        call_iter = iter(responses)

        class _FakeOpener:
            def open(self, req, timeout=180):
                return _FakeResp(next(call_iter))

        with mock.patch("local_cpa.web.resolve_and_validate_ips", return_value=(["127.0.0.1"], "127.0.0.1", 11434)), \
             mock.patch("local_cpa.web._build_strict_loopback_opener", return_value=_FakeOpener()), \
             mock.patch("local_cpa.web.handle_tool_call", return_value={"result": "2"}) as m_tool:
            res = web.run_local_llm_chat(
                base_url="http://127.0.0.1:11434/v1",
                model="test-model",
                user_message="What is 1 + 1?",
                ledger_path=self.ledger_path,
                rag_path=self.rag_path,
                data_dir=self.data_dir,
                tool_scope="institutional",
            )
            self.assertEqual(res["reply"], "The answer is 2.")
            self.assertEqual(m_tool.call_args.kwargs["data_dir"], self.data_dir)

    def test_ollama_stream_enforces_16mib_cap_on_newline_free_payload(self) -> None:
        max_bytes = 16 * 1024 * 1024

        class _HugeNoNewlineStream:
            def __init__(self) -> None:
                self.readline_args: list[int] = []

            def readline(self, size: int = -1) -> bytes:
                self.readline_args.append(size)
                return b"A" * size

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        fake_stream = _HugeNoNewlineStream()

        class _FakeOpener:
            def open(self, req, timeout=180):
                return fake_stream

        with mock.patch("local_cpa.web.resolve_and_validate_ips", return_value=(["127.0.0.1"], "127.0.0.1", 11434)), \
             mock.patch("local_cpa.web._build_strict_loopback_opener", return_value=_FakeOpener()):
            with self.assertRaises(ValueError) as ctx:
                web.run_local_llm_chat(
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen3:8b",
                    user_message="hello",
                    data_dir=self.data_dir,
                    on_event=lambda ev: None,
                )
        self.assertIn("16 MiB", str(ctx.exception))
        self.assertEqual(fake_stream.readline_args, [max_bytes + 1])

    def test_get_workpapers_xlsx_renders_in_memory_without_disk_writes(self) -> None:
        paths = resolve_workspace_paths("acme-web", data_dir=self.data_dir)
        before_files = list(paths.exports_dir.glob("*")) if paths.exports_dir.exists() else []
        self.assertEqual(before_files, [])

        status, headers, raw = self._req("GET", "/api/smb/reports/workpapers.xlsx?slug=acme-web&tax_year=2026")
        self.assertEqual(status, 200)
        self.assertTrue(raw.startswith(b"PK\x03\x04"), "Expected valid .xlsx ZIP payload")
        self.assertIn("spreadsheetml.sheet", headers.get("Content-Type", ""))

        after_files = list(paths.exports_dir.glob("*")) if paths.exports_dir.exists() else []
        self.assertEqual(after_files, [], "GET /api/smb/reports/workpapers.xlsx must not write files to exports/")


class TestCorpusAndRagHardening(unittest.TestCase):
    def test_corpus_url_allowlist_and_opener_handlers_and_redirects(self) -> None:
        # Allowed .gov HTTPS URLs
        self.assertEqual(
            corpus._validate_gov_https_url("https://www.irs.gov/pub/irs-pdf/p17.pdf"),
            "https://www.irs.gov/pub/irs-pdf/p17.pdf",
        )
        self.assertEqual(
            corpus._validate_gov_https_url("https://www.ecfr.gov/api/versioner/v1/titles.json"),
            "https://www.ecfr.gov/api/versioner/v1/titles.json",
        )

        # Disallowed schemes, hosts, and embedded creds
        for bad in (
            "http://www.irs.gov/pub/irs-pdf/p17.pdf",
            "file:///etc/passwd",
            "ftp://www.irs.gov/p17.pdf",
            "data:text/plain,hello",
            "https://example.com/p17.pdf",
            "https://irs.gov.evil.com/p17.pdf",
            "https://evilgov/p17.pdf",
            "https://user:pass@www.irs.gov/p17.pdf",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                corpus._validate_gov_https_url(bad)

        # Opener has NO FileHandler, FTPHandler, DataHandler, or plain HTTPHandler
        opener = corpus._build_gov_https_opener()
        handler_types = {type(h) for h in opener.handlers}
        self.assertNotIn(urllib.request.FileHandler, handler_types)
        self.assertNotIn(urllib.request.FTPHandler, handler_types)
        self.assertNotIn(urllib.request.DataHandler, handler_types)
        self.assertNotIn(urllib.request.HTTPHandler, handler_types)
        self.assertIn(urllib.request.HTTPSHandler, handler_types)
        self.assertIn(corpus._GovOnlyRedirectHandler, handler_types)

        # Redirect handler blocks redirects to non-.gov or http://
        rh = corpus._GovOnlyRedirectHandler()
        orig_req = urllib.request.Request("https://www.irs.gov/start")
        with self.assertRaises(ValueError):
            rh.redirect_request(orig_req, None, 302, "Found", {}, "https://evil.example.com/steal")
        with self.assertRaises(ValueError):
            rh.redirect_request(orig_req, None, 302, "Found", {}, "http://www.irs.gov/downgrade")
        with self.assertRaises(ValueError):
            rh.redirect_request(orig_req, None, 302, "Found", {}, "file:///etc/passwd")
        # Redirect to another https://*.gov URL succeeds
        redir_req = rh.redirect_request(orig_req, None, 302, "Found", {}, "https://www.sec.gov/target")
        self.assertEqual(redir_req.full_url, "https://www.sec.gov/target")

        # fetch_url rejects file:// without creating dest
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.txt"
            self.assertFalse(corpus.fetch_url("file:///etc/passwd", dest))
            self.assertFalse(dest.exists())

    def test_rag_0600_permissions_and_readonly_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "rag.sqlite"
            # Nonexistent path handled cleanly without creating file
            self.assertEqual(rag.search_index("ASC 842", db_path=db), [])
            stats_missing = rag.rag_stats(db_path=db)
            self.assertFalse(stats_missing["exists"])
            self.assertFalse(db.exists())

            # init_rag_db enforces 0600 on POSIX
            con = rag.init_rag_db(db)
            con.close()
            if os.name == "posix":
                mode = stat.S_IMODE(db.stat().st_mode)
                self.assertEqual(mode, 0o600, f"Expected 0600 on RAG DB, got {oct(mode)}")

            # Verify _open_rag_ro opens read-only (writes fail with OperationalError)
            ro_con = rag._open_rag_ro(db)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    ro_con.execute(
                        "INSERT INTO documents(path, title, domain, source_type, sha256, pages) "
                        "VALUES ('/x', 'x', 'tax', 'public', '00', 1)"
                    )
            finally:
                ro_con.close()

            # search_index and rag_stats work cleanly on read-only DB
            stats = rag.rag_stats(db_path=db)
            self.assertTrue(stats["exists"])
            self.assertEqual(stats["documents"], 0)
            self.assertEqual(rag.search_index("ASC 842", db_path=db), [])


if __name__ == "__main__":
    unittest.main()
