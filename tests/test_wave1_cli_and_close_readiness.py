"""Unit tests for Wave 1A: close_readiness tax_year defaulting, --data-dir CLI placement,
CLI flag ergonomics (--display-name, positional slug, smb verify-chain), and setup --client grok.
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, List

from local_cpa.agent_mcp import handle_smb_agent_tool_call
from local_cpa.cli import main as cli_main
from local_cpa.packet import get_close_readiness
from local_cpa.workspaces import create_workspace


def _run_cli_json(argv: List[str]) -> Any:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli_main(argv)
    return json.loads(buf.getvalue())


class TestCloseReadinessTaxYear(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        create_workspace(
            "rental-2024",
            "John Doe Rental Properties",
            template="schedule-e-rental",
            tax_year=2024,
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_get_close_readiness_defaults_to_workspace_tax_year(self) -> None:
        res = get_close_readiness("rental-2024", data_dir=self.data_dir)
        self.assertEqual(res["tax_year"], 2024)
        self.assertEqual(res["slug"], "rental-2024")

    def test_get_close_readiness_allows_explicit_tax_year_override(self) -> None:
        res = get_close_readiness("rental-2024", tax_year=2025, data_dir=self.data_dir)
        self.assertEqual(res["tax_year"], 2025)

    def test_cli_smb_workspace_and_status_default_to_workspace_tax_year(self) -> None:
        for cmd in ("workspace", "status"):
            res = _run_cli_json(
                ["smb", "--data-dir", str(self.data_dir), cmd, "--slug", "rental-2024"]
            )
            self.assertEqual(res["workspace"]["tax_year"], 2024)
            self.assertEqual(res["close_readiness"]["tax_year"], 2024)

    def test_cli_smb_workspace_respects_explicit_tax_year_override(self) -> None:
        res = _run_cli_json(
            [
                "smb",
                "--data-dir",
                str(self.data_dir),
                "workspace",
                "--slug",
                "rental-2024",
                "--tax-year",
                "2025",
            ]
        )
        self.assertEqual(res["close_readiness"]["tax_year"], 2025)

    def test_mcp_smb_workspace_status_defaults_to_workspace_tax_year(self) -> None:
        res = handle_smb_agent_tool_call(
            "smb_workspace_status",
            {"slug": "rental-2024"},
            data_dir=self.data_dir,
        )
        self.assertEqual(res["tax_year"], 2024)
        self.assertEqual(res["close_readiness"]["tax_year"], 2024)


class TestDataDirPlacement(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_data_dir_on_smb_subcommand_seed_demo(self) -> None:
        res = _run_cli_json(["smb", "seed-demo", "--data-dir", str(self.data_dir)])
        self.assertEqual(res["slug"], "apex-plumbing-demo")
        self.assertTrue((self.data_dir / "books" / "apex-plumbing-demo" / "books.sqlite").is_file())

    def test_data_dir_top_level_before_smb(self) -> None:
        create_workspace("acme-top", "Acme Top LLC", tax_year=2025, data_dir=self.data_dir)
        res = _run_cli_json(
            ["--data-dir", str(self.data_dir), "smb", "workspace", "--slug", "acme-top"]
        )
        self.assertEqual(res["workspace"]["slug"], "acme-top")
        self.assertEqual(res["close_readiness"]["tax_year"], 2025)

    def test_data_dir_on_smb_group_level(self) -> None:
        create_workspace("acme-mid", "Acme Mid LLC", tax_year=2025, data_dir=self.data_dir)
        res = _run_cli_json(
            ["smb", "--data-dir", str(self.data_dir), "workspace", "--slug", "acme-mid"]
        )
        self.assertEqual(res["workspace"]["slug"], "acme-mid")

    def test_data_dir_on_smb_subcommand_after_slug(self) -> None:
        create_workspace("acme-sub", "Acme Sub LLC", tax_year=2025, data_dir=self.data_dir)
        res = _run_cli_json(
            ["smb", "workspace", "--slug", "acme-sub", "--data-dir", str(self.data_dir)]
        )
        self.assertEqual(res["workspace"]["slug"], "acme-sub")

    def test_data_dir_on_doctor_top_level_and_subcommand(self) -> None:
        res_top = _run_cli_json(["--data-dir", str(self.data_dir), "doctor", "--no-probe"])
        self.assertEqual(Path(res_top["data_dir"]).resolve(), self.data_dir.resolve())

        res_sub = _run_cli_json(["doctor", "--data-dir", str(self.data_dir), "--no-probe"])
        self.assertEqual(Path(res_sub["data_dir"]).resolve(), self.data_dir.resolve())


class TestCliFlagErgonomicsAndGrokSetup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_client_display_name_alias(self) -> None:
        res = _run_cli_json(
            [
                "smb",
                "init-client",
                "--data-dir",
                str(self.data_dir),
                "--slug",
                "bright-dental",
                "--display-name",
                "Bright Dental Studio LLC",
                "--tax-year",
                "2024",
            ]
        )
        self.assertEqual(res["slug"], "bright-dental")
        self.assertEqual(res["display_name"], "Bright Dental Studio LLC")
        self.assertEqual(res["tax_year"], 2024)

    def test_positional_slug_on_workspace_status_and_review_queue(self) -> None:
        create_workspace("pos-demo", "Positional Demo LLC", tax_year=2024, data_dir=self.data_dir)

        ws_res = _run_cli_json(["smb", "workspace", "pos-demo", "--data-dir", str(self.data_dir)])
        self.assertEqual(ws_res["workspace"]["slug"], "pos-demo")
        self.assertEqual(ws_res["close_readiness"]["tax_year"], 2024)

        st_res = _run_cli_json(["--data-dir", str(self.data_dir), "smb", "status", "pos-demo"])
        self.assertEqual(st_res["workspace"]["slug"], "pos-demo")
        self.assertEqual(st_res["close_readiness"]["tax_year"], 2024)

        rq_res = _run_cli_json(
            ["smb", "review-queue", "pos-demo", "--compact", "--data-dir", str(self.data_dir)]
        )
        self.assertIn("counts_by_status", rq_res)
        self.assertIn("groups", rq_res)

    def test_missing_slug_raises_system_exit_2(self) -> None:
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            with self.assertRaises(SystemExit) as ctx:
                cli_main(["smb", "workspace", "--data-dir", str(self.data_dir)])
        self.assertEqual(ctx.exception.code, 2)

    def test_smb_verify_chain_flag_and_positional(self) -> None:
        create_workspace("chain-demo", "Chain Demo LLC", tax_year=2025, data_dir=self.data_dir)

        res_flag = _run_cli_json(
            ["smb", "verify-chain", "--slug", "chain-demo", "--data-dir", str(self.data_dir)]
        )
        self.assertTrue(res_flag["valid"])
        self.assertIn("head_hash", res_flag)

        res_pos = _run_cli_json(
            ["--data-dir", str(self.data_dir), "smb", "verify-chain", "chain-demo"]
        )
        self.assertTrue(res_pos["valid"])
        self.assertEqual(res_pos["head_hash"], res_flag["head_hash"])

    def test_setup_client_grok(self) -> None:
        res = _run_cli_json(["setup", "--client", "grok", "--acknowledge-cloud-egress"])
        self.assertEqual(res["client"], "grok")
        self.assertIn("server_command", res)
        self.assertIn("register_command", res)


if __name__ == "__main__":
    unittest.main()
