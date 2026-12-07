"""
Integration & Security Test Suite for LocalCPA v0.3 Track M6:
- Static frontend extraction & strict CSP (zero 'unsafe-inline', zero inline scripts/styles/handlers, path traversal guard)
- Full end-to-end CPA write-up workflow over live HTTP (workspaces, accounts, 25 MiB CSV upload + 413/415,
  slug traversal rejection, payee review queue, bulk-approve safety, owner draw, split gross-up, paired transfer,
  post-ready, zero-plug reconcile finalize, Schedule C / P&L / BS / TB / GL / 1099-NEC / 1040-ES / ZIP packet download)
- CLI `local-cpa smb ...`, `setup --client claude` IRC § 7216 gate, `ledger init --template schedule-c-cash`
- `pyproject.toml` packaging & zero-dependency invariant
"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import re
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from local_cpa import cli
from local_cpa.web import MAX_UPLOAD_BYTES, create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_json(
    opener: urllib.request.OpenerDirector,
    base: str,
    path: str,
    token: str,
    body=None,
):
    headers = {"X-LocalCPA-Token": token}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with opener.open(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestV03M6StaticAndCSP(unittest.TestCase):
    def test_static_assets_strict_csp_and_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            srv = create_server(
                host="127.0.0.1",
                port=0,
                ledger_path=Path(td) / "legacy.sqlite",
                rag_path=Path(td) / "rag.sqlite",
                data_dir=Path(td),
            )
            port = srv.server_address[1]
            token = srv.session_token
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. GET / -> 200, strict CSP without 'unsafe-inline', meta token, no inline script/style/on*
                with opener.open(base + "/", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    csp = r.headers.get("Content-Security-Policy", "")
                    self.assertIn("default-src 'self'", csp)
                    self.assertIn("script-src 'self'", csp)
                    self.assertIn("style-src 'self'", csp)
                    self.assertIn("frame-ancestors 'none'", csp)
                    self.assertNotIn("unsafe-inline", csp.lower())
                    self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(r.headers.get("Cache-Control"), "no-store")
                    html = r.read().decode("utf-8")

                self.assertIn(f'<meta name="local-cpa-token" content="{token}" />', html)
                self.assertIn('<link rel="stylesheet" href="/static/styles.css" />', html)
                self.assertIn('<script src="/static/app.js" defer></script>', html)
                # Zero inline <script> bodies, zero <style> tags, zero style= attributes, zero on*= attributes
                self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE))
                self.assertIsNone(re.search(r"<style\b", html, re.IGNORECASE))
                self.assertIsNone(re.search(r'\sstyle\s*=', html, re.IGNORECASE))
                self.assertIsNone(re.search(r'\son[a-z]+\s*=', html, re.IGNORECASE))

                # 2. GET /static/styles.css and /static/app.js
                with opener.open(base + "/static/styles.css", timeout=5) as r_css:
                    self.assertEqual(r_css.status, 200)
                    self.assertIn("text/css", r_css.headers.get("Content-Type", ""))
                    self.assertEqual(r_css.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(r_css.headers.get("Cache-Control"), "no-store")
                    css_txt = r_css.read().decode("utf-8")
                    self.assertNotIn("http://", css_txt)
                    self.assertNotIn("https://", css_txt)

                with opener.open(base + "/static/app.js", timeout=5) as r_js:
                    self.assertEqual(r_js.status, 200)
                    self.assertIn("application/javascript", r_js.headers.get("Content-Type", ""))
                    self.assertEqual(r_js.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(r_js.headers.get("Cache-Control"), "no-store")
                    js_txt = r_js.read().decode("utf-8")
                    self.assertNotIn("alert(", js_txt)
                    self.assertIsNone(re.search(r'\sstyle\s*=', js_txt, re.IGNORECASE))
                    self.assertIsNone(re.search(r'\sonclick\s*=', js_txt, re.IGNORECASE))

                # 3. Path traversal on /static/* rejected (404 or 403)
                for bad_path in (
                    "/static/../ledger.py",
                    "/static/%2e%2e/ledger.py",
                    "/static/index.html",
                    "/static/../../pyproject.toml",
                ):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("GET", bad_path)
                        resp = conn.getresponse()
                        resp.read()
                        self.assertIn(resp.status, (403, 404), f"Expected 403/404 for {bad_path}, got {resp.status}")
                    finally:
                        conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)


class TestV03M6EndToEndHTTPWorkflow(unittest.TestCase):
    def test_full_cpa_writeup_workflow_and_http_guards(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            srv = create_server(
                host="127.0.0.1",
                port=0,
                ledger_path=data_dir / "legacy.sqlite",
                rag_path=data_dir / "rag.sqlite",
                data_dir=data_dir,
            )
            port = srv.server_address[1]
            token = srv.session_token
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"

            try:
                # 1. Slug traversal rejected with 400
                for bad_slug in ("../evil", "a/b", "BAD_UPPER", "firm"):
                    req = urllib.request.Request(
                        base + "/api/smb/workspace?slug=" + urllib.parse.quote(bad_slug),
                        headers={"X-LocalCPA-Token": token},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        opener.open(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 400)
                    ctx.exception.close()

                # 2. Create client workspace
                st, ws = _http_json(
                    opener,
                    base,
                    "/api/smb/workspaces",
                    token,
                    {
                        "slug": "acme-2026",
                        "display_name": "Acme Plumbing LLC",
                        "tax_year": 2026,
                        "filing_status": "single",
                        "industry": "Plumbing Services",
                        "ein_last4": "4321",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(ws["slug"], "acme-2026")

                # 3. Add checking (1010) and credit card (2110) with opening balances
                _, chk = _http_json(
                    opener,
                    base,
                    "/api/smb/bank-accounts",
                    token,
                    {
                        "slug": "acme-2026",
                        "account_code": "1010",
                        "account_name": "Chase Business Checking",
                        "institution": "Chase",
                        "last4": "1111",
                        "kind": "checking",
                        "sign_convention": "positive_inflow",
                        "opening_balance_cents": 1_000_000,  # $10,000.00
                        "opening_date": "2025-12-31",
                    },
                )
                chk_id = chk["id"]

                _, cc = _http_json(
                    opener,
                    base,
                    "/api/smb/bank-accounts",
                    token,
                    {
                        "slug": "acme-2026",
                        "account_code": "2110",
                        "account_name": "Amex Business Gold",
                        "institution": "Amex",
                        "last4": "2222",
                        "kind": "credit_card",
                        "sign_convention": "positive_outflow",
                        "opening_balance_cents": 50_000,  # $500.00 owed
                        "opening_date": "2025-12-31",
                    },
                )
                cc_id = cc["id"]

                # 4. Upload validation: 415 on bad Content-Type & 413 when Content-Length > MAX_UPLOAD_BYTES
                bad_ct_req = urllib.request.Request(
                    f"{base}/api/smb/import-csv?slug=acme-2026&bank_account_id={chk_id}",
                    data=b"Date,Description,Amount\n2026-01-05,TEST,-10.00\n",
                    headers={"X-LocalCPA-Token": token, "Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as e415:
                    opener.open(bad_ct_req, timeout=5)
                self.assertEqual(e415.exception.code, 415)
                e415.exception.close()

                # Send oversized Content-Length header without actually uploading 26 MiB
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("POST", f"/api/smb/import-csv?slug=acme-2026&bank_account_id={chk_id}")
                    conn.putheader("Host", f"127.0.0.1:{port}")
                    conn.putheader("X-LocalCPA-Token", token)
                    conn.putheader("Content-Type", "text/csv")
                    conn.putheader("Content-Length", str(MAX_UPLOAD_BYTES + 1))
                    conn.endheaders()
                    resp413 = conn.getresponse()
                    resp413.read()
                    self.assertEqual(resp413.status, 413)
                finally:
                    conn.close()

                # 5. Upload Checking CSV:
                # Opening $10,000.00
                # +971.00 STRIPE PAYOUT (gross-up +1000 sales / -29 fee)
                # -2500.00 ZELLE JANE CONTRACTOR (1099-NEC >= $2,000!)
                # -120.00 TRADER JOES PERSONAL (Owner Draw)
                # -100.00 CLIENT LUNCH CAFE (50% Meals)
                # -300.00 AMEX EPAYMENT (Transfer to CC)
                # -75.00 CHECK 1042 (Ask Client -> then resolve to 6220 Supplies)
                # Sum = +971 - 2500 - 120 - 100 - 300 - 75 = -2124.00 -> Closing = $7,876.00 (787600 cents)
                chk_csv = (
                    "Date,Description,Amount\n"
                    "2026-01-05,STRIPE TRANSFER PAYOUT,971.00\n"
                    "2026-01-08,ZELLE PAYMENT JANE CONTRACTOR,-2500.00\n"
                    "2026-01-10,TRADER JOES PERSONAL GROCERY,-120.00\n"
                    "2026-01-12,BISTRO CLIENT LUNCH,-100.00\n"
                    "2026-01-15,AMEX EPAYMENT AUTOPAY,-300.00\n"
                    "2026-01-20,CHECK 1042,-75.00\n"
                ).encode("utf-8")

                req_chk = urllib.request.Request(
                    f"{base}/api/smb/import-csv?slug=acme-2026&bank_account_id={chk_id}"
                    "&filename=jan_checking.csv&opening_cents=1000000&closing_cents=787600"
                    "&period_start=2026-01-01&period_end=2026-01-31",
                    data=chk_csv,
                    headers={"X-LocalCPA-Token": token, "Content-Type": "text/csv"},
                )
                with opener.open(req_chk, timeout=10) as r:
                    chk_imp = json.loads(r.read().decode("utf-8"))
                self.assertTrue(chk_imp["reconciled_tie_out"])
                self.assertEqual(chk_imp["variance_cents"], 0)
                self.assertEqual(chk_imp["rows_inserted"], 6)

                # 6. Upload Credit Card CSV (positive_outflow):
                # Opening $500.00 owed
                # +150.00 HOME DEPOT #1234 (charge -> signed_cents = -15000, increases CC balance)
                # -300.00 AUTOPAY PAYMENT THANK YOU (payment -> signed_cents = +30000, decreases CC balance)
                # Closing = 500 + 150 - 300 = $350.00 (35000 cents)
                cc_csv = (
                    "Date,Description,Amount\n"
                    "2026-01-11,HOME DEPOT #1234,150.00\n"
                    "2026-01-16,AUTOPAY PAYMENT THANK YOU,-300.00\n"
                ).encode("utf-8")
                req_cc = urllib.request.Request(
                    f"{base}/api/smb/import-csv?slug=acme-2026&bank_account_id={cc_id}"
                    "&filename=jan_amex.csv&opening_cents=50000&closing_cents=35000"
                    "&period_start=2026-01-01&period_end=2026-01-31",
                    data=cc_csv,
                    headers={"X-LocalCPA-Token": token, "Content-Type": "text/csv"},
                )
                with opener.open(req_cc, timeout=10) as r:
                    cc_imp = json.loads(r.read().decode("utf-8"))
                self.assertTrue(cc_imp["reconciled_tie_out"])
                self.assertEqual(cc_imp["variance_cents"], 0)
                self.assertEqual(cc_imp["rows_inserted"], 2)

                # 7. Inspect review queue & verify Bulk Accept Safe NEVER approves merchant_pack items
                _, q_before = _http_json(opener, base, "/api/smb/review-queue?slug=acme-2026", token)
                all_txns = [tx for g in q_before["groups"] for tx in g["transactions"]]
                self.assertEqual(len(all_txns), 8)

                _, bulk_res = _http_json(
                    opener, base, "/api/smb/review/bulk-approve-safe", token, {"slug": "acme-2026"}
                )
                # HOME DEPOT is merchant_pack -> MUST NOT be bulk-approved!
                self.assertEqual(bulk_res["approved_txn_count"], 0)

                def find_txn(substr: str):
                    for tx in all_txns:
                        if substr in tx["raw_description"].upper():
                            return tx
                    raise AssertionError(f"Missing txn matching {substr}")

                tx_stripe = find_txn("STRIPE")
                tx_zelle = find_txn("ZELLE")
                tx_personal = find_txn("TRADER JOES")
                tx_lunch = find_txn("BISTRO")
                tx_chk_xfer = find_txn("AMEX EPAYMENT")
                tx_cc_xfer = find_txn("AUTOPAY PAYMENT")
                tx_check = find_txn("CHECK 1042")
                tx_hd = find_txn("HOME DEPOT")

                # 8. Add 1099 vendor for Jane Contractor (missing W-9 to test W-9 Chase List)
                _, vendor = _http_json(
                    opener,
                    base,
                    "/api/smb/vendors",
                    token,
                    {
                        "slug": "acme-2026",
                        "name": "Jane Contractor LLC",
                        "tax_classification": "single_member_llc",
                        "w9_status": "missing",
                    },
                )
                vendor_id = vendor["id"]

                # 9. Review actions:
                # - Stripe net deposit gross-up (+1000.00 sales 4010, -29.00 merchant fee 6272)
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/split",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_id": tx_stripe["bank_txn_id"],
                        "splits": [
                            {"account_code": "4010", "signed_cents": 100_000, "memo": "Gross Stripe Sales"},
                            {"account_code": "6272", "signed_cents": -2_900, "memo": "Stripe Processing Fee"},
                        ],
                    },
                )
                # - Approve Jane Contractor -> 6110 Contract Labor with vendor_id
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/approve",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_ids": [tx_zelle["bank_txn_id"]],
                        "target_account_code": "6110",
                        "vendor_id": vendor_id,
                    },
                )
                # - Mark Trader Joes as Owner Draw (3200)
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/owner-draw",
                    token,
                    {"slug": "acme-2026", "bank_txn_ids": [tx_personal["bank_txn_id"]]},
                )
                # - Approve Bistro lunch -> 6242 Meals (50% deductible)
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/approve",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_ids": [tx_lunch["bank_txn_id"]],
                        "target_account_code": "6242",
                    },
                )
                # - Pair & mark transfer between Checking and Amex
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/transfer",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_id": tx_chk_xfer["bank_txn_id"],
                        "paired_bank_txn_id": tx_cc_xfer["bank_txn_id"],
                    },
                )
                # - Approve Home Depot -> 6220 Supplies + save client rule
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/approve",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_ids": [tx_hd["bank_txn_id"]],
                        "target_account_code": "6220",
                        "create_rule": True,
                        "rule_scope": "client",
                    },
                )
                # - Flag Check 1042 Ask Client, check export, then resolve to 6220
                _http_json(
                    opener,
                    base,
                    "/api/smb/review/ask-client",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_ids": [tx_check["bank_txn_id"]],
                        "question": "Who was Check #1042 payable to?",
                    },
                )
                _, ask_md = _http_json(
                    opener, base, "/api/smb/ask-client/export?slug=acme-2026&format=markdown", token
                )
                self.assertIn("Check #1042", ask_md["content"])

                _http_json(
                    opener,
                    base,
                    "/api/smb/review/resolve-answer",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_txn_id": tx_check["bank_txn_id"],
                        "answer": "Plumbing valves for job site",
                        "target_account_code": "6220",
                    },
                )

                # 10. Post all ready transactions atomically
                _, post_res = _http_json(
                    opener, base, "/api/smb/post-ready", token, {"slug": "acme-2026"}
                )
                self.assertEqual(post_res["posted_txns"], 8)
                # 8 JEs because the cross-date paired Checking<->Amex transfer posts 2 JEs via 1099 Clearing!
                self.assertEqual(post_res["posted_entries"], 8)

                # 11. Reconcile & finalize BOTH accounts
                _, recon_chk = _http_json(
                    opener,
                    base,
                    "/api/smb/reconcile/finalize",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_account_id": chk_id,
                        "period_start": "2026-01-01",
                        "period_end": "2026-01-31",
                        "opening_cents": 1_000_000,
                        "closing_cents": 787_600,
                        "note": "Jan checking tied",
                    },
                )
                self.assertEqual(recon_chk["status"], "reconciled")
                self.assertEqual(recon_chk["variance_cents"], 0)

                _, recon_cc = _http_json(
                    opener,
                    base,
                    "/api/smb/reconcile/finalize",
                    token,
                    {
                        "slug": "acme-2026",
                        "bank_account_id": cc_id,
                        "period_start": "2026-01-01",
                        "period_end": "2026-01-31",
                        "opening_cents": 50_000,
                        "closing_cents": 35_000,
                        "note": "Jan Amex tied",
                    },
                )
                self.assertEqual(recon_cc["status"], "reconciled")
                self.assertEqual(recon_cc["variance_cents"], 0)

                # 12. Verify all reports: Schedule C, P&L, Balance Sheet, Trial Balance, GL drill-down, 1099-NEC, 1040-ES
                _, sched_c = _http_json(
                    opener, base, "/api/smb/reports/schedule-c?slug=acme-2026&tax_year=2026", token
                )
                self.assertEqual(sched_c["line_1_gross_receipts_cents"], 100_000)
                self.assertEqual(sched_c["book_to_tax_bridge"]["meals_50pct_disallowed_cents"], 5_000)
                self.assertTrue(sched_c["book_to_tax_bridge"]["reconciles"])
                self.assertEqual(sched_c["owner_equity_memo"]["owner_draws_cents"], 12_000)

                _, pnl = _http_json(
                    opener,
                    base,
                    "/api/smb/reports/pnl?slug=acme-2026&start_date=2026-01-01&end_date=2026-12-31",
                    token,
                )
                self.assertEqual(pnl["total_income_cents"], 100_000)
                self.assertEqual(pnl["non_deductible_addback_cents"], 5_000)

                _, bs = _http_json(
                    opener, base, "/api/smb/reports/balance-sheet?slug=acme-2026&as_of=2026-12-31", token
                )
                self.assertTrue(bs["balanced"])
                self.assertEqual(bs["total_assets_cents"], 787_600)
                self.assertEqual(bs["total_liabilities_cents"], 35_000)

                _, tb = _http_json(
                    opener, base, "/api/smb/reports/trial-balance?slug=acme-2026&as_of=2026-12-31", token
                )
                self.assertTrue(tb["balanced"])

                _, gl = _http_json(
                    opener, base, "/api/smb/reports/gl?slug=acme-2026&tax_line=L11_contract_labor", token
                )
                self.assertEqual(gl["line_count"], 1)
                self.assertEqual(gl["lines"][0]["vendor_name"], "Jane Contractor LLC")

                _, nec = _http_json(
                    opener, base, "/api/smb/reports/1099-nec?slug=acme-2026&tax_year=2026", token
                )
                self.assertEqual(nec["threshold_cents"], 200_000)
                self.assertEqual(nec["summary"]["requires_1099_nec_count"], 1)
                self.assertEqual(nec["summary"]["w9_chase_count"], 1)

                _, es = _http_json(
                    opener, base, "/api/smb/reports/1040-es?slug=acme-2026&tax_year=2026", token
                )
                self.assertIn("Planning Worksheet", es["banner"])

                _, firm = _http_json(opener, base, "/api/smb/firm-overview", token)
                self.assertEqual(firm["client_count"], 1)
                self.assertTrue(firm["all_chains_valid"])
                self.assertEqual(firm["clients"][0]["unreconciled_batches_count"], 0)

                # 13. Build & download Year-End CPA Workpaper Packet (.zip)
                _, pkt = _http_json(
                    opener, base, "/api/smb/packet", token, {"slug": "acme-2026", "tax_year": 2026}
                )
                self.assertTrue(pkt["chain_valid"])

                dl_req = urllib.request.Request(
                    base + "/api/smb/packet/download?slug=acme-2026&tax_year=2026",
                    headers={"X-LocalCPA-Token": token},
                )
                with opener.open(dl_req, timeout=10) as r_zip:
                    self.assertEqual(r_zip.status, 200)
                    self.assertEqual(r_zip.headers.get("Content-Type"), "application/zip")
                    zip_bytes = r_zip.read()

                with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("MANIFEST.json", names)
                    self.assertIn("01_SCHEDULE_C_LEAD_SHEET.csv", names)
                    self.assertIn("07_1099_NEC_WORKSHEET.csv", names)
                    manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
                    self.assertTrue(manifest["chain_valid"])
                    self.assertEqual(manifest["slug"], "acme-2026")
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)


class TestV03M6CLIAndPackaging(unittest.TestCase):
    def _run_cli(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(argv)
        return buf.getvalue()

    def test_cli_setup_irc7216_gate_and_ledger_schedule_c(self):
        # setup --client claude fails without --acknowledge-cloud-egress
        with self.assertRaises(ValueError) as ctx:
            self._run_cli(["setup", "--client", "claude"])
        self.assertIn("7216", str(ctx.exception))

        # setup --client claude --dry-run succeeds and includes IRC § 7216 warning
        out = json.loads(self._run_cli(["setup", "--client", "claude", "--dry-run"]))
        self.assertTrue(out["dry_run"])
        self.assertIn("irc_7216_warning", out)

        # ledger init --template schedule-c-cash works
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "schedc.sqlite"
            init_out = json.loads(
                self._run_cli(["ledger", "--db", str(db), "init", "--template", "schedule-c-cash"])
            )
            self.assertEqual(init_out["template"], "schedule-c-cash")

    def test_cli_smb_end_to_end_commands(self):
        with tempfile.TemporaryDirectory() as td:
            dd = str(Path(td))
            csv_file = Path(td) / "stmt.csv"
            csv_file.write_text(
                "Date,Description,Amount\n"
                "2026-02-01,CLIENT PAYMENT,5000.00\n"
                "2026-02-03,OFFICE DEPOT,-200.00\n"
                "2026-02-05,PERSONAL COFFEE,-50.00\n",
                encoding="utf-8",
            )

            init_res = json.loads(
                self._run_cli(
                    [
                        "smb",
                        "--data-dir",
                        dd,
                        "init-client",
                        "--slug",
                        "cli-client",
                        "--name",
                        "CLI Test Co",
                        "--tax-year",
                        "2026",
                        "--status",
                        "single",
                    ]
                )
            )
            self.assertEqual(init_res["slug"], "cli-client")

            clients = json.loads(self._run_cli(["smb", "--data-dir", dd, "list-clients"]))
            self.assertEqual(len(clients), 1)

            acct = json.loads(
                self._run_cli(
                    [
                        "smb",
                        "--data-dir",
                        dd,
                        "add-account",
                        "--slug",
                        "cli-client",
                        "--code",
                        "1010",
                        "--name",
                        "Checking",
                        "--kind",
                        "checking",
                        "--sign",
                        "positive_inflow",
                        "--opening",
                        "1000.00",
                        "--opening-date",
                        "2026-01-31",
                    ]
                )
            )
            acct_id = str(acct["id"])

            imp = json.loads(
                self._run_cli(
                    [
                        "smb",
                        "--data-dir",
                        dd,
                        "import-csv",
                        "--slug",
                        "cli-client",
                        "--account-id",
                        acct_id,
                        str(csv_file),
                        "--opening",
                        "1000.00",
                        "--closing",
                        "5750.00",
                        "--start-date",
                        "2026-02-01",
                        "--end-date",
                        "2026-02-28",
                    ]
                )
            )
            self.assertTrue(imp["reconciled_tie_out"])

            q = json.loads(
                self._run_cli(["smb", "--data-dir", dd, "review-queue", "--slug", "cli-client"])
            )
            txns = [tx for g in q["groups"] for tx in g["transactions"]]
            by_desc = {tx["raw_description"]: tx["bank_txn_id"] for tx in txns}

            self._run_cli(
                [
                    "smb",
                    "--data-dir",
                    dd,
                    "approve",
                    "--slug",
                    "cli-client",
                    "--txn-ids",
                    str(by_desc["CLIENT PAYMENT"]),
                    "--account",
                    "4010",
                ]
            )
            self._run_cli(
                [
                    "smb",
                    "--data-dir",
                    dd,
                    "approve",
                    "--slug",
                    "cli-client",
                    "--txn-ids",
                    str(by_desc["OFFICE DEPOT"]),
                    "--account",
                    "6180",
                    "--create-rule",
                    "--rule-scope",
                    "firm",
                ]
            )
            self._run_cli(
                [
                    "smb",
                    "--data-dir",
                    dd,
                    "owner-draw",
                    "--slug",
                    "cli-client",
                    "--txn-ids",
                    str(by_desc["PERSONAL COFFEE"]),
                ]
            )

            posted = json.loads(
                self._run_cli(["smb", "--data-dir", dd, "post-ready", "--slug", "cli-client"])
            )
            self.assertEqual(posted["posted_txns"], 3)

            recon = json.loads(
                self._run_cli(
                    [
                        "smb",
                        "--data-dir",
                        dd,
                        "reconcile",
                        "--slug",
                        "cli-client",
                        "--account-id",
                        acct_id,
                        "--start-date",
                        "2026-02-01",
                        "--end-date",
                        "2026-02-28",
                        "--opening",
                        "1000.00",
                        "--closing",
                        "5750.00",
                        "--finalize",
                    ]
                )
            )
            self.assertEqual(recon["status"], "reconciled")

            sc = json.loads(
                self._run_cli(["smb", "--data-dir", dd, "schedule-c", "--slug", "cli-client", "--tax-year", "2026"])
            )
            self.assertEqual(sc["line_31_tentative_profit_cents"], 480_000)

            nec = json.loads(
                self._run_cli(["smb", "--data-dir", dd, "1099-nec", "--slug", "cli-client", "--tax-year", "2026"])
            )
            self.assertEqual(nec["threshold_cents"], 200_000)

            es = json.loads(
                self._run_cli(["smb", "--data-dir", dd, "1040-es", "--slug", "cli-client", "--tax-year", "2026"])
            )
            self.assertIn("Planning Worksheet", es["banner"])

            ask_txt = self._run_cli(
                ["smb", "--data-dir", dd, "ask-client", "--slug", "cli-client", "--format", "markdown"]
            )
            self.assertIsInstance(ask_txt, str)

            lk = json.loads(
                self._run_cli(
                    [
                        "smb",
                        "--data-dir",
                        dd,
                        "lock-period",
                        "--slug",
                        "cli-client",
                        "--type",
                        "soft_lock",
                        "--through",
                        "2026-02-28",
                        "--reason",
                        "Feb close",
                    ]
                )
            )
            self.assertEqual(lk["event_type"], "soft_lock")

            firm = json.loads(self._run_cli(["smb", "--data-dir", dd, "firm-overview"]))
            self.assertEqual(firm["client_count"], 1)

            out_zip = Path(td) / "cli_packet.zip"
            pkt = json.loads(
                self._run_cli(
                    [
                        "smb",
                        "--data-dir",
                        dd,
                        "packet",
                        "--slug",
                        "cli-client",
                        "--tax-year",
                        "2026",
                        "--out",
                        str(out_zip),
                    ]
                )
            )
            self.assertTrue(out_zip.is_file())
            self.assertTrue(pkt["chain_valid"])

            # Subprocess smoke test verifying CLI entrypoint works cleanly via `python -m local_cpa.cli`
            proc = subprocess.run(
                [sys.executable, "-m", "local_cpa.cli", "setup", "--client", "claude"],
                cwd=str(REPO_ROOT),
                env={"PYTHONPATH": str(REPO_ROOT / "src")},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("7216", proc.stderr)

    def test_pyproject_package_data_and_zero_core_dependencies(self):
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["dependencies"], [])
        pkg_data = data["tool"]["setuptools"]["package-data"]["local_cpa"]
        self.assertIn("merchant_pack.json", pkg_data)
        self.assertIn("static/*", pkg_data)
        self.assertIn("prompts/*.md", pkg_data)


if __name__ == "__main__":
    unittest.main()
