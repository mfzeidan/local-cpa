"""
Tests for LocalCPA v0.4.0 Milestone 1: Optional Digital PDF Bank/Card Statement Intake.

Mocks `pdfplumber` cleanly in-memory so the core test suite runs with ZERO third-party
dependencies installed while verifying:
  - Chase, BofA, Amex (credit_card), and Wells Fargo digital PDF parsing
  - Exact integer-cent tie-out (`Opening + Σ == Closing` / `Opening - Σ == Closing`)
  - Multi-page `source_page` provenance in `bank_txns`
  - Within-statement repeat (`duplicate_ordinal`) vs. cross-batch duplicate separation
  - `%PDF-` magic-byte & 25 MiB size-cap validation
  - Graceful degradation (`PdfIntakeDependencyError` / HTTP 501) when `pdfplumber` is missing
  - CLI (`local-cpa smb import-pdf`) and Web HTTP (`POST /api/smb/import-pdf`) integration
"""
from __future__ import annotations

import builtins
import io
import json
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from local_cpa.cli import main as cli_main
from local_cpa.pdf_intake import (
    MAX_PDF_BYTES,
    PdfIntakeDependencyError,
    PdfStatementIdentityMismatchError,
    import_bank_pdf,
    parse_bank_statement_pdf,
    validate_pdf_bytes,
)
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace, open_workspace_ledger_ro


class _FakePdfPage:
    def __init__(self, text: str = "", tables=None):
        self._text = text
        self._tables = tables or []

    def extract_text(self) -> str:
        return self._text

    def extract_tables(self):
        return self._tables


class _FakePdfDoc:
    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_fake_pdfplumber(pages):
    mod = types.ModuleType("pdfplumber")
    mod.open = lambda bio: _FakePdfDoc(pages)
    return mod


@contextmanager
def _mock_pdfplumber(pages):
    fake_mod = _make_fake_pdfplumber(pages)
    with patch.dict(sys.modules, {"pdfplumber": fake_mod}):
        yield fake_mod


@contextmanager
def _hide_pdfplumber():
    real_import = builtins.__import__

    def _blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "pdfplumber" or name.startswith("pdfplumber."):
            raise ImportError("No module named 'pdfplumber'")
        return real_import(name, globals, locals, fromlist, level)

    with patch.dict(sys.modules, {"pdfplumber": None}):
        with patch("builtins.__import__", side_effect=_blocked_import):
            yield


