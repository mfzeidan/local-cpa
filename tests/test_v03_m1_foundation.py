"""Comprehensive unit tests for LocalCPA v0.3 Track M1 (Foundation)."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import local_cpa
from local_cpa import get_books_dir, get_firm_db_path
from local_cpa.ledger import (
    ACCOUNT_TYPES,
    SCHEDULE_C_ACCOUNTS,
    SCHEDULE_C_FUNDS,
    SCHEMA_VERSION,
    export_beancount,
    init_ledger,
    open_ledger,
    open_ledger_ro,
    post_entry,
    reverse_entry,
    trial_balance,
    verify_chain,
)
from local_cpa.schema_smb import (
    SMB_SCHEMA_VERSION,
    SMB_TABLES,
    ensure_smb_schema,
    get_active_period_lock,
    has_smb_schema,
    set_period_lock,
)
from local_cpa.tax_tables import (
    DE_MINIMIS_AFS_SAFE_HARBOR_CENTS,
    DE_MINIMIS_SAFE_HARBOR_CENTS,
    DEFAULT_SCHEDULE_C_TAX_MAP,
    K_1099_THRESHOLD,
    MEALS_DEDUCTIBILITY_BPS,
    NEC_1099_THRESHOLD_CENTS,
    SAFE_HARBOR_HIGH_AGI_CENTS,
    SAFE_HARBOR_PRIOR_TAX_BPS,
    SCHEDULE_C_LINES,
    SUPPORTED_TAX_YEARS,
    get_1099_k_threshold,
    get_1099_nec_threshold_cents,
    get_safe_harbor_prior_tax_bps,
)
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    get_workspace,
    list_bank_accounts,
    list_workspaces,
    open_firm_db,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
    store_source_document,
    validate_workspace_slug,
)


class TestTaxTablesAndPackagePaths(unittest.TestCase):
    def test_version_and_data_dir_helpers(self):
        self.assertEqual(local_cpa.__version__, "0.5.1")
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("LOCAL_CPA_HOME")
            os.environ["LOCAL_CPA_HOME"] = td
            try:
                self.assertEqual(get_books_dir(), Path(td) / "books")
                self.assertEqual(get_firm_db_path(), Path(td) / "firm" / "firm.sqlite")
            finally:
                if old is None:
                    os.environ.pop("LOCAL_CPA_HOME", None)
                else:
                    os.environ["LOCAL_CPA_HOME"] = old

    def test_tax_tables_2025_vs_2026_and_zero_floats(self):
        self.assertEqual(SUPPORTED_TAX_YEARS, (2025, 2026))
        # 1099-NEC: $600 (TY2025) vs $2,000 (TY2026 OBBBA)
        self.assertEqual(NEC_1099_THRESHOLD_CENTS[2025], 600_00)
        self.assertEqual(NEC_1099_THRESHOLD_CENTS[2026], 2000_00)
        self.assertEqual(get_1099_nec_threshold_cents(2025), 600_00)
        self.assertEqual(get_1099_nec_threshold_cents(2026), 2000_00)
        for bad_year in (2024, 2027, True, "2026", 2026.0):
            with self.assertRaises(ValueError):
                get_1099_nec_threshold_cents(bad_year)  # type: ignore[arg-type]

        # 1099-K: $20,000 and 200 txns restored by OBBBA
        self.assertEqual(K_1099_THRESHOLD[2025], (20000_00, 200))
        self.assertEqual(K_1099_THRESHOLD[2026], (20000_00, 200))
        self.assertEqual(get_1099_k_threshold(2026), (20000_00, 200))

        # De minimis, meals, and 1040-ES safe harbor
        self.assertEqual(DE_MINIMIS_SAFE_HARBOR_CENTS, 2500_00)
        self.assertEqual(DE_MINIMIS_AFS_SAFE_HARBOR_CENTS, 5000_00)
        self.assertEqual(MEALS_DEDUCTIBILITY_BPS, 5000)
        self.assertEqual(SAFE_HARBOR_PRIOR_TAX_BPS, {"standard": 10000, "high_agi": 11000})
        self.assertEqual(SAFE_HARBOR_HIGH_AGI_CENTS["single"], 150000_00)
        self.assertEqual(SAFE_HARBOR_HIGH_AGI_CENTS["mfs"], 75000_00)
        self.assertEqual(get_safe_harbor_prior_tax_bps(150000_00, "single"), 10000)
        self.assertEqual(get_safe_harbor_prior_tax_bps(150000_01, "single"), 11000)
        self.assertEqual(get_safe_harbor_prior_tax_bps(75000_00, "mfs"), 10000)
        self.assertEqual(get_safe_harbor_prior_tax_bps(75000_01, "mfs"), 11000)

        # Every threshold & bps value must be exact int (not float, not bool)
        for val in (
            *NEC_1099_THRESHOLD_CENTS.values(),
            DE_MINIMIS_SAFE_HARBOR_CENTS,
            DE_MINIMIS_AFS_SAFE_HARBOR_CENTS,
            MEALS_DEDUCTIBILITY_BPS,
            *SAFE_HARBOR_PRIOR_TAX_BPS.values(),
            *SAFE_HARBOR_HIGH_AGI_CENTS.values(),
        ):
            self.assertIs(type(val), int)

    def test_schedule_c_chart_and_tax_map_alignment(self):
        chart_codes = [code for code, *_ in SCHEDULE_C_ACCOUNTS]
        self.assertEqual(len(chart_codes), len(set(chart_codes)))
        self.assertEqual(set(chart_codes), set(DEFAULT_SCHEDULE_C_TAX_MAP.keys()))

        tracked_1099 = {
            code for code, cfg in DEFAULT_SCHEDULE_C_TAX_MAP.items() if cfg["track_1099"] == 1
        }
        self.assertEqual(tracked_1099, {"6110", "6170", "6201", "6202", "6210"})
        self.assertEqual(DEFAULT_SCHEDULE_C_TAX_MAP["6242"]["deductibility_bps"], 5000)
        self.assertEqual(DEFAULT_SCHEDULE_C_TAX_MAP["6990"]["deductibility_bps"], 0)
        for bs_code in ("1010", "1020", "1099", "2110", "2200", "2500", "3000", "3100", "3200", "3300"):
            self.assertEqual(DEFAULT_SCHEDULE_C_TAX_MAP[bs_code]["deductibility_bps"], 0)

        for code, cfg in DEFAULT_SCHEDULE_C_TAX_MAP.items():
            self.assertIn(cfg["tax_line"], SCHEDULE_C_LINES, f"Unknown tax_line for {code}")
            self.assertIs(type(cfg["deductibility_bps"]), int)
            self.assertIs(type(cfg["track_1099"]), int)

    def test_standalone_module_imports_zero_circular(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        for mod in (
            "local_cpa.tax_tables",
            "local_cpa.schema_smb",
            "local_cpa.ledger",
            "local_cpa.workspaces",
        ):
            proc = subprocess.run(
                [sys.executable, "-c", f"import {mod}"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"Standalone import {mod} failed: {proc.stderr}")


class TestScheduleCLedgerAndLegacyCompat(unittest.TestCase):
    def test_schedule_c_init_basis_contra_revenue_and_verify_chain(self):
        self.assertEqual(ACCOUNT_TYPES["CONTRA_REVENUE"], "DR")
        self.assertEqual(SCHEDULE_C_FUNDS[0], ("MAIN", "Schedule C Operating Entity", "commercial", "cash"))

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "sched_c.sqlite"
            res = init_ledger(db, template="schedule-c-cash")
            self.assertEqual(res["funds"], 1)
            self.assertEqual(res["accounts"], len(SCHEDULE_C_ACCOUNTS))
            self.assertEqual(res["schema_version"], SCHEMA_VERSION)

            con = open_ledger_ro(db)
            try:
                self.assertTrue(has_smb_schema(con))
                # Never create a 'documents' table (avoids RAG collision guard)
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("documents", tables)
                self.assertIn("source_documents", tables)
                self.assertTrue(set(SMB_TABLES).issubset(tables))

                fund = con.execute("SELECT * FROM funds WHERE code = 'MAIN'").fetchone()
                self.assertEqual(fund["basis"], "cash")
                self.assertEqual(fund["fund_type"], "commercial")

                tax_map_count = con.execute("SELECT COUNT(*) FROM account_tax_map").fetchone()[0]
                self.assertEqual(tax_map_count, len(SCHEDULE_C_ACCOUNTS))

                ext_ver = con.execute("SELECT value FROM ext_meta WHERE key = 'smb_schema_version'").fetchone()[0]
                self.assertEqual(ext_ver, SMB_SCHEMA_VERSION)
            finally:
                con.close()

            # Post revenue + contra-revenue refund + meals expense and verify chain + Beancount export
            post_entry(
                db,
                "2026-03-10",
                "MAIN",
                "Client invoice paid",
                [
                    {"account_code": "1010", "side": "DR", "amount": "2500.00"},
                    {"account_code": "4010", "side": "CR", "amount": "2500.00"},
                ],
                reference="INV-100",
            )
            post_entry(
                db,
                "2026-03-12",
                "MAIN",
                "Customer partial refund",
                [
                    {"account_code": "4020", "side": "DR", "amount": "150.00"},
                    {"account_code": "1010", "side": "CR", "amount": "150.00"},
                ],
                reference="REF-100",
            )
            chain = verify_chain(db)
            self.assertTrue(chain["valid"], chain)
            self.assertEqual(chain["entries_verified"], 2)

            bc = export_beancount(db, "MAIN")
            self.assertIn("Income:MAIN:4020-ReturnsAndAllowances", bc)

            # Confirm 'tax' basis is accepted and bogus basis is rejected
            wcon = open_ledger(db)
            try:
                wcon.execute("INSERT INTO funds(code, name, fund_type, basis) VALUES ('TAX', 'Tax Basis', 'commercial', 'tax')")
                with self.assertRaises(sqlite3.IntegrityError):
                    wcon.execute("INSERT INTO funds(code, name, fund_type, basis) VALUES ('BAD', 'Bad', 'commercial', 'bogus')")
            finally:
                wcon.close()

    def test_schedule_c_alias_template(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "alias.sqlite"
            res = init_ledger(db, template="schedule-c")
            self.assertEqual(res["accounts"], len(SCHEDULE_C_ACCOUNTS))
            con = open_ledger_ro(db)
            try:
                self.assertTrue(has_smb_schema(con))
            finally:
                con.close()

    def test_legacy_v02_db_readonly_compatibility(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "legacy_v02.sqlite"
            init_ledger(db, template="commercial")
            post_entry(
                db,
                "2026-01-15",
                "MAIN",
                "Legacy sale",
                [
                    {"account_code": "1000", "side": "DR", "amount": 500},
                    {"account_code": "4000", "side": "CR", "amount": 500},
                ],
            )
            con = open_ledger_ro(db)
            try:
                self.assertFalse(has_smb_schema(con))
                self.assertIsNone(get_active_period_lock(con))
            finally:
                con.close()
            self.assertTrue(verify_chain(db)["valid"])


class TestWorkspacesBankAccountsAndDocuments(unittest.TestCase):
    def test_slug_validation_and_traversal_rejection(self):
        for good in ("a", "acme-plumbing", "client_2026", "0-test-slug_9", "a" * 63):
            self.assertEqual(validate_workspace_slug(good), good)

        bad_slugs = [
            "",
            " ",
            "../escape",
            "..\\escape",
            "foo/bar",
            "foo\\bar",
            "/etc/passwd",
            "ACME",
            "acme corp",
            "-leading-dash",
            "_leading_under",
            "acme.llc",
            "a" * 64,
            "firm",
            "all",
            "default",
            "admin",
            "api",
        ]
        for bad in bad_slugs:
            with self.assertRaises(ValueError, msg=f"Slug should be rejected: {bad!r}"):
                validate_workspace_slug(bad)
            with self.assertRaises(ValueError):
                resolve_workspace_paths(bad)

        with self.assertRaises(ValueError):
            validate_workspace_slug(123)  # type: ignore[arg-type]

    def test_workspace_lifecycle_firm_db_and_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            ws = create_workspace(
                "acme-plumbing",
                "Acme Plumbing LLC",
                template="schedule-c-cash",
                tax_year=2026,
                filing_status="mfj",
                industry="Plumbing & HVAC Contractor",
                ein_last4="4821",
                data_dir=data_dir,
            )
            self.assertEqual(ws["slug"], "acme-plumbing")
            self.assertEqual(ws["accounts"], len(SCHEDULE_C_ACCOUNTS))
            self.assertTrue(Path(ws["books_db"]).is_file())
            self.assertTrue(Path(ws["documents_dir"]).is_dir())
            self.assertTrue(Path(ws["exports_dir"]).is_dir())

            firm_path = data_dir / "firm" / "firm.sqlite"
            self.assertTrue(firm_path.is_file())
            if os.name == "posix":
                self.assertEqual(os.stat(firm_path).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(ws["books_db"]).st_mode & 0o777, 0o600)

            # Verify firm_rules table exists and works
            fcon = open_firm_db(firm_path)
            try:
                tables = {r[0] for r in fcon.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertTrue({"firm_meta", "workspaces_registry", "firm_rules"}.issubset(tables))
            finally:
                fcon.close()

            # Duplicate workspace rejected
            with self.assertRaises(ValueError):
                create_workspace("acme-plumbing", "Duplicate", data_dir=data_dir)

            # Full EIN rejected (privacy guardrail)
            with self.assertRaises(ValueError):
                create_workspace("bad-ein", "Bad EIN", ein_last4="12-3456789", data_dir=data_dir)

            all_ws = list_workspaces(data_dir=data_dir)
            self.assertEqual(len(all_ws), 1)
            self.assertEqual(all_ws[0]["slug"], "acme-plumbing")
            self.assertTrue(all_ws[0]["exists"])

            got = get_workspace("acme-plumbing", data_dir=data_dir)
            self.assertEqual(got["display_name"], "Acme Plumbing LLC")
            self.assertEqual(got["filing_status"], "mfj")
            self.assertEqual(got["ein_last4"], "4821")

            with self.assertRaises(FileNotFoundError):
                get_workspace("missing-client", data_dir=data_dir)

            # Verify tax_profile seeded in books.sqlite
            con = open_workspace_ledger_ro("acme-plumbing", data_dir=data_dir)
            try:
                tp = con.execute("SELECT * FROM tax_profile WHERE tax_year = 2026").fetchone()
                self.assertEqual(tp["entity_type"], "schedule_c")
                self.assertEqual(tp["filing_status"], "mfj")
                self.assertEqual(tp["accounting_basis"], "cash")
            finally:
                con.close()

    def test_opening_balance_jes_checking_credit_card_and_atomicity(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            ws = create_workspace("maple-design", "Maple Design Studio", data_dir=data_dir)
            db = Path(ws["books_db"])

            # 1. Checking account (ASSET) with positive opening balance $10,000.00 -> DR 1010 / CR 3000
            chk = add_bank_account(
                "maple-design",
                account_code="1010",
                institution="Chase",
                last4="1234",
                kind="checking",
                opening_balance_cents=10000_00,
                opening_date="2026-01-01",
                data_dir=data_dir,
            )
            self.assertIsNotNone(chk["opening_entry"])

            # 2. Credit Card (LIABILITY) with positive opening balance $2,450.75 owed -> DR 3000 / CR 2110
            cc = add_bank_account(
                "maple-design",
                account_code="2110",
                institution="Amex",
                last4="9876",
                kind="credit_card",
                sign_convention="positive_outflow",
                opening_balance_cents=2450_75,
                opening_date="2026-01-01",
                data_dir=data_dir,
            )
            self.assertIsNotNone(cc["opening_entry"])

            # 3. Custom savings account (1030, auto-created as ASSET) with negative overdraft -$150.00 -> DR 3000 / CR 1030
            sav = add_bank_account(
                "maple-design",
                account_code="1030",
                account_name="High-Yield Business Savings",
                institution="Mercury",
                last4="5555",
                kind="savings",
                opening_balance_cents=-150_00,
                opening_date="2026-01-01",
                data_dir=data_dir,
            )
            self.assertIsNotNone(sav["opening_entry"])

            # 4. Second credit card (2120, auto-created as LIABILITY) with negative (credit) balance -$100.00 -> DR 2120 / CR 3000
            add_bank_account(
                "maple-design",
                account_code="2120",
                institution="Capital One",
                last4="4444",
                kind="credit_card",
                opening_balance_cents=-100_00,
                opening_date="2026-01-01",
                data_dir=data_dir,
            )

            # Verify exact trial balance sides!
            tb = trial_balance(db, fund_code="MAIN")
            self.assertTrue(tb["balanced"])
            by_code = {a["account_code"]: a for a in tb["accounts"]}
            # Checking: DR $10,000.00
            self.assertEqual(by_code["1010"]["debit_balance"], 10000.00)
            self.assertEqual(by_code["1010"]["credit_balance"], 0.0)
            # Credit Card 2110: CR $2,450.75
            self.assertEqual(by_code["2110"]["credit_balance"], 2450.75)
            self.assertEqual(by_code["2110"]["debit_balance"], 0.0)
            # Overdraft Savings 1030: CR $150.00
            self.assertEqual(by_code["1030"]["credit_balance"], 150.00)
            # Credit-balance card 2120: DR $100.00
            self.assertEqual(by_code["2120"]["debit_balance"], 100.00)
            # Net 3000 Equity = CR (10000 + 100 - 2450.75 - 150) = CR $7,499.25
            self.assertEqual(by_code["3000"]["credit_balance"], 7499.25)

            chain = verify_chain(db)
            self.assertTrue(chain["valid"], chain)
            self.assertEqual(chain["entries_verified"], 4)

            banks = list_bank_accounts("maple-design", data_dir=data_dir)
            self.assertEqual([b["account_code"] for b in banks], ["1010", "1030", "2110", "2120"])

            # Incompatible kind vs existing GL account type rejected
            with self.assertRaises(ValueError):
                add_bank_account(
                    "maple-design",
                    account_code="1020",
                    kind="credit_card",
                    data_dir=data_dir,
                )

            # Atomicity: hard lock on 2026-01-01 blocks opening JE and rolls back bank_accounts & accounts insert
            set_period_lock(db, "hard_lock", "2026-01-01", "Lock Jan 1")
            with self.assertRaises(sqlite3.IntegrityError):
                add_bank_account(
                    "maple-design",
                    account_code="1040",
                    kind="checking",
                    opening_balance_cents=500_00,
                    opening_date="2026-01-01",
                    data_dir=data_dir,
                )
            banks_after = list_bank_accounts("maple-design", data_dir=data_dir)
            self.assertNotIn("1040", [b["account_code"] for b in banks_after])

    def test_source_document_deduplication_permissions_and_append_only(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            create_workspace("oak-bakery", "Oak Bakery", data_dir=data_dir)

            payload = b"Date,Description,Amount\n2026-01-05,FLOUR CO,-125.50\n"
            d1 = store_source_document(
                "oak-bakery",
                payload,
                "../../Jan 2026 Statement.csv",
                mime_type="text/csv",
                data_dir=data_dir,
            )
            self.assertFalse(d1["deduplicated"])
            self.assertEqual(d1["byte_size"], len(payload))
            self.assertTrue(Path(d1["abs_path"]).is_file())
            self.assertNotIn("..", d1["rel_path"])
            if os.name == "posix":
                self.assertEqual(os.stat(d1["abs_path"]).st_mode & 0o777, 0o600)

            # Identical bytes -> deduplicated, same id, no second row
            d2 = store_source_document(
                "oak-bakery",
                payload,
                "duplicate_name.csv",
                mime_type="text/csv",
                data_dir=data_dir,
            )
            self.assertTrue(d2["deduplicated"])
            self.assertEqual(d2["id"], d1["id"])
            self.assertEqual(d2["sha256"], d1["sha256"])

            con = open_workspace_ledger("oak-bakery", data_dir=data_dir)
            try:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0], 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE source_documents SET filename = 'tampered.csv' WHERE id = ?", (d1["id"],))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM source_documents WHERE id = ?", (d1["id"],))
            finally:
                con.close()


class TestSidecarTriggersAndPeriodLocks(unittest.TestCase):
    def test_txn_review_freeze_and_reopen_after_reverse_entry(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            ws = create_workspace("river-consulting", "River Consulting", data_dir=data_dir)
            db = Path(ws["books_db"])
            bank = add_bank_account(
                "river-consulting",
                account_code="1010",
                institution="Bank of America",
                last4="2222",
                kind="checking",
                data_dir=data_dir,
            )
            doc = store_source_document(
                "river-consulting",
                b"Date,Description,Amount\n2026-02-01,ADOBE,-54.99\n",
                "feb.csv",
                data_dir=data_dir,
            )

            con = open_workspace_ledger("river-consulting", data_dir=data_dir)
            try:
                # Seed import_batch, bank_txn, and txn_review
                cur_b = con.execute(
                    """
                    INSERT INTO import_batches(
                        bank_account_id, source_document_id, period_start, period_end,
                        opening_cents, closing_cents, computed_closing_cents, variance_cents,
                        reconciled_tie_out, row_count, created_at
                    ) VALUES (?, ?, '2026-02-01', '2026-02-28', 100000, 94501, 94501, 0, 1, 1, '2026-03-01T00:00:00Z')
                    """,
                    (bank["id"], doc["id"]),
                )
                batch_id = cur_b.lastrowid

                # bank_accounts: institution/column_map_json update allowed, but account_code/kind/DELETE blocked!
                con.execute(
                    "UPDATE bank_accounts SET institution = 'BofA', column_map_json = '{\"date\":\"Date\"}' WHERE id = ?",
                    (bank["id"],),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE bank_accounts SET account_code = '1020' WHERE id = ?", (bank["id"],))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE bank_accounts SET kind = 'savings' WHERE id = ?", (bank["id"],))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM bank_accounts WHERE id = ?", (bank["id"],))

                # import_batches is append-only
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE import_batches SET row_count = 99 WHERE id = ?", (batch_id,))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM import_batches WHERE id = ?", (batch_id,))

                cur_t = con.execute(
                    """
                    INSERT INTO bank_txns(
                        batch_id, bank_account_id, row_num, txn_date, raw_description,
                        norm_payee, signed_cents, duplicate_ordinal, within_batch_repeat,
                        fingerprint, created_at
                    ) VALUES (?, ?, 1, '2026-02-01', 'ADOBE *CREATIVE CLOUD', 'ADOBE', -5499, 1, 0, 'fp-001', '2026-03-01T00:00:00Z')
                    """,
                    (batch_id, bank["id"]),
                )
                txn_id = cur_t.lastrowid

                # bank_txns is append-only
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE bank_txns SET signed_cents = 0 WHERE id = ?", (txn_id,))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM bank_txns WHERE id = ?", (txn_id,))

                con.execute(
                    """
                    INSERT INTO txn_review(
                        bank_txn_id, status, target_account_code, suggestion_source, updated_at
                    ) VALUES (?, 'needs_review', '6271', 'merchant_pack', '2026-03-01T00:00:00Z')
                    """,
                    (txn_id,),
                )
                # Mutable while needs_review -> ready
                con.execute(
                    "UPDATE txn_review SET status = 'ready', updated_at = '2026-03-01T00:01:00Z' WHERE bank_txn_id = ?",
                    (txn_id,),
                )
                # DELETE always blocked on txn_review
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM txn_review WHERE bank_txn_id = ?", (txn_id,))
            finally:
                con.close()

            # Post JE and mark txn_review as posted
            je = post_entry(
                db,
                "2026-02-01",
                "MAIN",
                "Adobe Creative Cloud",
                [
                    {"account_code": "6271", "side": "DR", "amount": "54.99"},
                    {"account_code": "1010", "side": "CR", "amount": "54.99"},
                ],
                reference="TXN:fp-001",
            )
            con = open_workspace_ledger("river-consulting", data_dir=data_dir)
            try:
                con.execute(
                    "UPDATE txn_review SET status = 'posted', posted_entry_id = ?, updated_at = '2026-03-01T00:02:00Z' WHERE bank_txn_id = ?",
                    (je["entry_id"], txn_id),
                )
                # Frozen once posted!
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "UPDATE txn_review SET target_account_code = '6180' WHERE bank_txn_id = ?",
                        (txn_id,),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "UPDATE txn_review SET status = 'needs_review', posted_entry_id = NULL WHERE bank_txn_id = ?",
                        (txn_id,),
                    )
            finally:
                con.close()

            # Reverse the posted journal entry -> txn_review can now be reopened cleanly!
            reverse_entry(db, je["entry_id"], "2026-02-02", "Wrong category")

            con = open_workspace_ledger("river-consulting", data_dir=data_dir)
            try:
                con.execute(
                    "UPDATE txn_review SET status = 'needs_review', target_account_code = '6180', posted_entry_id = NULL, updated_at = '2026-03-01T00:03:00Z' WHERE bank_txn_id = ?",
                    (txn_id,),
                )
                row = con.execute("SELECT status, target_account_code, posted_entry_id FROM txn_review WHERE bank_txn_id = ?", (txn_id,)).fetchone()
                self.assertEqual(row["status"], "needs_review")
                self.assertEqual(row["target_account_code"], "6180")
                self.assertIsNone(row["posted_entry_id"])
            finally:
                con.close()

            self.assertTrue(verify_chain(db)["valid"])

    def test_recon_statements_freeze_when_reconciled(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            create_workspace("pine-law", "Pine Law Office", data_dir=data_dir)
            bank = add_bank_account("pine-law", account_code="1010", kind="checking", data_dir=data_dir)

            con = open_workspace_ledger("pine-law", data_dir=data_dir)
            try:
                cur = con.execute(
                    """
                    INSERT INTO recon_statements(
                        bank_account_id, period_start, period_end,
                        opening_cents, closing_cents, gl_closing_cents, variance_cents, status
                    ) VALUES (?, '2026-01-01', '2026-01-31', 0, 50000, 50000, 0, 'draft')
                    """,
                    (bank["id"],),
                )
                rid = cur.lastrowid
                # Draft can be updated and finalized to reconciled
                con.execute(
                    "UPDATE recon_statements SET status = 'reconciled', head_hash = 'GENESIS', reconciled_by = 'cpa', reconciled_at = '2026-02-01T00:00:00Z' WHERE id = ?",
                    (rid,),
                )
                # Once reconciled, both UPDATE and DELETE are blocked!
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE recon_statements SET note = 'sneaky edit' WHERE id = ?", (rid,))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM recon_statements WHERE id = ?", (rid,))
            finally:
                con.close()

    def test_period_locks_soft_hard_and_reopen_transitions(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "locks.sqlite"
            init_ledger(db, template="schedule-c-cash")

            def _post(date_str: str, amt: int):
                return post_entry(
                    db,
                    date_str,
                    "MAIN",
                    f"Sale on {date_str}",
                    [
                        {"account_code": "1010", "side": "DR", "amount": amt},
                        {"account_code": "4010", "side": "CR", "amount": amt},
                    ],
                )

            _post("2025-11-15", 1000)

            # 1. soft_lock does NOT block posting
            soft = set_period_lock(db, "soft_lock", "2025-12-31", "Preliminary close", actor="staff1")
            self.assertEqual(soft["event_type"], "soft_lock")
            self.assertEqual(len(soft["tb_digest"]), 64)
            self.assertEqual(soft["head_hash"], verify_chain(db)["head_hash"])
            _post("2025-12-31", 500)

            # 2. hard_lock blocks posting on or before 2025-12-31, allows 2026-01-01
            hard = set_period_lock(db, "hard_lock", "2025-12-31", "2025 Tax Return Filed", actor="partner")
            self.assertEqual(hard["event_type"], "hard_lock")
            self.assertNotEqual(hard["tb_digest"], soft["tb_digest"])  # TB changed after $500 entry

            with self.assertRaises(sqlite3.IntegrityError):
                _post("2025-12-31", 100)
            with self.assertRaises(sqlite3.IntegrityError):
                _post("2025-06-01", 100)

            # Next day (2026-01-01) is allowed!
            _post("2026-01-01", 200)

            # period_locks is append-only (cannot tamper or delete active lock!)
            con = open_ledger(db)
            try:
                active = get_active_period_lock(con)
                self.assertEqual(active["event_type"], "hard_lock")
                self.assertEqual(active["lock_through_date"], "2025-12-31")
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE period_locks SET event_type = 'reopen' WHERE id = ?", (hard["id"],))
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("DELETE FROM period_locks WHERE id = ?", (hard["id"],))
            finally:
                con.close()

            # 3. reopen lifts hard lock cleanly so 2025 adjusting JE can be posted
            reopened = set_period_lock(db, "reopen", "2025-12-31", "Amended 1040-X adjustment", actor="partner")
            self.assertEqual(reopened["event_type"], "reopen")
            _post("2025-12-31", 75)

            self.assertTrue(verify_chain(db)["valid"])
            self.assertEqual(verify_chain(db)["entries_verified"], 4)


if __name__ == "__main__":
    unittest.main()
