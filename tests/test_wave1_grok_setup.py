"""Tests for Wave 1B: `local-cpa setup --client grok` (Item #11)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

from local_cpa.setup_wizard import _cloud_egress_warning, configure_mcp_client

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWave1GrokSetup(unittest.TestCase):
    def test_grok_setup_generates_256bit_token_and_loopback_commands(self) -> None:
        cfg1 = configure_mcp_client("grok", acknowledge_cloud_egress=True)
        cfg2 = configure_mcp_client("grok", acknowledge_cloud_egress=True)

        self.assertEqual(cfg1["client"], "grok")
        self.assertEqual(cfg1["mode"], "cli_instructions")
        self.assertIs(cfg1["written"], False)
        self.assertIs(cfg1["dry_run"], False)
        self.assertEqual(cfg1["transport"], "http")
        self.assertEqual(cfg1["port"], 8743)
        self.assertEqual(cfg1["url"], "http://127.0.0.1:8743/mcp")
        self.assertEqual(cfg1["token_env_var"], "LOCAL_CPA_MCP_TOKEN")

        token1 = cfg1["bearer_token"]
        token2 = cfg2["bearer_token"]
        self.assertRegex(token1, r"^[0-9a-f]{64}$")
        self.assertRegex(token2, r"^[0-9a-f]{64}$")
        self.assertNotEqual(token1, token2)

        self.assertEqual(
            cfg1["server_command"],
            f"LOCAL_CPA_MCP_TOKEN={token1} local-cpa mcp --transport http --port 8743 --profile smb-agent",
        )
        self.assertEqual(
            cfg1["register_command"],
            f'grok mcp add --transport http --header "Authorization: Bearer {token1}" local-cpa http://127.0.0.1:8743/mcp',
        )

    def test_grok_setup_explicit_token_and_port(self) -> None:
        custom_token = "a" * 64
        cfg = configure_mcp_client("grok", dry_run=True, bearer_token=custom_token, port=9123)
        self.assertIs(cfg["dry_run"], True)
        self.assertIs(cfg["written"], False)
        self.assertEqual(cfg["port"], 9123)
        self.assertEqual(cfg["url"], "http://127.0.0.1:9123/mcp")
        self.assertEqual(cfg["bearer_token"], custom_token)
        self.assertEqual(
            cfg["server_command"],
            f"LOCAL_CPA_MCP_TOKEN={custom_token} local-cpa mcp --transport http --port 9123 --profile smb-agent",
        )
        self.assertEqual(
            cfg["register_command"],
            f'grok mcp add --transport http --header "Authorization: Bearer {custom_token}" local-cpa http://127.0.0.1:9123/mcp',
        )

    def test_grok_setup_rejects_invalid_port(self) -> None:
        for bad_port in (0, -1, 65536, True):
            with self.assertRaises(ValueError):
                configure_mcp_client("grok", acknowledge_cloud_egress=True, port=bad_port)

    def test_grok_and_codex_require_cloud_egress_acknowledgement(self) -> None:
        for client in ("grok", "codex"):
            with self.assertRaises(PermissionError) as ctx:
                configure_mcp_client(client)
            self.assertIn("IRC § 7216", str(ctx.exception))

        codex_cfg = configure_mcp_client("codex", acknowledge_cloud_egress=True)
        self.assertEqual(codex_cfg["client"], "codex")
        self.assertIn("irc_7216_warning", codex_cfg)
        self.assertIn("IRC § 7216", codex_cfg["irc_7216_warning"])
        self.assertTrue(codex_cfg["cloud_egress_acknowledged"])

    def test_grok_cloud_egress_warning(self) -> None:
        warning = _cloud_egress_warning("grok")
        self.assertIn("IRC § 7216", warning)
        self.assertIn("301.7216-1(b)(5)", warning)
        self.assertIn("Rev. Proc. 2013-14", warning)
        self.assertIn("Grok Bot / Grok CLI", warning)

        cfg = configure_mcp_client("grok", acknowledge_cloud_egress=True)
        self.assertEqual(cfg["irc_7216_warning"], warning)
        self.assertIn("7216", cfg["privacy_notice"])
        self.assertIn("Business owners closing their own books", cfg["privacy_notice"])

    def test_grok_setup_cli_command(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        proc = subprocess.run(
            [sys.executable, "-m", "local_cpa", "setup", "--client", "grok", "--acknowledge-cloud-egress"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["client"], "grok")
        self.assertEqual(payload["mode"], "cli_instructions")
        self.assertIs(payload["written"], False)
        self.assertEqual(payload["url"], "http://127.0.0.1:8743/mcp")
        self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", payload["bearer_token"]))
        self.assertIn("LOCAL_CPA_MCP_TOKEN=", payload["server_command"])
        self.assertIn("grok mcp add --transport http", payload["register_command"])
        self.assertIn("IRC § 7216", payload["irc_7216_warning"])


if __name__ == "__main__":
    unittest.main()
