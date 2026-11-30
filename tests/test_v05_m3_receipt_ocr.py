"""Tests for LocalCPA v0.5.0 M3: Loopback-Only Local Vision OCR for Scanned Receipts."""
from __future__ import annotations

import base64
import http.server
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from local_cpa.ledger import open_ledger_ro
from local_cpa.receipt_ocr import discover_local_vision_model, ocr_receipt
from local_cpa.receipts import attach_receipt
from local_cpa.smb_intake import import_bank_csv
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths

# Minimal valid 1x1 PNG bytes
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01"
    b"\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)

SAMPLE_CSV = (
    "Date,Description,Amount\n"
    "2026-04-12,HOME DEPOT #1042,-84.29\n"
    "2026-04-15,CLIENT DEPOSIT,2500.00\n"
)


def _start_fake_ollama(models_list, ocr_response_obj):
    captured = {"requests": []}

    class FakeOllamaHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_GET(self):
            if self.path == "/api/tags":
                body = json.dumps({"models": [{"name": m} for m in models_list]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == "/api/chat":
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                req_json = json.loads(raw.decode("utf-8"))
                captured["requests"].append(req_json)
                resp_payload = {
                    "model": req_json.get("model"),
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(ocr_response_obj),
                    },
                    "done": True,
                }
                body = json.dumps(resp_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOllamaHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", captured


class TestLocalVisionReceiptOCR(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        create_workspace(
            "ocr-client-2026",
            "OCR Plumbing LLC",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.acct = add_bank_account(
            "ocr-client-2026",
            account_code="1010",
            account_name="Checking",
            kind="checking",
            sign_convention="positive_inflow",
            opening_balance_cents=1000_00,
            opening_date="2026-04-01",
            data_dir=self.data_dir,
        )
        import_bank_csv(
            "ocr-client-2026",
            self.acct["id"],
            SAMPLE_CSV.encode("utf-8"),
            "apr.csv",
            opening_balance_cents=1000_00,
            closing_balance_cents=3415_71,
            data_dir=self.data_dir,
        )
        self.db_path = resolve_workspace_paths("ocr-client-2026", data_dir=self.data_dir).books_db
        self.receipt = attach_receipt(
            "ocr-client-2026",
            file_bytes=PNG_1X1,
            filename="homedepot_scan.png",
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loopback_guard_blocks_cloud_url(self) -> None:
        with self.assertRaisesRegex(ValueError, "Privacy guard"):
            ocr_receipt(
                "ocr-client-2026",
                self.receipt["receipt_id"],
                model="qwen2.5vl:7b",
                base_url="https://api.openai.com",
                data_dir=self.data_dir,
            )

    def test_graceful_error_when_no_vision_model_installed(self) -> None:
        srv, base_url, _ = _start_fake_ollama(["qwen3:8b", "llama3.1:8b"], {})
        try:
            self.assertIsNone(discover_local_vision_model(base_url))
            with self.assertRaisesRegex(RuntimeError, "No local vision model found"):
                ocr_receipt(
                    "ocr-client-2026",
                    self.receipt["receipt_id"],
                    base_url=base_url,
                    data_dir=self.data_dir,
                )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ocr_extracts_populates_metadata_and_surfaces_exact_cent_match(self) -> None:
        ocr_obj = {
            "receipt_date": "04/11/2026",
            "total_amount": "$84.29",
            "vendor_name": "The Home Depot",
            "line_items": [
                {"description": "Copper pipe fittings", "amount": "52.10"},
                {"description": "PVC cement & primer", "amount": "32.19"},
            ],
        }
        srv, base_url, captured = _start_fake_ollama(["qwen3:8b", "qwen2.5vl:7b"], ocr_obj)
        try:
            res = ocr_receipt(
                "ocr-client-2026",
                self.receipt["receipt_id"],
                base_url=base_url,
                data_dir=self.data_dir,
            )
            self.assertEqual(res["model"], "qwen2.5vl:7b")
            self.assertEqual(res["extracted"]["receipt_date"], "2026-04-11")
            self.assertEqual(res["extracted"]["amount_cents"], 8429)
            self.assertEqual(res["extracted"]["vendor_name"], "The Home Depot")
            self.assertEqual(len(res["extracted"]["line_items"]), 2)

            # Verify base64 image was sent to Ollama /api/chat with think=false & temp=0
            self.assertEqual(len(captured["requests"]), 1)
            sent = captured["requests"][0]
            self.assertFalse(sent["think"])
            self.assertEqual(sent["options"]["temperature"], 0)
            self.assertEqual(sent["messages"][1]["images"][0], base64.b64encode(PNG_1X1).decode("ascii"))

            # Verify match_receipts immediately surfaced exact-cent ±7d candidate for HOME DEPOT ($84.29)
            self.assertEqual(len(res["matches"]), 1)
            cands = res["matches"][0]["candidates"]
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["signed_cents"], -8429)
            self.assertEqual(cands[0]["days_apart"], 1)

            # Verify never auto-posted (only opening balance entry exists) and llm_runs logged
            con = open_ledger_ro(self.db_path)
            try:
                je_cnt = con.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0]
                llm_cnt = con.execute(
                    "SELECT COUNT(*) FROM llm_runs WHERE task_type = 'receipt_ocr' AND model_id = 'qwen2.5vl:7b'"
                ).fetchone()[0]
            finally:
                con.close()
            self.assertEqual(je_cnt, 1)  # opening balance only
            self.assertEqual(llm_cnt, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cli_and_http_ocr_receipt_endpoints(self) -> None:
        ocr_obj = {
            "receipt_date": "2026-04-12",
            "total_amount": "84.29",
            "vendor_name": "Home Depot",
            "line_items": [],
        }
        srv, base_url, _ = _start_fake_ollama(["llama3.2-vision:11b"], ocr_obj)
        try:
            env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
            p = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "local_cpa",
                    "smb",
                    "--data-dir",
                    str(self.data_dir),
                    "ocr-receipt",
                    "--slug",
                    "ocr-client-2026",
                    "--receipt-id",
                    str(self.receipt["receipt_id"]),
                    "--url",
                    base_url,
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            cli_out = json.loads(p.stdout)
            self.assertEqual(cli_out["model"], "llama3.2-vision:11b")
            self.assertEqual(cli_out["extracted"]["amount_cents"], 8429)

            # HTTP POST /api/smb/receipts/ocr
            web_srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
            wt = threading.Thread(target=web_srv.serve_forever, daemon=True)
            wt.start()
            try:
                port = web_srv.server_address[1]
                token = web_srv.session_token
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/smb/receipts/ocr",
                    data=json.dumps(
                        {
                            "slug": "ocr-client-2026",
                            "receipt_id": self.receipt["receipt_id"],
                            "base_url": base_url,
                        }
                    ).encode("utf-8"),
                    method="POST",
                    headers={
                        "X-LocalCPA-Token": token,
                        "Content-Type": "application/json",
                    },
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    http_out = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(http_out["extracted"]["amount_cents"], 8429)
            finally:
                web_srv.shutdown()
                web_srv.server_close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