class TestV04M1PdfIntake(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        create_workspace(
            "pdf-client",
            display_name="PDF Intake Test LLC",
            tax_year=2026,
            filing_status="single",
            data_dir=self.data_dir,
        )
        self.chk = add_bank_account(
            "pdf-client",
            account_code="1010",
            institution="Chase",
            last4="1234",
            kind="checking",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )
        self.card = add_bank_account(
            "pdf-client",
            account_code="2110",
            institution="American Express",
            last4="9001",
            kind="credit_card",
            sign_convention="positive_outflow",
            data_dir=self.data_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_pdf_bytes_rejects_bad_magic_and_oversize(self) -> None:
        with self.assertRaises(ValueError):
            validate_pdf_bytes(b"")
        with self.assertRaises(ValueError):
            validate_pdf_bytes(b"NOT_A_PDF_HEADER")
        with self.assertRaises(ValueError):
            validate_pdf_bytes(b"%PDF-" + b"0" * MAX_PDF_BYTES)
        validate_pdf_bytes(b"%PDF-1.7\nminimal")

    def test_missing_pdfplumber_graceful_error(self) -> None:
        with _hide_pdfplumber():
            with self.assertRaises(PdfIntakeDependencyError) as ctx:
                parse_bank_statement_pdf(b"%PDF-1.7\nfake")
            self.assertIn("pdfplumber", str(ctx.exception))
            self.assertIn("pdf-intake", str(ctx.exception))

    def test_chase_multipage_checking_pdf_tie_out_and_source_page(self) -> None:
        page1 = _FakePdfPage(
            text=(
                "JPMorgan Chase Bank, N.A.\n"
                "Statement Period: January 1, 2026 through January 31, 2026\n"
                "Beginning Balance: $10,000.00\n"
                "Ending Balance: $11,220.00\n"
                "Deposits and Additions\n"
                "01/05 CLIENT INVOICE WIRE 2,500.00\n"
                "ATM & Debit Card Withdrawals\n"
                "01/10 HOME DEPOT #0123 450.00\n"
                "01/10 PARKING METER GARAGE 15.00\n"
                "01/10 PARKING METER GARAGE 15.00\n"
            )
        )
        page2 = _FakePdfPage(
            text=(
                "JPMorgan Chase Bank, N.A. Page 2 of 2\n"
                "Electronic Withdrawals\n"
                "01/22 COMCAST BUSINESS 800.00\n"
            )
        )
        pdf_bytes = b"%PDF-1.7\n%chase-multipage-fixture"

        with _mock_pdfplumber([page1, page2]):
            res = import_bank_pdf(
                "pdf-client",
                self.chk["id"],
                pdf_bytes,
                filename="chase_2026_01.pdf",
                data_dir=self.data_dir,
            )

        self.assertEqual(res["detected_bank"], "chase")
        self.assertEqual(res["page_count"], 2)
        self.assertEqual(res["period_start"], "2026-01-01")
        self.assertEqual(res["period_end"], "2026-01-31")
        self.assertEqual(res["opening_balance_cents"], 10000_00)
        self.assertEqual(res["closing_balance_cents"], 11220_00)
        self.assertEqual(res["computed_closing_cents"], 11220_00)
        self.assertEqual(res["variance_cents"], 0)
        self.assertTrue(res["reconciled_tie_out"])
        self.assertEqual(res["rows_inserted"], 5)
        self.assertEqual(res["within_batch_repeats"], 1)
        self.assertEqual(res["parser_version"], "pdf-v1")

        # Verify source_page provenance and duplicate_ordinal in SQLite
        con = open_workspace_ledger_ro("pdf-client", data_dir=self.data_dir)
        try:
            rows = con.execute(
                "SELECT txn_date, raw_description, signed_cents, duplicate_ordinal, source_page "
                "FROM bank_txns ORDER BY row_num ASC"
            ).fetchall()
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]["source_page"], 1)
            self.assertEqual(rows[0]["signed_cents"], 2500_00)
            self.assertEqual(rows[2]["duplicate_ordinal"], 1)
            self.assertEqual(rows[3]["duplicate_ordinal"], 2)
            self.assertEqual(rows[4]["source_page"], 2)
            self.assertEqual(rows[4]["signed_cents"], -800_00)
        finally:
            con.close()

        # Re-importing the exact same PDF skips all 5 rows as cross-batch duplicates
        with _mock_pdfplumber([page1, page2]):
            res2 = import_bank_pdf(
                "pdf-client",
                self.chk["id"],
                pdf_bytes,
                filename="chase_2026_01_reimport.pdf",
                data_dir=self.data_dir,
            )
        self.assertEqual(res2["rows_inserted"], 0)
        self.assertEqual(res2["cross_batch_duplicates_skipped"], 5)

    def test_amex_credit_card_pdf_exact_tie_out(self) -> None:
        # Credit card: Opening $500.00 + Purchases ($120 + $80) - Payment ($300) = Ending $400.00
        # Universal signed_cents: -120_00 + -80_00 + 300_00 = +100_00
        # Liability tie-out: opening (500_00) - total_signed (+100_00) = 400_00
        page1 = _FakePdfPage(
            text=(
                "American Express Business Gold\n"
                "Statement Period: 02/01/2026 - 02/28/2026\n"
                "Previous Balance: $500.00\n"
                "New Balance: $400.00\n"
                "02/04/2026 AUTOPAY PAYMENT RECEIVED -300.00\n"
                "02/10/2026 ADOBE CREATIVE CLOUD 120.00\n"
                "02/15/2026 ULINE SHIPPING SUPPLIES 80.00\n"
            )
        )
        with _mock_pdfplumber([page1]):
            res = import_bank_pdf(
                "pdf-client",
                self.card["id"],
                b"%PDF-1.7\n%amex-fixture",
                filename="amex_2026_02.pdf",
                data_dir=self.data_dir,
            )
        self.assertEqual(res["detected_bank"], "amex")
        self.assertTrue(res["reconciled_tie_out"])
        self.assertEqual(res["variance_cents"], 0)
        self.assertEqual(res["computed_closing_cents"], 400_00)
        self.assertEqual(res["rows_inserted"], 3)

    def test_wells_fargo_split_table_and_bofa_parsing(self) -> None:
        wf_page = _FakePdfPage(
            text=(
                "Wells Fargo Business Checking\n"
                "Statement Period: 03/01/2026 to 03/31/2026\n"
                "Beginning balance on 03/01: $2,000.00\n"
                "Ending balance on 03/31: $2,650.00\n"
            ),
            tables=[
                [
                    ["Date", "Description", "Deposits/Additions", "Withdrawals/Subtractions"],
                    ["03/05", "STRIPE PAYOUT", "1,000.00", ""],
                    ["03/12", "VERIZON WIRELESS", "", "350.00"],
                ]
            ],
        )
        with _mock_pdfplumber([wf_page]):
            parsed = parse_bank_statement_pdf(
                b"%PDF-1.7\n%wf-fixture",
                account_kind="checking",
                sign_convention="positive_inflow",
            )
        self.assertEqual(parsed["detected_bank"], "wells_fargo")
        self.assertEqual(parsed["opening_balance_cents"], 2000_00)
        self.assertEqual(parsed["closing_balance_cents"], 2650_00)
        self.assertEqual(len(parsed["rows"]), 2)
        self.assertEqual(parsed["rows"][0]["signed_cents"], 1000_00)
        self.assertEqual(parsed["rows"][1]["signed_cents"], -350_00)

        bofa_page = _FakePdfPage(
            text=(
                "Bank of America Business Advantage\n"
                "12/15/2025 to 01/14/2026\n"
                "Beginning balance: $1,000.00\n"
                "Ending balance: $900.00\n"
                "12/28 OFFICE DEPOT -40.00\n"
                "01/03 SHELL OIL -60.00\n"
            )
        )
        with _mock_pdfplumber([bofa_page]):
            parsed_bofa = parse_bank_statement_pdf(b"%PDF-1.7\n%bofa-rollover")
        self.assertEqual(parsed_bofa["detected_bank"], "bofa")
        self.assertEqual(parsed_bofa["rows"][0]["iso_date"], "2025-12-28")
        self.assertEqual(parsed_bofa["rows"][1]["iso_date"], "2026-01-03")

    def test_cli_and_http_import_pdf(self) -> None:
        pdf_file = self.data_dir / "sample_chase.pdf"
        pdf_file.write_bytes(b"%PDF-1.7\n%cli-http-fixture")
        page = _FakePdfPage(
            text=(
                "Chase Business Complete Banking\n"
                "Statement Period: 04/01/2026 - 04/30/2026\n"
                "Beginning Balance: $1,000.00\n"
                "Ending Balance: $1,450.00\n"
                "Deposits and Additions\n"
                "04/02 CLIENT DEPOSIT 500.00\n"
                "Electronic Withdrawals\n"
                "04/15 USPS POSTAGE 50.00\n"
            )
        )

        # CLI test
        buf = io.StringIO()
        with _mock_pdfplumber([page]), patch("sys.stdout", buf):
            cli_main([
                "smb",
                "--data-dir",
                str(self.data_dir),
                "import-pdf",
                "--slug",
                "pdf-client",
                "--account-id",
                str(self.chk["id"]),
                str(pdf_file),
            ])
        cli_out = json.loads(buf.getvalue())
        self.assertTrue(cli_out["reconciled_tie_out"])
        self.assertEqual(cli_out["rows_inserted"], 2)

        # HTTP server test
        srv = create_server(host="127.0.0.1", port=0, data_dir=self.data_dir)
        port = srv.server_address[1]
        token = srv.session_token
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            headers = {
                "X-LocalCPA-Token": token,
                "Origin": base,
                "Content-Type": "application/pdf",
            }
            url = (
                f"{base}/api/smb/import-pdf?slug=pdf-client"
                f"&bank_account_id={self.chk['id']}&filename=http_stmt.pdf"
            )

            # 1. Bad magic bytes -> 415
            req_bad = urllib.request.Request(url, data=b"NOT_PDF", headers=headers, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                urllib.request.urlopen(req_bad)
            self.assertEqual(ctx_bad.exception.code, 415)

            # 2. Missing pdfplumber -> 501 with install hint
            with _hide_pdfplumber():
                req_501 = urllib.request.Request(
                    url, data=b"%PDF-1.7\nhello", headers=headers, method="POST"
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_501:
                    urllib.request.urlopen(req_501)
                self.assertEqual(ctx_501.exception.code, 501)
                body_501 = json.loads(ctx_501.exception.read().decode("utf-8"))
                self.assertEqual(body_501["missing_optional_dependency"], "pdfplumber")

            # 3. Valid PDF -> 200 (cross-batch deduped against CLI import above)
            with _mock_pdfplumber([page]):
                req_ok = urllib.request.Request(
                    url, data=b"%PDF-1.7\n%http-ok", headers=headers, method="POST"
                )
                with urllib.request.urlopen(req_ok) as resp:
                    self.assertEqual(resp.status, 200)
                    body_ok = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body_ok["detected_bank"], "chase")
                self.assertTrue(body_ok["reconciled_tie_out"])
                self.assertEqual(body_ok["cross_batch_duplicates_skipped"], 2)

            # 4. Wrong account last-4 / wrong entity -> HTTP 409 Conflict
            wrong_entity_page = _FakePdfPage(
                text=(
                    "JPMorgan Chase Bank, N.A.\n"
                    "Acme HVAC LLC\n"
                    "Account Number: 0000009999\n"
                    "Statement Period: 05/01/2026 - 05/31/2026\n"
                    "Beginning Balance: $500.00\n"
                    "Ending Balance: $450.00\n"
                    "Electronic Withdrawals\n"
                    "05/10 SUPPLY HOUSE 50.00\n"
                )
            )
            with _mock_pdfplumber([wrong_entity_page]):
                req_409 = urllib.request.Request(
                    url, data=b"%PDF-1.7\n%wrong-entity", headers=headers, method="POST"
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_409:
                    urllib.request.urlopen(req_409)
                self.assertEqual(ctx_409.exception.code, 409)
                body_409 = json.loads(ctx_409.exception.read().decode("utf-8"))
                self.assertIn("identity_mismatch", body_409)
                kinds = {m["kind"] for m in body_409["identity_mismatch"]["mismatches"]}
                self.assertEqual(kinds, {"account_last4_mismatch", "entity_name_mismatch"})

                # Override via query param -> 200 with identity_check == 'overridden'
                req_override = urllib.request.Request(
                    url + "&allow_identity_mismatch=1",
                    data=b"%PDF-1.7\n%wrong-entity-override",
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_override) as resp_ov:
                    self.assertEqual(resp_ov.status, 200)
                    body_ov = json.loads(resp_ov.read().decode("utf-8"))
                self.assertEqual(body_ov["identity_check"], "overridden")
                self.assertEqual(len(body_ov["identity_warnings"]), 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_statement_header_identity_guardrail_blocks_cross_entity_and_wrong_last4(self) -> None:
        create_workspace(
            "acme-plumbing",
            display_name="Acme Plumbing LLC",
            tax_year=2026,
            filing_status="single",
            data_dir=self.data_dir,
        )
        plumbing_chk = add_bank_account(
            "acme-plumbing",
            account_code="1010",
            institution="Chase",
            last4="4321",
            kind="checking",
            sign_convention="positive_inflow",
            data_dir=self.data_dir,
        )

        # 1. Sibling entity ("Acme HVAC LLC") PDF dropped into "Acme Plumbing LLC" workspace -> blocked before any DB write
        hvac_page = _FakePdfPage(
            text=(
                "JPMorgan Chase Bank, N.A.\n"
                "Acme HVAC LLC\n"
                "Account Number: XXXX-XXXX-4321\n"
                "Statement Period: 01/01/2026 - 01/31/2026\n"
                "Beginning Balance: $1,000.00\n"
                "Ending Balance: $900.00\n"
                "Electronic Withdrawals\n"
                "01/15 HVAC PARTS CO 100.00\n"
            )
        )
        with _mock_pdfplumber([hvac_page]):
            with self.assertRaises(PdfStatementIdentityMismatchError) as ctx_ent:
                import_bank_pdf(
                    "acme-plumbing",
                    plumbing_chk["id"],
                    b"%PDF-1.7\n%acme-hvac",
                    filename="acme_hvac_jan.pdf",
                    data_dir=self.data_dir,
                )
        self.assertEqual(ctx_ent.exception.details["extracted_account_holder"], "Acme HVAC LLC")
        self.assertEqual(ctx_ent.exception.details["extracted_account_last4"], "4321")
        self.assertEqual(
            [m["kind"] for m in ctx_ent.exception.details["mismatches"]],
            ["entity_name_mismatch"],
        )

        # Confirm zero DB mutation occurred on rejection
        con = open_workspace_ledger_ro("acme-plumbing", data_dir=self.data_dir)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM bank_txns").fetchone()[0], 0)
        finally:
            con.close()

        # 2. Wrong account last-4 (8888 instead of 4321) even for the right entity -> blocked
        wrong_acct_page = _FakePdfPage(
            text=(
                "JPMorgan Chase Bank, N.A.\n"
                "Acme Plumbing LLC\n"
                "Account ending in 8888\n"
                "Statement Period: 01/01/2026 - 01/31/2026\n"
                "Beginning Balance: $1,000.00\n"
                "Ending Balance: $900.00\n"
                "Electronic Withdrawals\n"
                "01/15 PIPE SUPPLY 100.00\n"
            )
        )
        with _mock_pdfplumber([wrong_acct_page]):
            with self.assertRaises(PdfStatementIdentityMismatchError) as ctx_l4:
                import_bank_pdf(
                    "acme-plumbing",
                    plumbing_chk["id"],
                    b"%PDF-1.7\n%wrong-l4",
                    filename="acme_plumbing_wrong_acct.pdf",
                    data_dir=self.data_dir,
                )
        self.assertEqual(
            [m["kind"] for m in ctx_l4.exception.details["mismatches"]],
            ["account_last4_mismatch"],
        )

        # 3. Matching entity + matching last-4 -> verified cleanly
        ok_page = _FakePdfPage(
            text=(
                "JPMorgan Chase Bank, N.A.\n"
                "Acme Plumbing Services LLC\n"
                "Account Number: 0000004321\n"
                "Statement Period: 01/01/2026 - 01/31/2026\n"
                "Beginning Balance: $1,000.00\n"
                "Ending Balance: $900.00\n"
                "Electronic Withdrawals\n"
                "01/15 FERGUSON PLUMBING 100.00\n"
            )
        )
        with _mock_pdfplumber([ok_page]):
            res_ok = import_bank_pdf(
                "acme-plumbing",
                plumbing_chk["id"],
                b"%PDF-1.7\n%acme-plumbing-ok",
                filename="acme_plumbing_jan.pdf",
                data_dir=self.data_dir,
            )
        self.assertEqual(res_ok["identity_check"], "verified")
        self.assertEqual(res_ok["identity_warnings"], [])
        self.assertEqual(res_ok["extracted_account_last4"], "4321")
        self.assertEqual(res_ok["extracted_account_holder"], "Acme Plumbing Services LLC")
        self.assertTrue(res_ok["reconciled_tie_out"])


if __name__ == "__main__":
    unittest.main()
