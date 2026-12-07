"""Security, privacy (IRC § 7216), and MCP hardening regression tests (Fix Wave B)."""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from local_cpa import corpus
from local_cpa.agent_mcp import (
    MAX_JSONRPC_BATCH_SIZE,
    create_mcp_http_server,
    handle_smb_agent_tool_call,
)
from local_cpa.ledger import init_ledger, open_ledger, post_entry, verify_chain
from local_cpa.mcp_server import (
    handle_tool_call,
    resolve_confined_db_path,
    resolve_confined_workbook_path,
)
from local_cpa.setup_wizard import CLOUD_MCP_CLIENTS
from local_cpa.web import LocalCPAServer
from local_cpa.workspaces import create_workspace, open_firm_db, resolve_workspace_paths


class TestVerifyChainDowngradeAndPermissions(unittest.TestCase):
    def test_verify_chain_fails_closed_when_hmac_key_set_against_sha256_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite"
            init_ledger(db, template="commercial")
            post_entry(
                db,
                "2026-01-15",
                "MAIN",
                "Owner cash contribution",
                [
                    {"account_code": "1000", "side": "DR", "amount": 500},
                    {"account_code": "3000", "side": "CR", "amount": 500},
                ],
            )
            # Without HMAC key, unkeyed sha256 chain verifies cleanly
            ok = verify_chain(db, hmac_key="")
            self.assertTrue(ok["valid"])
            self.assertEqual(ok["mode"], "sha256")

            # With an HMAC key configured, verifying an unkeyed sha256 DB MUST fail closed
            res = verify_chain(db, hmac_key="super-secret-cpa-key")
            self.assertFalse(res["valid"])
            self.assertIn("downgrade", res["error"].lower())

            # Even if an attacker downgrades schema_version to "1" in ledger_meta
            con = sqlite3.connect(db)
            try:
                con.execute("DROP TRIGGER IF EXISTS prevent_meta_update_nonempty")
                con.execute("UPDATE ledger_meta SET value = '1' WHERE key = 'schema_version'")
                con.commit()
            finally:
                con.close()

            res_v1 = verify_chain(db, hmac_key="super-secret-cpa-key")
            self.assertFalse(res_v1["valid"])
            self.assertIn("downgrade", res_v1["error"].lower())

    @unittest.skipIf(os.name != "posix", "POSIX file permissions test")
    def test_workspace_dirs_0700_and_sqlite_sidecars_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "home"
            create_workspace("acme-sec", "Acme Security LLC", data_dir=data_dir)
            paths = resolve_workspace_paths("acme-sec", data_dir=data_dir)

            for d in (paths.root_dir, paths.documents_dir, paths.exports_dir):
                mode = stat.S_IMODE(d.stat().st_mode)
                self.assertEqual(mode, 0o700, f"Expected 0700 on {d}, got {oct(mode)}")

            # Simulate WAL/SHM sidecars and re-open to verify 0600 hardening while open
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{paths.books_db}{suffix}")
                sidecar.write_bytes(b"")
                os.chmod(sidecar, 0o644)

            con = open_ledger(paths.books_db)
            try:
                for suffix in ("", "-wal", "-shm"):
                    p = Path(f"{paths.books_db}{suffix}")
                    if p.exists():
                        mode = stat.S_IMODE(p.stat().st_mode)
                        self.assertEqual(mode, 0o600, f"Expected 0600 on {p}, got {oct(mode)}")
            finally:
                con.close()

            firm_db = data_dir / "firm" / "firm.sqlite"
            fcon = open_firm_db(firm_db)
            try:
                for suffix in ("", "-wal", "-shm"):
                    p = Path(f"{firm_db}{suffix}")
                    if p.exists():
                        mode = stat.S_IMODE(p.stat().st_mode)
                        self.assertEqual(mode, 0o600, f"Expected 0600 on {p}, got {oct(mode)}")
            finally:
                fcon.close()


class TestMcpTierBDraftGuardrails(unittest.TestCase):
    def test_smb_add_bank_account_opening_balance_blocked_in_draft_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ddir = Path(tmp)
            handle_smb_agent_tool_call(
                "smb_create_workspace",
                {"slug": "draft-co", "display_name": "Draft Co LLC"},
                allow_ledger_writes=False,
                data_dir=ddir,
            )

            # Non-zero opening_balance_cents must raise PermissionError when allow_ledger_writes=False
            with self.assertRaises(PermissionError):
                handle_smb_agent_tool_call(
                    "smb_add_bank_account",
                    {
                        "slug": "draft-co",
                        "account_code": "1010",
                        "institution": "Chase",
                        "opening_balance_cents": 250000,
                    },
                    allow_ledger_writes=False,
                    data_dir=ddir,
                )

            # Zero opening_balance_cents succeeds in draft mode
            res_zero = handle_smb_agent_tool_call(
                "smb_add_bank_account",
                {
                    "slug": "draft-co",
                    "account_code": "1010",
                    "institution": "Chase",
                    "opening_balance_cents": 0,
                },
                allow_ledger_writes=False,
                data_dir=ddir,
            )
            self.assertEqual(res_zero["account_code"], "1010")

            # Non-zero opening_balance_cents succeeds when allow_ledger_writes=True
            res_nonzero = handle_smb_agent_tool_call(
                "smb_add_bank_account",
                {
                    "slug": "draft-co",
                    "account_code": "1020",
                    "institution": "Chase Savings",
                    "kind": "savings",
                    "opening_balance_cents": 150000,
                    "opening_date": "2026-01-01",
                },
                allow_ledger_writes=True,
                data_dir=ddir,
            )
            self.assertEqual(res_nonzero["account_code"], "1020")

    def test_smb_create_workspace_seed_demo_blocked_in_draft_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ddir = Path(tmp)

            # Both explicit auto_post_core=True and default seed_demo=True must raise PermissionError
            # when allow_ledger_writes=False so draft-only mode writes 0 rows to journal_entries.
            for extra in ({"auto_post_core": True}, {"auto_post_core": False}, {}):
                with self.assertRaises(PermissionError):
                    handle_smb_agent_tool_call(
                        "smb_create_workspace",
                        {"slug": "demo-blocked", "seed_demo": True, **extra},
                        allow_ledger_writes=False,
                        data_dir=ddir,
                    )
            self.assertFalse((ddir / "books" / "demo-blocked").exists())

            # With allow_ledger_writes=True, seed_demo succeeds cleanly
            res = handle_smb_agent_tool_call(
                "smb_create_workspace",
                {"slug": "demo-allowed", "seed_demo": True, "auto_post_core": False},
                allow_ledger_writes=True,
                data_dir=ddir,
            )
            self.assertEqual(res["slug"], "demo-allowed")
            self.assertEqual(res["posted_entries"], 0)
            self.assertEqual(res["posted_txns"], 0)
            self.assertFalse(res["q1_reconciled"])


class TestStreamableHttpMcpHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.token = "secret-ascii-token-123"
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

    def test_non_ascii_bearer_token_returns_401_not_500(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        # Latin-1 non-ASCII token value (would raise TypeError in hmac.compare_digest(str, str))
        status, _, raw = self._post_raw(
            body,
            {
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "Authorization": "Bearer caf\xe9-token",
            },
        )
        self.assertEqual(status, 401)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["error"]["code"], -32001)

    def test_unknown_session_id_rejected_with_404(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        status, _, raw = self._post_raw(
            body,
            {
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Mcp-Session-Id": "deadbeef000011112222333344445555",
            },
        )
        self.assertEqual(status, 404)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["error"]["code"], -32004)

    def test_jsonrpc_batch_over_limit_rejected_with_400(self) -> None:
        batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(MAX_JSONRPC_BATCH_SIZE + 1)]
        body = json.dumps(batch).encode("utf-8")
        status, _, raw = self._post_raw(
            body,
            {
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        self.assertEqual(status, 400)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["error"]["code"], -32600)


class TestCoreMcpDataDirAndSetupAndCorpusAndWeb(unittest.TestCase):
    def test_mcp_core_data_dir_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            d1 = Path(tmp1).resolve()
            d2 = Path(tmp2).resolve()
            outside = d2 / "escape.sqlite"

            # resolve_confined_db_path respects explicit data_dir
            confined = resolve_confined_db_path("sub/test.sqlite", d1 / "ledger.sqlite", data_dir=d1)
            self.assertEqual(confined, (d1 / "sub" / "test.sqlite").resolve())
            with self.assertRaises(ValueError):
                resolve_confined_db_path(str(outside), d1 / "ledger.sqlite", data_dir=d1)

            # resolve_confined_workbook_path respects explicit data_dir
            wb_ok = resolve_confined_workbook_path("sheet.csv", data_dir=d1)
            self.assertEqual(wb_ok, (d1 / "sheet.csv").resolve())
            with self.assertRaises(ValueError):
                resolve_confined_workbook_path(str(d2 / "sheet.csv"), data_dir=d1)

            # handle_tool_call scopes default ledger to data_dir
            res = handle_tool_call(
                "ledger_init",
                {"template": "commercial"},
                allow_ledger_writes=True,
                data_dir=d1,
            )
            self.assertEqual(Path(res["db"]).resolve(), (d1 / "ledger.sqlite").resolve())

    def test_cloud_mcp_clients_includes_grok_and_codex(self) -> None:
        self.assertIn("grok", CLOUD_MCP_CLIENTS)
        self.assertIn("codex", CLOUD_MCP_CLIENTS)
        self.assertIn("claude", CLOUD_MCP_CLIENTS)
        self.assertIn("cursor", CLOUD_MCP_CLIENTS)

    def test_corpus_rejects_malicious_t2_date_traversal(self) -> None:
        self.assertEqual(corpus._sanitize_ecfr_date("../../evil"), "unknown")
        self.assertEqual(corpus._sanitize_ecfr_date("2026-04-01"), "2026-04-01")
        self.assertEqual(corpus._sanitize_ecfr_date("2026-04-01/../x"), "unknown")

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "corpus"
            rag_db = Path(tmp) / "rag.sqlite"
            called_dests: list[Path] = []

            def fake_fetch_url(url: str, dest: Path, *, root_dir: Path | None = None) -> bool:
                called_dests.append(dest)
                return False

            with mock.patch.object(corpus, "resolve_ecfr_title2_date", return_value="../../evil"), \
                 mock.patch.object(corpus, "fetch_url", side_effect=fake_fetch_url):
                res = corpus.fetch_public_corpus(db_path=rag_db, corpus_dir=cdir, html_only=True)

            self.assertEqual(res["ecfr_title2_date"], "unknown")
            for dest in called_dests:
                # None of the attempted downloads may escape cdir or contain 'evil'
                dest.resolve().relative_to(cdir.resolve())
                self.assertNotIn("evil", str(dest))

            # Direct fetch_url confinement check rejects traversal outside root_dir
            root_dir = cdir / "gasb"
            evil_dest = root_dir / ".." / ".." / "evil.html"
            self.assertFalse(corpus.fetch_url("https://example.invalid/x", evil_dest, root_dir=root_dir))

    def test_web_server_daemon_threads_enabled(self) -> None:
        self.assertTrue(LocalCPAServer.daemon_threads)


if __name__ == "__main__":
    unittest.main()
