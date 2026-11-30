"""
Tests for LocalCPA v0.4.0 Milestone 2: Receipt Drop, Exact-Cent Matching & Packet Inclusion.

Verifies:
  - Strict magic-byte validation for PDF, PNG, JPEG and `0600` content-addressed storage
  - Attaching receipts to unposted `bank_txns` -> automatic propagation into
    append-only `entry_links` (`link_type='receipt'`) when posted
  - Attaching receipts to already-posted `bank_txns` -> immediate `entry_links` creation
  - Deterministic exact-cent + `±7` day match suggestions (excluding ±8d and off-by-$0.01)
  - Year-End CPA Workpaper Packet (`.zip`) includes attached receipts + `receipts/INDEX.json`
    with exact SHA-256 verification in `MANIFEST.json`
  - CLI (`smb attach-receipt`, `smb match-receipts`) and Web HTTP endpoints
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from local_cpa.cli import main as cli_main
from local_cpa.ledger import verify_chain
from local_cpa.packet import build_year_end_packet
from local_cpa.receipts import (
    attach_receipt,
    detect_receipt_mime,
    list_receipts,
    match_receipts,
)
from local_cpa.review import approve_transactions, post_ready_transactions
from local_cpa.smb_intake import import_bank_csv
from local_cpa.web import create_server
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)

_FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32 + b"FAKE_PNG_RECEIPT"
_FAKE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 24 + b"FAKE_JPG_RECEIPT"
_FAKE_PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"


class TestV04M2Receipts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.slug = "rcpt-client"
        create_workspace(
            self.slug,
            display_name="Receipt Test LLC",
            tax_year=2026,
            filing_status="single",
            data_dir=self.data_dir,
        )
        self.chk = add_bank_account(
            self.slug,
            account_code="1010",
            institution="Chase",
            last4="4321",
            kind="checking",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )
        csv_text = (
            "Date,Description,Amount\n"
            "2026-02-01,CLIENT WIRE DEPOSIT,5000.00\n"
            "2026-02-10,HOME DEPOT #0421,-142.50\n"
            "2026-02-22,HOME DEPOT #0421,-142.50\n"
            "2026-02-11,OFFICE DEPOT,-142.51\n"
            "2026-02-14,VERIZON WIRELESS,-89.99\n"
        )
        import_bank_csv(
            self.slug,
            self.chk["id"],
            csv_text.encode("utf-8"),
            filename="feb_2026.csv",
            opening_balance_cents=10000_00,
            closing_balance_cents=14482_50,
            data_dir=self.data_dir,
        )
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            rows = con.execute(
                "SELECT id, txn_date, raw_description, signed_cents FROM bank_txns ORDER BY id ASC"
            ).fetchall()
            self.txns = [dict(r) for r in rows]
        finally:
            con.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_detect_receipt_mime_strict_magic_bytes(self) -> None:
        self.assertEqual(detect_receipt_mime(_FAKE_PDF), "application/pdf")
        self.assertEqual(detect_receipt_mime(_FAKE_PNG), "image/png")
        self.assertEqual(detect_receipt_mime(_FAKE_JPG), "image/jpeg")
        with self.assertRaises(ValueError):
            detect_receipt_mime(b"<html>not a receipt</html>")
        with self.assertRaises(ValueError):
            detect_receipt_mime(b"")

    def test_exact_cent_plus_minus_7_day_matching_and_attachment(self) -> None:
        # Upload unmatched PNG receipt for $142.50 on 2026-02-12
        # Txn #2 is 2026-02-10 (-142.50, 2 days apart -> MATCH)
        # Txn #3 is 2026-02-22 (-142.50, 10 days apart -> OUTSIDE ±7d)
        # Txn #4 is 2026-02-11 (-142.51, off by 1 cent -> NO MATCH)
        uploaded = attach_receipt(
            self.slug,
            file_bytes=_FAKE_PNG,
            filename="home_depot_feb.png",
            amount_cents=142_50,
            receipt_date="2026-02-12",
            vendor_hint="Home Depot",
            data_dir=self.data_dir,
        )
        self.assertIsNone(uploaded["bank_txn_id"])
        self.assertIsNone(uploaded["entry_id"])
        doc = uploaded["source_document"]
        self.assertEqual(doc["mime_type"], "image/png")

        # Verify 0600 permissions on stored receipt file
        paths = resolve_workspace_paths(self.slug, data_dir=self.data_dir)
        stored_path = paths.documents_dir / doc["rel_path"]
        self.assertTrue(stored_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(stored_path.stat().st_mode), 0o600)

        # Match suggestions for this receipt
        m = match_receipts(
            self.slug,
            receipt_id=uploaded["receipt_id"],
            window_days=7,
            data_dir=self.data_dir,
        )
        self.assertEqual(m["candidate_count"], 1)
        cand = m["candidates"][0]
        self.assertEqual(cand["bank_txn_id"], self.txns[1]["id"])
        self.assertEqual(cand["days_apart"], 2)
        self.assertTrue(cand["exact_cent_match"])
        self.assertGreaterEqual(cand["vendor_token_matches"], 2)

        # Attach pre-post receipt to bank_txn #2
        linked = attach_receipt(
            self.slug,
            receipt_id=uploaded["receipt_id"],
            bank_txn_id=self.txns[1]["id"],
            data_dir=self.data_dir,
        )
        self.assertEqual(linked["bank_txn_id"], self.txns[1]["id"])
        self.assertIsNone(linked["entry_id"])

        # Approve and post bank_txn #2 and #5 -> pre-attached receipt propagates to entry_links!
        approve_transactions(
            self.slug,
            [self.txns[1]["id"]],
            target_account_code="6220",
            data_dir=self.data_dir,
        )
        approve_transactions(
            self.slug,
            [self.txns[4]["id"]],
            target_account_code="6250",
            data_dir=self.data_dir,
        )
        post_res = post_ready_transactions(self.slug, data_dir=self.data_dir)
        self.assertEqual(post_res["posted_entries"], 2)

        # Also attach a PDF receipt directly to the ALREADY-POSTED bank_txn #5
        post_attached = attach_receipt(
            self.slug,
            file_bytes=_FAKE_PDF,
            filename="verizon_feb.pdf",
            bank_txn_id=self.txns[4]["id"],
            data_dir=self.data_dir,
        )
        self.assertIsNotNone(post_attached["entry_id"])
        self.assertEqual(post_attached["link_type"], "receipt")

        # Verify both receipts are in entry_links with link_type='receipt'
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            el_rows = con.execute(
                "SELECT entry_id, bank_txn_id, source_document_id, link_type "
                "FROM entry_links WHERE link_type = 'receipt' ORDER BY id ASC"
            ).fetchall()
            self.assertEqual(len(el_rows), 2)
        finally:
            con.close()

        # Verify ledger hash chain remains 100% valid
        chain = verify_chain(paths.books_db)
        self.assertTrue(chain["valid"])

        # Verify Year-End CPA Workpaper Packet includes both receipts & verifies SHA-256 in MANIFEST.json
        pkt = build_year_end_packet(self.slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            names = zf.namelist()
            self.assertIn("receipts/INDEX.json", names)
            rcpt_files = [n for n in names if n.startswith("receipts/") and n != "receipts/INDEX.json"]
            self.assertEqual(len(rcpt_files), 2)

            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            manifest_map = {f["filename"]: f for f in manifest["files"]}
            for rf in rcpt_files + ["receipts/INDEX.json"]:
                self.assertIn(rf, manifest_map)
                raw = zf.read(rf)
                self.assertEqual(hashlib.sha256(raw).hexdigest(), manifest_map[rf]["sha256"])
                self.assertEqual(len(raw), manifest_map[rf]["byte_size"])

            idx = json.loads(zf.read("receipts/INDEX.json").decode("utf-8"))
            self.assertEqual(idx["receipt_count"], 2)

    def test_cli_and_http_receipt_workflow(self) -> None:
        jpg_file = self.data_dir / "verizon.jpg"
        jpg_file.write_bytes(_FAKE_JPG)

        # CLI attach-receipt (upload unmatched)
        buf1 = io.StringIO()
        with patch("sys.stdout", buf1):
            cli_main([
                "smb", "--data-dir", str(self.data_dir),
                "attach-receipt", "--slug", self.slug,
                "--amount", "89.99", "--date", "2026-02-15",
                "--vendor", "Verizon",
                str(jpg_file),
            ])
        up = json.loads(buf1.getvalue())
        rid = up["receipt_id"]
        self.assertEqual(up["amount_cents"], 89_99)

        # CLI match-receipts
        buf2 = io.StringIO()
        with patch("sys.stdout", buf2):
            cli_main([
                "smb", "--data-dir", str(self.data_dir),
                "match-receipts", "--slug", self.slug,
                "--receipt-id", str(rid),
            ])
        matched = json.loads(buf2.getvalue())
        self.assertEqual(matched["candidate_count"], 1)
        self.assertEqual(matched["candidates"][0]["bank_txn_id"], self.txns[4]["id"])

        # HTTP server workflow
        srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
        port = srv.server_address[1]
        token = srv.session_token
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            auth = {"X-LocalCPA-Token": token, "Origin": base}

            # 1. Bad magic bytes -> 415
            req_bad = urllib.request.Request(
                f"{base}/api/smb/receipts/upload?slug={self.slug}&filename=evil.png",
                data=b"NOT_A_PNG",
                headers={**auth, "Content-Type": "image/png"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                urllib.request.urlopen(req_bad)
            self.assertEqual(ctx_bad.exception.code, 415)

            # 2. Valid PNG upload -> 200
            req_up = urllib.request.Request(
                f"{base}/api/smb/receipts/upload?slug={self.slug}&filename=hd.png&amount=142.50&receipt_date=2026-02-11",
                data=_FAKE_PNG,
                headers={**auth, "Content-Type": "image/png"},
                method="POST",
            )
            with urllib.request.urlopen(req_up) as resp:
                self.assertEqual(resp.status, 200)
                up_http = json.loads(resp.read().decode("utf-8"))
            http_rid = up_http["receipt_id"]

            # 3. GET /api/smb/receipts/match -> suggests txn #2
            req_m = urllib.request.Request(
                f"{base}/api/smb/receipts/match?slug={self.slug}&receipt_id={http_rid}",
                headers=auth,
            )
            with urllib.request.urlopen(req_m) as resp:
                m_http = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(m_http["candidate_count"], 1)

            # 4. POST /api/smb/receipts/attach -> links receipt to txn #2
            req_att = urllib.request.Request(
                f"{base}/api/smb/receipts/attach",
                data=json.dumps({
                    "slug": self.slug,
                    "receipt_id": http_rid,
                    "bank_txn_id": self.txns[1]["id"],
                }).encode("utf-8"),
                headers={**auth, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_att) as resp:
                att_http = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(att_http["bank_txn_id"], self.txns[1]["id"])

            # 5. GET /api/smb/receipts -> returns both receipts
            req_list = urllib.request.Request(
                f"{base}/api/smb/receipts?slug={self.slug}",
                headers=auth,
            )
            with urllib.request.urlopen(req_list) as resp:
                lst = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(lst["receipts"]), 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_posted_receipt_freeze_and_packet_tax_year_scoping(self) -> None:
        import sqlite3
        from local_cpa.workspaces import open_workspace_ledger
        from local_cpa.ledger import post_entry

        # Post a 2026 txn and attach a receipt with a messy Windows-style path filename
        approve_transactions(self.slug, [self.txns[0]["id"]], target_account_code="6220", data_dir=self.data_dir)
        post_ready_transactions(self.slug, data_dir=self.data_dir)

        rec_2026 = attach_receipt(
            self.slug,
            file_bytes=_FAKE_PDF + b"2026",
            filename=r"..\..\weird dir\inv#1.pdf",
            bank_txn_id=self.txns[0]["id"],
            data_dir=self.data_dir,
        )
        self.assertIsNotNone(rec_2026["entry_id"])

        # Post a prior-year (2025) journal entry and attach a 2025 receipt directly to it
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        db_path = Path(con.execute("PRAGMA database_list").fetchone()[2])
        con.close()
        je_2025 = post_entry(
            db_path,
            "2025-11-15",
            "MAIN",
            "Prior year supplies",
            [
                {"account_code": "6220", "debit": "50.00"},
                {"account_code": "1010", "credit": "50.00"},
            ],
        )
        entry_2025 = int(je_2025["entry_id"])
        attach_receipt(
            self.slug,
            file_bytes=_FAKE_PNG + b"2025",
            filename="old_2025.png",
            entry_id=entry_2025,
            receipt_date="2025-11-15",
            data_dir=self.data_dir,
        )

        # 1. Reassigning a receipt already linked to a posted JE must be blocked
        with self.assertRaises(ValueError):
            attach_receipt(
                self.slug,
                receipt_id=rec_2026["receipt_id"],
                entry_id=entry_2025,
                data_dir=self.data_dir,
            )

        # 2. Deleting a posted receipt_attachment via raw SQL must be blocked by NoCRUD trigger
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("DELETE FROM receipt_attachments WHERE id = ?", (rec_2026["receipt_id"],))
        finally:
            con.close()

        # 3. TY2026 packet includes ONLY the 2026 receipt with sanitized archive name (no 2025 receipt)
        pkt = build_year_end_packet(self.slug, tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as zf:
            names = zf.namelist()
            receipt_files = [n for n in names if n.startswith("receipts/") and n != "receipts/INDEX.json"]
            self.assertEqual(len(receipt_files), 1)
            self.assertTrue(receipt_files[0].endswith("_inv_1.pdf"), receipt_files)
            self.assertNotIn("..", receipt_files[0])
            self.assertNotIn("\\", receipt_files[0])


if __name__ == "__main__":
    unittest.main()
