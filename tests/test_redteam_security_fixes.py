"""Regression tests for Red-Team Review A security & privacy fixes (A1, A3, A4, A5, A6)."""
from __future__ import annotations

import io
import os
import stat
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from local_cpa import cli
from local_cpa.agent_mcp import (
    MAX_FEED_FILE_BYTES,
    SMB_AGENT_DRAFT_TOOLS,
    SMB_AGENT_FINALIZE_TOOLS,
    SMB_AGENT_MCP_TOOLS,
    handle_smb_agent_tool_call,
)
from local_cpa.ledger import _csv_safe_cell, init_ledger, post_entry
from local_cpa.receipts import attach_receipt
from local_cpa.web import create_server
from local_cpa.workspaces import create_workspace, resolve_workspace_paths

# Minimal valid 1x1 PNG bytes
_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

# Minimal valid PDF header/body bytes
_MIN_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


class TestRedTeamSecurityFixes(unittest.TestCase):
    # ------------------------------------------------------------------
    # A1: MCP Tier C Write-Gate on smb_roll_forward
    # ------------------------------------------------------------------
    def test_a1_smb_roll_forward_is_tier_c_and_gated(self) -> None:
        self.assertNotIn("smb_roll_forward", SMB_AGENT_DRAFT_TOOLS)
        self.assertIn("smb_roll_forward", SMB_AGENT_FINALIZE_TOOLS)

        tool_defs = {t["name"]: t for t in SMB_AGENT_MCP_TOOLS}
        self.assertIn("smb_roll_forward", tool_defs)
        self.assertTrue(
            tool_defs["smb_roll_forward"]["description"].startswith(
                "[Tier C · Requires allow_ledger_writes]"
            )
        )

        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            create_workspace("rf-sec", "Roll Forward Sec LLC", tax_year=2026, data_dir=ddir)
            paths = resolve_workspace_paths("rf-sec", data_dir=ddir)
            post_entry(
                paths.books_db,
                entry_date="2026-06-15",
                fund_code="MAIN",
                description="Consulting Fee",
                lines=[
                    {"account_code": "1010", "debit": "1000.00"},
                    {"account_code": "4010", "credit": "1000.00"},
                ],
            )

            # Default allow_ledger_writes=False must refuse with PermissionError
            with self.assertRaises(PermissionError):
                handle_smb_agent_tool_call(
                    "smb_roll_forward",
                    {"source_slug": "rf-sec"},
                    data_dir=ddir,
                )

            with self.assertRaises(PermissionError):
                handle_smb_agent_tool_call(
                    "smb_roll_forward",
                    {"source_slug": "rf-sec"},
                    data_dir=ddir,
                    allow_ledger_writes=False,
                )

            # Authorized allow_ledger_writes=True must succeed
            res = handle_smb_agent_tool_call(
                "smb_roll_forward",
                {"source_slug": "rf-sec"},
                data_dir=ddir,
                allow_ledger_writes=True,
            )
            self.assertEqual(res["target_slug"], "rf-sec-ty2027")
            self.assertTrue(res["chain_valid"])

    # ------------------------------------------------------------------
    # A3: Atomic 0600 file write on `smb export-qb --out`
    # ------------------------------------------------------------------
    def test_a3_export_qb_out_atomic_0600_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ddir = root / "data"
            create_workspace("qb-sec", "QB Sec LLC", tax_year=2026, data_dir=ddir)
            paths = resolve_workspace_paths("qb-sec", data_dir=ddir)
            post_entry(
                paths.books_db,
                entry_date="2026-03-10",
                fund_code="MAIN",
                description="Consulting Revenue",
                lines=[
                    {"account_code": "1010", "debit": "49.00"},
                    {"account_code": "4010", "credit": "49.00"},
                ],
            )

            out_dir = root / "exports"
            out_file = out_dir / "qb_export.iif"
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.main(
                    [
                        "smb",
                        "--data-dir",
                        str(ddir),
                        "export-qb",
                        "--slug",
                        "qb-sec",
                        "--format",
                        "iif",
                        "--out",
                        str(out_file),
                    ]
                )
            self.assertTrue(out_file.is_file())
            if os.name == "posix":
                mode = stat.S_IMODE(out_file.stat().st_mode)
                self.assertEqual(mode, 0o600)
            # No leftover temp files in destination directory
            self.assertEqual([p.name for p in out_dir.iterdir()], ["qb_export.iif"])

            # Verify temp file is cleaned up if os.replace fails
            fail_file = out_dir / "qb_fail.csv"
            with mock.patch("local_cpa.cli.os.replace", side_effect=OSError("simulated replace error")):
                with self.assertRaises(OSError):
                    cli.main(
                        [
                            "smb",
                            "--data-dir",
                            str(ddir),
                            "export-qb",
                            "--slug",
                            "qb-sec",
                            "--format",
                            "qbo",
                            "--out",
                            str(fail_file),
                        ]
                    )
            self.assertFalse(fail_file.exists())
            self.assertEqual([p.name for p in out_dir.iterdir()], ["qb_export.iif"])

    # ------------------------------------------------------------------
    # A4: Hardened _csv_safe_cell
    # ------------------------------------------------------------------
    def test_a4_csv_safe_cell_hardening(self) -> None:
        self.assertEqual(_csv_safe_cell(None), "")
        self.assertEqual(_csv_safe_cell(""), "")
        self.assertEqual(_csv_safe_cell("Office Supplies"), "Office Supplies")
        self.assertEqual(_csv_safe_cell("  Normal text"), "  Normal text")
        self.assertEqual(_csv_safe_cell(12345), "12345")

        # Direct formula / control prefixes
        for payload in (
            "=SUM(A1:A2)",
            "+1+1",
            "-2+3",
            "@SUM(1,2)",
            "\t=cmd|' /C calc'!A0",
            "\r=1+1",
            "\n=1+1",
            "\nhello",
        ):
            self.assertEqual(_csv_safe_cell(payload), "'" + payload, f"Failed on {payload!r}")

        # Leading whitespace followed by formula character
        for payload in (
            "  =1+1",
            " \t +1+1",
            " \r\n -1+1",
            "   @SUM(A1)",
        ):
            self.assertEqual(_csv_safe_cell(payload), "'" + payload, f"Failed on {payload!r}")

    # ------------------------------------------------------------------
    # A5: Sandbox CSP, X-Frame-Options, and PDF attachment disposition
    # ------------------------------------------------------------------
    def test_a5_receipt_file_security_headers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ddir = root / "data"
            slug = "rcpt-sec"
            create_workspace(slug, "Receipt Sec LLC", tax_year=2026, data_dir=ddir)

            pdf_rc = attach_receipt(
                slug,
                file_bytes=_MIN_PDF,
                filename="invoice.pdf",
                amount_cents=5000,
                receipt_date="2026-04-01",
                vendor_hint="Acme",
                data_dir=ddir,
            )
            png_rc = attach_receipt(
                slug,
                file_bytes=_PNG_1X1,
                filename="photo.png",
                amount_cents=2500,
                receipt_date="2026-04-02",
                vendor_hint="Corner Cafe",
                data_dir=ddir,
            )

            ledger_db = root / "core.sqlite"
            init_ledger(ledger_db)
            rag_db = root / "rag.sqlite"

            server = create_server(
                host="127.0.0.1",
                port=0,
                ledger_path=ledger_db,
                rag_path=rag_db,
                data_dir=ddir,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            token = server.session_token
            try:
                def _fetch(rid: int):
                    req = urllib.request.Request(
                        f"{base}/api/smb/receipts/file?slug={slug}&receipt_id={rid}",
                        headers={"X-LocalCPA-Token": token},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, dict(resp.headers.items()), resp.read()

                st_pdf, hdr_pdf, body_pdf = _fetch(int(pdf_rc["receipt_id"]))
                self.assertEqual(st_pdf, 200)
                self.assertEqual(body_pdf, _MIN_PDF)
                self.assertEqual(hdr_pdf.get("Content-Security-Policy"), "default-src 'none'; sandbox")
                self.assertEqual(hdr_pdf.get("X-Frame-Options"), "DENY")
                self.assertEqual(hdr_pdf.get("X-Content-Type-Options"), "nosniff")
                self.assertTrue(
                    (hdr_pdf.get("Content-Disposition") or "").startswith("attachment;"),
                    f"Expected attachment disposition for PDF, got {hdr_pdf.get('Content-Disposition')!r}",
                )

                st_png, hdr_png, body_png = _fetch(int(png_rc["receipt_id"]))
                self.assertEqual(st_png, 200)
                self.assertEqual(body_png, _PNG_1X1)
                self.assertEqual(hdr_png.get("Content-Security-Policy"), "default-src 'none'; sandbox")
                self.assertEqual(hdr_png.get("X-Frame-Options"), "DENY")
                self.assertEqual(hdr_png.get("X-Content-Type-Options"), "nosniff")
                self.assertTrue(
                    (hdr_png.get("Content-Disposition") or "").startswith("inline;"),
                    f"Expected inline disposition for PNG, got {hdr_png.get('Content-Disposition')!r}",
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    # ------------------------------------------------------------------
    # A6: Bounded file read on smb_import_client_answers & triage action
    # ------------------------------------------------------------------
    def test_a6_client_answers_file_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ddir = root / "data"
            inbox = root / "inbox"
            inbox.mkdir(parents=True, exist_ok=True)

            create_workspace("qa-size", "QA Size LLC", tax_year=2026, data_dir=ddir)

            # Create a sparse file exceeding MAX_FEED_FILE_BYTES (25 MiB)
            big_csv = inbox / "huge_answers.csv"
            with open(big_csv, "wb") as f:
                f.truncate(MAX_FEED_FILE_BYTES + 1)

            with self.assertRaises(ValueError) as ctx1:
                handle_smb_agent_tool_call(
                    "smb_import_client_answers",
                    {"slug": "qa-size", "file_path": str(big_csv)},
                    data_dir=ddir,
                    inbox_dir=inbox,
                )
            self.assertIn("25 MiB", str(ctx1.exception))

            with self.assertRaises(ValueError) as ctx2:
                handle_smb_agent_tool_call(
                    "smb_triage_transactions",
                    {
                        "slug": "qa-size",
                        "action": "import_client_answers",
                        "file_path": str(big_csv),
                    },
                    data_dir=ddir,
                    inbox_dir=inbox,
                )
            self.assertIn("25 MiB", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
