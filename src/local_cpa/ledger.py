"""
LocalCPA Tamper-Evident Append-Only SQLite Double-Entry Ledger (Schema v2).
- Exact integer-cent arithmetic (zero floating-point drift)
- Concurrency-safe writes (`BEGIN IMMEDIATE` + `busy_timeout=10000` + `UNIQUE(prev_hash)`)
- Schema version & HMAC key binding (`ledger_meta`):
    * Preserves read/verify compatibility with legacy v1 ledgers (refuses mixed v1/v2 writes)
    * Binds `chain_mode` (`sha256` vs `hmac-sha256`) and `key_fingerprint` so keyed/unkeyed writes can never be mixed
- `PRAGMA recursive_triggers = ON` + `BEFORE UPDATE`/`BEFORE DELETE` triggers on journal_entries, journal_lines,
  used accounts, used funds, and locked ledger_meta (on LocalCPA connections)
- v2 hash covers prev_hash, entry_date, fund metadata (fund_type, basis), description, reference, reverses_entry_id,
  created_at, and every line + its account metadata (acct_type, normal_side, gasb34_class)
- Strict ISO-8601 `YYYY-MM-DD` date validation (rejects ISO week dates like `2026-W01-1` and invalid dates)
- Atomic GASB budgetary/encumbrance lifecycle (tracks reversals on cancelled POs; rejects over-liquidation)
- Single-use reversals (prevents double-reversing an entry or reversing a reversal)
- Strictly read-only SQLite connections (`mode=ro`) for queries/verifications; `0o600` permissions on new ledgers
- Formula-safe CSV, Git-diffable Beancount, and Markdown Trial Balance workpaper exports
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import get_default_ledger_path

SCHEMA_VERSION = "2"

ACCOUNT_TYPES = {
    "ASSET": "DR",
    "CONTRA_ASSET": "CR",
    "DEFERRED_OUTFLOW": "DR",
    "LIABILITY": "CR",
    "CONTRA_LIABILITY": "DR",
    "DEFERRED_INFLOW": "CR",
    "EQUITY": "CR",
    "FUND_BALANCE": "CR",
    "REVENUE": "CR",
    "CONTRA_REVENUE": "DR",
    "OFS": "CR",
    "EXPENSE": "DR",
    "EXPENDITURE": "DR",
    "OFU": "DR",
    "BUDGET_DR": "DR",
    "BUDGET_CR": "CR",
}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA recursive_triggers = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS ledger_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funds (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    fund_type TEXT NOT NULL CHECK (fund_type IN ('governmental', 'proprietary', 'fiduciary', 'commercial')),
    basis TEXT NOT NULL CHECK (basis IN ('cash', 'tax', 'modified_accrual', 'full_accrual'))
);

CREATE TABLE IF NOT EXISTS accounts (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    acct_type TEXT NOT NULL,
    normal_side TEXT NOT NULL CHECK (normal_side IN ('DR', 'CR')),
    gasb34_class TEXT NOT NULL DEFAULT 'operating'
);

CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date TEXT NOT NULL,
    fund_code TEXT NOT NULL REFERENCES funds(code),
    description TEXT NOT NULL,
    reference TEXT NOT NULL DEFAULT '',
    reverses_entry_id INTEGER REFERENCES journal_entries(id),
    prev_hash TEXT NOT NULL UNIQUE,
    entry_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_je_prev_hash
ON journal_entries(prev_hash);

CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_reversal
ON journal_entries(reverses_entry_id)
WHERE reverses_entry_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS journal_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
    account_code TEXT NOT NULL REFERENCES accounts(code),
    debit_cents INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0),
    credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
    memo TEXT NOT NULL DEFAULT '',
    CHECK ((debit_cents > 0 AND credit_cents = 0) OR (credit_cents > 0 AND debit_cents = 0))
);

CREATE TRIGGER IF NOT EXISTS prevent_je_update
BEFORE UPDATE ON journal_entries
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: journal_entries is append-only; post a reversing entry instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_je_delete
BEFORE DELETE ON journal_entries
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: journal_entries is append-only; post a reversing entry instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_jl_update
BEFORE UPDATE ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: journal_lines is append-only; post a reversing entry instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_jl_delete
BEFORE DELETE ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: journal_lines is append-only; post a reversing entry instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_used_account_update
BEFORE UPDATE ON accounts
WHEN EXISTS (SELECT 1 FROM journal_lines WHERE account_code = OLD.code)
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: cannot modify an account that already has posted journal lines.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_used_account_delete
BEFORE DELETE ON accounts
WHEN EXISTS (SELECT 1 FROM journal_lines WHERE account_code = OLD.code)
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: cannot delete an account that already has posted journal lines.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_used_fund_update
BEFORE UPDATE ON funds
WHEN EXISTS (SELECT 1 FROM journal_entries WHERE fund_code = OLD.code)
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: cannot modify a fund that already has posted journal entries.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_used_fund_delete
BEFORE DELETE ON funds
WHEN EXISTS (SELECT 1 FROM journal_entries WHERE fund_code = OLD.code)
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: cannot delete a fund that already has posted journal entries.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_meta_update_nonempty
BEFORE UPDATE ON ledger_meta
WHEN EXISTS (SELECT 1 FROM journal_entries)
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: cannot modify ledger_meta once entries have been posted.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_meta_delete_nonempty
BEFORE DELETE ON ledger_meta
WHEN EXISTS (SELECT 1 FROM journal_entries)
BEGIN
    SELECT RAISE(ABORT, 'NoCRUD violation: cannot delete ledger_meta once entries have been posted.');
END;
"""

COMMERCIAL_FUNDS = [("MAIN", "General Operating Entity", "commercial", "full_accrual")]
COMMERCIAL_ACCOUNTS = [
    ("1000", "Cash", "ASSET", "operating"),
    ("1100", "Accounts Receivable", "ASSET", "operating"),
    ("1105", "Allowance for Credit Losses", "CONTRA_ASSET", "operating"),
    ("1200", "Inventory", "ASSET", "operating"),
    ("1300", "Prepaid Expenses", "ASSET", "operating"),
    ("1500", "Property, Plant & Equipment", "ASSET", "capital_asset"),
    ("1505", "Accumulated Depreciation", "CONTRA_ASSET", "capital_asset"),
    ("1600", "Right-of-Use Lease Asset", "ASSET", "capital_asset"),
    ("1650", "Deferred Tax Asset", "ASSET", "operating"),
    ("1700", "Goodwill", "ASSET", "capital_asset"),
    ("2000", "Accounts Payable", "LIABILITY", "operating"),
    ("2100", "Deferred Revenue", "LIABILITY", "operating"),
    ("2200", "Income Taxes Payable", "LIABILITY", "operating"),
    ("2400", "Lease Liability", "LIABILITY", "long_term_debt"),
    ("2500", "Bonds Payable", "LIABILITY", "long_term_debt"),
    ("2505", "Discount on Bonds Payable", "CONTRA_LIABILITY", "long_term_debt"),
    ("2650", "Deferred Tax Liability", "LIABILITY", "operating"),
    ("3000", "Retained Earnings", "EQUITY", "equity"),
    ("4000", "Operating Revenue", "REVENUE", "operating"),
    ("5000", "Cost of Goods Sold", "EXPENSE", "operating"),
    ("5100", "Operating Expenses", "EXPENSE", "operating"),
    ("5200", "Depreciation Expense", "EXPENSE", "depreciation"),
    ("5300", "Interest Expense", "EXPENSE", "operating"),
    ("5400", "Credit Loss Expense", "EXPENSE", "operating"),
    ("5500", "Bank Service Fee Expense", "EXPENSE", "operating"),
    ("5600", "Income Tax Expense", "EXPENSE", "operating"),
]

GASB_FUNDS = [
    ("GF", "General Fund", "governmental", "modified_accrual"),
    ("SRF", "Special Revenue Fund", "governmental", "modified_accrual"),
    ("CPF", "Capital Projects Fund", "governmental", "modified_accrual"),
    ("DSF", "Debt Service Fund", "governmental", "modified_accrual"),
    ("EF", "Water & Sewer Enterprise Fund", "proprietary", "full_accrual"),
]
GASB_ACCOUNTS = [
    ("1010", "Cash and Cash Equivalents", "ASSET", "operating"),
    ("1110", "Taxes Receivable", "ASSET", "operating"),
    ("1115", "Allowance for Uncollectible Taxes", "CONTRA_ASSET", "operating"),
    ("1210", "Due from Other Governments", "ASSET", "operating"),
    ("1510", "Subscription Asset (GASB 96)", "ASSET", "capital_asset"),
    ("1520", "Right-of-Use Lease Asset (GASB 87)", "ASSET", "capital_asset"),
    ("1800", "Deferred Outflows - Pension (GASB 68)", "DEFERRED_OUTFLOW", "pension"),
    ("2010", "Accounts Payable", "LIABILITY", "operating"),
    ("2410", "Subscription Liability (GASB 96)", "LIABILITY", "long_term_debt"),
    ("2420", "Lease Liability (GASB 87)", "LIABILITY", "long_term_debt"),
    ("2600", "Deferred Inflows - Unavailable Tax Revenue", "DEFERRED_INFLOW", "unavailable_revenue"),
    ("3010", "Unassigned Fund Balance", "FUND_BALANCE", "equity"),
    ("3020", "Net Position", "FUND_BALANCE", "equity"),
    ("4010", "Property Tax Revenue", "REVENUE", "operating"),
    ("4020", "Intergovernmental State & Federal Aid", "REVENUE", "operating"),
    ("4030", "Charges for Services", "REVENUE", "operating"),
    ("4900", "Other Financing Sources - Bond Proceeds", "OFS", "bond_proceeds"),
    ("5010", "General Government Expenditures", "EXPENDITURE", "operating"),
    ("5020", "Public Works & Infrastructure Expenditures", "EXPENDITURE", "operating"),
    ("5030", "IT Project & Training Expenditures", "EXPENDITURE", "operating"),
    ("5040", "Bank Service Fee Expenditures", "EXPENDITURE", "operating"),
    ("5800", "Capital Outlay Expenditures", "EXPENDITURE", "capital_outlay"),
    ("5910", "Debt Service - Principal", "EXPENDITURE", "debt_principal"),
    ("5920", "Debt Service - Interest", "EXPENDITURE", "operating"),
    ("6010", "Estimated Revenues", "BUDGET_DR", "budgetary"),
    ("6020", "Appropriations", "BUDGET_CR", "budgetary"),
    ("6030", "Budgetary Fund Balance", "BUDGET_CR", "budgetary"),
    ("6110", "Encumbrances", "BUDGET_DR", "encumbrance"),
    ("6120", "Budgetary Fund Balance - Reserved for Encumbrances", "BUDGET_CR", "encumbrance"),
]

SCHEDULE_C_FUNDS = [("MAIN", "Schedule C Operating Entity", "commercial", "cash")]
SCHEDULE_C_ACCOUNTS = [
    # Assets & Liabilities
    ("1010", "Operating Checking", "ASSET", "operating"),
    ("1020", "Business Savings", "ASSET", "operating"),
    ("1099", "Transfers Clearing", "ASSET", "operating"),
    ("1500", "Machinery & Equipment", "ASSET", "capital_asset"),
    ("1510", "Accumulated Depreciation", "CONTRA_ASSET", "capital_asset"),
    ("2110", "Business Credit Card", "LIABILITY", "operating"),
    ("2200", "Payroll Liabilities", "LIABILITY", "operating"),
    ("2500", "Loans Payable", "LIABILITY", "long_term_debt"),
    # Equity (normal_side CR so debits cleanly reduce equity)
    ("3000", "Opening Balance Equity", "EQUITY", "equity"),
    ("3100", "Owner Contributions", "EQUITY", "equity"),
    ("3200", "Owner Draws & Personal", "EQUITY", "equity"),
    ("3300", "Owner Estimated Taxes Paid", "EQUITY", "equity"),
    # Income (Schedule C Part I)
    ("4010", "Gross Receipts or Sales", "REVENUE", "operating"),
    ("4020", "Returns and Allowances", "CONTRA_REVENUE", "operating"),
    ("4090", "Other Business Income", "REVENUE", "operating"),
    # Cost of Goods Sold (Schedule C Part III)
    ("5010", "Cost of Goods Purchased", "EXPENSE", "operating"),
    ("5020", "Materials and Supplies - COGS", "EXPENSE", "operating"),
    # Schedule C Part II & Part V Expenses
    ("6080", "Advertising", "EXPENSE", "operating"),
    ("6090", "Car & Truck Expenses", "EXPENSE", "operating"),
    ("6100", "Commissions & Fees", "EXPENSE", "operating"),
    ("6110", "Contract Labor", "EXPENSE", "operating"),
    ("6130", "Depreciation", "EXPENSE", "depreciation"),
    ("6140", "Employee Benefit Programs", "EXPENSE", "operating"),
    ("6150", "Business Insurance", "EXPENSE", "operating"),
    ("6161", "Mortgage Interest", "EXPENSE", "operating"),
    ("6162", "Other Business Interest", "EXPENSE", "operating"),
    ("6170", "Legal & Professional Services", "EXPENSE", "operating"),
    ("6180", "Office Expense", "EXPENSE", "operating"),
    ("6201", "Equipment & Vehicle Rent", "EXPENSE", "operating"),
    ("6202", "Office & Property Rent", "EXPENSE", "operating"),
    ("6210", "Repairs & Maintenance", "EXPENSE", "operating"),
    ("6220", "Supplies", "EXPENSE", "operating"),
    ("6230", "Taxes & Licenses", "EXPENSE", "operating"),
    ("6241", "Travel", "EXPENSE", "operating"),
    ("6242", "Business Meals - 50% Limit", "EXPENSE", "operating"),
    ("6250", "Utilities", "EXPENSE", "operating"),
    ("6260", "Wages", "EXPENSE", "operating"),
    ("6271", "Software & Cloud Subscriptions", "EXPENSE", "operating"),
    ("6272", "Merchant & Bank Processing Fees", "EXPENSE", "operating"),
    ("6273", "Postage & Shipping", "EXPENSE", "operating"),
    ("6274", "Dues & Continuing Education", "EXPENSE", "operating"),
    ("6990", "Nondeductible Penalties & Fines", "EXPENSE", "operating"),
]

S_CORP_1120S_FUNDS = [("MAIN", "S-Corporation Operating Entity (Form 1120-S)", "commercial", "cash")]
S_CORP_1120S_ACCOUNTS = [
    # Assets & Liabilities
    ("1010", "Operating Checking", "ASSET", "operating"),
    ("1020", "Business Savings", "ASSET", "operating"),
    ("1099", "Transfers Clearing", "ASSET", "operating"),
    ("1500", "Machinery & Equipment", "ASSET", "capital_asset"),
    ("1510", "Accumulated Depreciation", "CONTRA_ASSET", "capital_asset"),
    ("2110", "Business Credit Card", "LIABILITY", "operating"),
    ("2200", "Payroll Liabilities", "LIABILITY", "operating"),
    ("2500", "Loans Payable", "LIABILITY", "long_term_debt"),
    ("2600", "Loans From Shareholders", "LIABILITY", "long_term_debt"),
    # Equity (S-Corp Capital, AAA & Distributions)
    ("3000", "Common Stock & Paid-In Capital", "EQUITY", "equity"),
    ("3100", "Retained Earnings / AAA", "EQUITY", "equity"),
    ("3200", "Shareholder Distributions", "EQUITY", "equity"),
    ("3300", "Shareholder Capital Contributions", "EQUITY", "equity"),
    # Income (Form 1120-S Lines 1a-5)
    ("4010", "Gross Receipts or Sales", "REVENUE", "operating"),
    ("4020", "Returns and Allowances", "CONTRA_REVENUE", "operating"),
    ("4090", "Other Income", "REVENUE", "operating"),
    # Cost of Goods Sold (Form 1125-A / Line 2)
    ("5010", "Cost of Goods Purchased", "EXPENSE", "operating"),
    ("5020", "Materials and Supplies - COGS", "EXPENSE", "operating"),
    # Deductions (Form 1120-S Lines 7-19)
    ("6070", "Compensation of Officers", "EXPENSE", "operating"),
    ("6080", "Salaries and Wages (Non-Officer)", "EXPENSE", "operating"),
    ("6090", "Repairs and Maintenance", "EXPENSE", "operating"),
    ("6100", "Bad Debts", "EXPENSE", "operating"),
    ("6110", "Rents", "EXPENSE", "operating"),
    ("6120", "Taxes and Licenses", "EXPENSE", "operating"),
    ("6130", "Interest Expense", "EXPENSE", "operating"),
    ("6140", "Depreciation", "EXPENSE", "depreciation"),
    ("6150", "Depletion", "EXPENSE", "operating"),
    ("6160", "Advertising", "EXPENSE", "operating"),
    ("6170", "Pension, Profit-Sharing & Retirement Plans", "EXPENSE", "operating"),
    ("6180", "Employee Benefit Programs", "EXPENSE", "operating"),
    ("6191", "Contract Labor / Outside Services", "EXPENSE", "operating"),
    ("6192", "Legal & Professional Services", "EXPENSE", "operating"),
    ("6193", "Business Insurance", "EXPENSE", "operating"),
    ("6194", "Office Expense & Supplies", "EXPENSE", "operating"),
    ("6195", "Utilities & Telephone", "EXPENSE", "operating"),
    ("6196", "Travel", "EXPENSE", "operating"),
    ("6197", "Business Meals - 50% Limit", "EXPENSE", "operating"),
    ("6198", "Software & Cloud Subscriptions", "EXPENSE", "operating"),
    ("6199", "Merchant & Bank Processing Fees", "EXPENSE", "operating"),
    ("6990", "Nondeductible Penalties & Fines", "EXPENSE", "operating"),
]

PARTNERSHIP_1065_FUNDS = [("MAIN", "Partnership Operating Entity (Form 1065)", "commercial", "cash")]
PARTNERSHIP_1065_ACCOUNTS = [
    # Assets & Liabilities
    ("1010", "Operating Checking", "ASSET", "operating"),
    ("1020", "Business Savings", "ASSET", "operating"),
    ("1099", "Transfers Clearing", "ASSET", "operating"),
    ("1500", "Machinery & Equipment", "ASSET", "capital_asset"),
    ("1510", "Accumulated Depreciation", "CONTRA_ASSET", "capital_asset"),
    ("2110", "Business Credit Card", "LIABILITY", "operating"),
    ("2200", "Payroll Liabilities", "LIABILITY", "operating"),
    ("2500", "Loans Payable", "LIABILITY", "long_term_debt"),
    # Partner Capital Accounts (Form 1065 Schedule M-2 / K-1)
    ("3000", "Partner Capital - Beginning / Opening", "EQUITY", "equity"),
    ("3100", "Partner Capital Contributions", "EQUITY", "equity"),
    ("3200", "Partner Distributions / Draws", "EQUITY", "equity"),
    ("3300", "Partner Tax Distributions", "EQUITY", "equity"),
    # Income (Form 1065 Lines 1a-7)
    ("4010", "Gross Receipts or Sales", "REVENUE", "operating"),
    ("4020", "Returns and Allowances", "CONTRA_REVENUE", "operating"),
    ("4090", "Other Income", "REVENUE", "operating"),
    # Cost of Goods Sold (Form 1125-A / Line 2)
    ("5010", "Cost of Goods Purchased", "EXPENSE", "operating"),
    ("5020", "Materials and Supplies - COGS", "EXPENSE", "operating"),
    # Deductions (Form 1065 Lines 9-20)
    ("6090", "Salaries and Wages (Other than Partners)", "EXPENSE", "operating"),
    ("6100", "Guaranteed Payments to Partners", "EXPENSE", "operating"),
    ("6110", "Repairs and Maintenance", "EXPENSE", "operating"),
    ("6120", "Bad Debts", "EXPENSE", "operating"),
    ("6130", "Rent", "EXPENSE", "operating"),
    ("6140", "Taxes and Licenses", "EXPENSE", "operating"),
    ("6150", "Interest", "EXPENSE", "operating"),
    ("6160", "Depreciation", "EXPENSE", "depreciation"),
    ("6180", "Retirement Plans, etc.", "EXPENSE", "operating"),
    ("6190", "Employee Benefit Programs", "EXPENSE", "operating"),
    ("6201", "Advertising", "EXPENSE", "operating"),
    ("6202", "Contract Labor", "EXPENSE", "operating"),
    ("6203", "Legal & Professional Services", "EXPENSE", "operating"),
    ("6204", "Business Insurance", "EXPENSE", "operating"),
    ("6205", "Office Expense & Supplies", "EXPENSE", "operating"),
    ("6206", "Utilities", "EXPENSE", "operating"),
    ("6207", "Travel", "EXPENSE", "operating"),
    ("6208", "Business Meals - 50% Limit", "EXPENSE", "operating"),
    ("6209", "Software & Merchant Fees", "EXPENSE", "operating"),
    ("6990", "Nondeductible Penalties & Fines", "EXPENSE", "operating"),
]

SCHEDULE_E_RENTAL_FUNDS = [("PROP_A", "Rental Property A (Schedule E)", "commercial", "cash")]
SCHEDULE_E_RENTAL_ACCOUNTS = [
    # Assets & Liabilities
    ("1010", "Rental Operating Checking", "ASSET", "operating"),
    ("1020", "Security Deposit Escrow", "ASSET", "operating"),
    ("1099", "Transfers Clearing", "ASSET", "operating"),
    ("1500", "Rental Building & Improvements", "ASSET", "capital_asset"),
    ("1505", "Land (Non-Depreciable)", "ASSET", "capital_asset"),
    ("1510", "Accumulated Depreciation - Rental", "CONTRA_ASSET", "capital_asset"),
    ("2110", "Property Credit Card", "LIABILITY", "operating"),
    ("2300", "Tenant Security Deposits Held", "LIABILITY", "operating"),
    ("2500", "Mortgage Payable", "LIABILITY", "long_term_debt"),
    # Equity
    ("3000", "Opening Balance Equity", "EQUITY", "equity"),
    ("3100", "Owner Contributions", "EQUITY", "equity"),
    ("3200", "Owner Draws & Distributions", "EQUITY", "equity"),
    # Income (Schedule E Part I Lines 3-4)
    ("4010", "Rents Received", "REVENUE", "operating"),
    ("4020", "Royalties Received", "REVENUE", "operating"),
    # Expenses (Schedule E Part I Lines 5-19)
    ("6050", "Advertising", "EXPENSE", "operating"),
    ("6060", "Auto and Travel", "EXPENSE", "operating"),
    ("6070", "Cleaning and Maintenance", "EXPENSE", "operating"),
    ("6080", "Commissions", "EXPENSE", "operating"),
    ("6090", "Insurance", "EXPENSE", "operating"),
    ("6100", "Legal and Other Professional Fees", "EXPENSE", "operating"),
    ("6110", "Management Fees", "EXPENSE", "operating"),
    ("6120", "Mortgage Interest Paid to Banks", "EXPENSE", "operating"),
    ("6130", "Other Interest", "EXPENSE", "operating"),
    ("6140", "Repairs", "EXPENSE", "operating"),
    ("6150", "Supplies", "EXPENSE", "operating"),
    ("6160", "Property Taxes", "EXPENSE", "operating"),
    ("6170", "Utilities", "EXPENSE", "operating"),
    ("6180", "Depreciation Expense", "EXPENSE", "depreciation"),
    ("6191", "HOA / Condo Dues", "EXPENSE", "operating"),
    ("6192", "Software & Bank Fees", "EXPENSE", "operating"),
    ("6193", "Business Meals - 50% Limit", "EXPENSE", "operating"),
    ("6990", "Nondeductible Penalties & Fines", "EXPENSE", "operating"),
]


def validate_iso_date(val: str, field: str = "entry_date") -> str:
    if not isinstance(val, str):
        raise ValueError(f"Invalid {field}: {val!r}. Expected strict YYYY-MM-DD format.")
    s = val.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise ValueError(f"Invalid {field}: {val!r}. Expected strict YYYY-MM-DD format (no week/ordinal dates).")
    try:
        datetime.date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date for {field}: {val!r}") from exc
    return s


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def to_cents(val: Any) -> int:
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid monetary amount")
    d = Decimal(str(val).replace("$", "").replace(",", "").strip())
    return int((d * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_cents(cents: int) -> float:
    return float(Decimal(cents) / Decimal("100"))


def _active_hmac_key(hmac_key: Optional[str] = None) -> Optional[str]:
    val = hmac_key if hmac_key is not None else os.environ.get("LOCAL_CPA_HMAC_KEY")
    return val if val else None


def _key_fingerprint(key: str) -> str:
    return hmac.new(key.encode("utf-8"), b"local-cpa-key-fingerprint-v2", hashlib.sha256).hexdigest()


def _compute_entry_hash_v1(
    prev_hash: str,
    entry_date: str,
    fund_code: str,
    desc: str,
    ref: str,
    lines: List[dict],
) -> str:
    canonical = json.dumps(
        {
            "prev": prev_hash,
            "date": entry_date,
            "fund": fund_code,
            "desc": desc,
            "ref": ref,
            "lines": sorted(
                [(l["account_code"], l["debit_cents"], l["credit_cents"], l.get("memo", "")) for l in lines]
            ),
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_entry_hash(
    prev_hash: str,
    entry_date: str,
    fund_code: str,
    desc: str,
    ref: str,
    reverses_entry_id: Optional[int],
    created_at: str,
    lines: List[dict],
    fund_meta: Optional[tuple[str, str]] = None,
    hmac_key: Optional[str] = None,
) -> str:
    canonical = json.dumps(
        {
            "v": 2,
            "prev": prev_hash,
            "date": entry_date,
            "fund": fund_code,
            "fund_meta": list(fund_meta) if fund_meta else None,
            "desc": desc,
            "ref": ref,
            "reverses_entry_id": reverses_entry_id,
            "created_at": created_at,
            "lines": sorted(
                [
                    (
                        l["account_code"],
                        l["debit_cents"],
                        l["credit_cents"],
                        l.get("memo", ""),
                        l.get("acct_type", ""),
                        l.get("normal_side", ""),
                        l.get("gasb34_class", ""),
                    )
                    for l in lines
                ]
            ),
        },
        sort_keys=True,
    ).encode("utf-8")
    key = _active_hmac_key(hmac_key)
    if key:
        return hmac.new(key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return hashlib.sha256(canonical).hexdigest()


def _safe_rollback(con: sqlite3.Connection, in_tx: bool) -> None:
    if in_tx and con.in_transaction:
        try:
            con.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass


def _read_meta(con: sqlite3.Connection) -> Dict[str, str]:
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "ledger_meta" not in tables:
        return {}
    return {r[0]: r[1] for r in con.execute("SELECT key, value FROM ledger_meta").fetchall()}


def _bind_or_verify_meta_for_write(con: sqlite3.Connection, hmac_key: Optional[str] = None) -> None:
    """
    Inside an active BEGIN IMMEDIATE transaction:
      - Refuse mixing v2 writes into a non-empty legacy v1 ledger (N1).
      - Bind `chain_mode` + `key_fingerprint` when empty, or strictly verify current key matches (N2).
    """
    meta = _read_meta(con)
    has_entries = con.execute("SELECT 1 FROM journal_entries LIMIT 1").fetchone() is not None
    ver = meta.get("schema_version")

    if has_entries and ver != SCHEMA_VERSION:
        raise ValueError(
            "Legacy v1 ledger detected (missing schema_version=2 metadata). "
            "Refusing to append v2 entries into a v1 hash chain; export and re-initialize a v2 ledger."
        )

    key = _active_hmac_key(hmac_key)
    cur_mode = "hmac-sha256" if key else "sha256"
    cur_fp = _key_fingerprint(key) if key else ""

    if not has_entries:
        # Safe to initialize/update metadata before first posted entry
        con.execute("INSERT OR REPLACE INTO ledger_meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        if "chain_mode" not in meta:
            con.execute("INSERT OR REPLACE INTO ledger_meta(key, value) VALUES ('chain_mode', ?)", (cur_mode,))
            con.execute("INSERT OR REPLACE INTO ledger_meta(key, value) VALUES ('key_fingerprint', ?)", (cur_fp,))
            return
        # If initialized explicitly with a mode, enforce it even on entry #1!
        meta = _read_meta(con)

    bound_mode = meta.get("chain_mode", "sha256")
    bound_fp = meta.get("key_fingerprint", "")
    if bound_mode == "hmac-sha256":
        if not key or not hmac.compare_digest(cur_fp.encode("ascii"), bound_fp.encode("ascii")):
            raise ValueError(
                "Ledger is bound to a keyed HMAC-SHA256 chain; matching LOCAL_CPA_HMAC_KEY is required to post."
            )
    else:
        if key:
            raise ValueError(
                "Ledger is bound to unkeyed sha256; unset LOCAL_CPA_HMAC_KEY to avoid breaking the hash chain."
            )


def _chmod_sqlite_files(path: Path) -> None:
    """Harden main SQLite file and any active -wal/-shm sidecars to 0o600."""
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


def open_ledger(db_path: Optional[Path] = None, timeout_s: float = 15.0) -> sqlite3.Connection:
    """Open a writable LocalCPA ledger connection with recursive triggers, foreign keys, 0o600 perms, and RAG collision guard."""
    path = Path(db_path) if db_path else get_default_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()

    con = sqlite3.connect(path, timeout=timeout_s, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute(f"PRAGMA busy_timeout = {int(timeout_s * 1000)}")
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA recursive_triggers = ON")

    existing_tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    # Refuse writing ledger tables into a RAG index database (Finding #9)
    if {"documents", "chunks"}.issubset(existing_tables) and "journal_entries" not in existing_tables:
        con.close()
        raise ValueError(f"Refusing to write ledger tables into RAG index database '{path.name}'.")

    # Preserve non-empty legacy v1 ledgers untouched until inspected (N1)
    if "journal_entries" in existing_tables and "ledger_meta" not in existing_tables:
        has_rows = con.execute("SELECT 1 FROM journal_entries LIMIT 1").fetchone() is not None
        if has_rows:
            return con

    con.executescript(SCHEMA_SQL)
    _chmod_sqlite_files(path)
    return con


def open_ledger_ro(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Open an existing LocalCPA ledger strictly read-only (never creates or alters unrelated SQLite files)."""
    path = Path(db_path) if db_path else get_default_ledger_path()
    if not path.is_file():
        raise FileNotFoundError(f"Ledger file not found: {path}. Run ledger_init first.")
    uri = f"file:{urllib.parse.quote(str(path.resolve()))}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    required = {"funds", "accounts", "journal_entries", "journal_lines"}
    if not required.issubset(tables):
        con.close()
        raise ValueError(f"File '{path.name}' is not a LocalCPA ledger (missing required tables).")
    return con


def _normalize_lines(lines: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], int]:
    if len(lines) < 2:
        raise ValueError("Journal entry must have at least 2 lines.")
    norm_lines = []
    dr_sum = 0
    cr_sum = 0
    for ln in lines:
        acct = str(ln["account_code"])
        memo = str(ln.get("memo", ""))
        if "side" in ln and "amount" in ln:
            cents = to_cents(ln["amount"])
            if cents <= 0:
                raise ValueError(f"Line amount must be > 0 for account {acct}")
            if str(ln["side"]).upper().startswith("D"):
                dc, cc = cents, 0
            elif str(ln["side"]).upper().startswith("C"):
                dc, cc = 0, cents
            else:
                raise ValueError(f"Unknown side {ln['side']!r} for account {acct}")
        else:
            dc = to_cents(ln.get("debit", 0))
            cc = to_cents(ln.get("credit", 0))
            if (dc > 0 and cc > 0) or (dc == 0 and cc == 0):
                raise ValueError(f"Each line must have strictly one positive debit or credit: {ln}")
        dr_sum += dc
        cr_sum += cc
        norm_lines.append({"account_code": acct, "debit_cents": dc, "credit_cents": cc, "memo": memo})

    if dr_sum != cr_sum or dr_sum <= 0:
        raise ValueError(
            f"Unbalanced journal entry rejected! Dr={from_cents(dr_sum):.2f} != Cr={from_cents(cr_sum):.2f}"
        )
    return norm_lines, dr_sum


def _insert_entry_tx(
    con: sqlite3.Connection,
    entry_date: str,
    fund_code: str,
    description: str,
    norm_lines: List[Dict[str, Any]],
    dr_sum: int,
    reference: str = "",
    reverses_entry_id: Optional[int] = None,
    hmac_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert one entry inside an already-acquired BEGIN IMMEDIATE transaction, binding master-data metadata."""
    _bind_or_verify_meta_for_write(con, hmac_key=hmac_key)

    frow = con.execute("SELECT fund_type, basis FROM funds WHERE code = ?", (fund_code,)).fetchone()
    if not frow:
        raise sqlite3.IntegrityError(f"Unknown fund_code: {fund_code}")
    fund_meta = (frow["fund_type"], frow["basis"])

    enriched_lines: List[Dict[str, Any]] = []
    for nl in norm_lines:
        arow = con.execute(
            "SELECT acct_type, normal_side, gasb34_class FROM accounts WHERE code = ?",
            (nl["account_code"],),
        ).fetchone()
        if not arow:
            raise sqlite3.IntegrityError(f"Unknown account_code: {nl['account_code']}")
        enriched_lines.append({
            **nl,
            "acct_type": arow["acct_type"],
            "normal_side": arow["normal_side"],
            "gasb34_class": arow["gasb34_class"],
        })

    row = con.execute("SELECT entry_hash FROM journal_entries ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = row["entry_hash"] if row else "GENESIS"
    created_at = _utc_now_iso()
    ehash = compute_entry_hash(
        prev_hash,
        entry_date,
        fund_code,
        description,
        reference,
        reverses_entry_id,
        created_at,
        enriched_lines,
        fund_meta=fund_meta,
        hmac_key=hmac_key,
    )
    cur = con.execute(
        """
        INSERT INTO journal_entries(entry_date, fund_code, description, reference, reverses_entry_id, prev_hash, entry_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (entry_date, fund_code, description, reference, reverses_entry_id, prev_hash, ehash, created_at),
    )
    entry_id = cur.lastrowid
    for nl in enriched_lines:
        con.execute(
            """
            INSERT INTO journal_lines(entry_id, account_code, debit_cents, credit_cents, memo)
            VALUES (?, ?, ?, ?, ?)
            """,
            (entry_id, nl["account_code"], nl["debit_cents"], nl["credit_cents"], nl["memo"]),
        )
    return {
        "entry_id": entry_id,
        "fund_code": fund_code,
        "entry_date": entry_date,
        "total": from_cents(dr_sum),
        "entry_hash": ehash[:16],
        "lines": len(enriched_lines),
    }


def init_ledger(db_path: Optional[Path] = None, template: str = "gasb-municipal") -> Dict[str, Any]:
    path = Path(db_path) if db_path else get_default_ledger_path()
    con = open_ledger(path)
    tpl = template.strip().lower()
    is_gasb = tpl.startswith("gasb")
    is_sched_c = tpl in {"schedule-c-cash", "schedule-c"}
    is_1120s = tpl in {"s-corp-1120s", "1120s", "1120-s", "s-corp"}
    is_1065 = tpl in {"partnership-1065", "1065", "partnership"}
    is_sched_e = tpl in {"schedule-e-rental", "schedule-e", "sched-e", "rental"}
    if is_gasb:
        funds, accts = GASB_FUNDS, GASB_ACCOUNTS
    elif is_sched_c:
        funds, accts = SCHEDULE_C_FUNDS, SCHEDULE_C_ACCOUNTS
    elif is_1120s:
        funds, accts = S_CORP_1120S_FUNDS, S_CORP_1120S_ACCOUNTS
    elif is_1065:
        funds, accts = PARTNERSHIP_1065_FUNDS, PARTNERSHIP_1065_ACCOUNTS
    elif is_sched_e:
        funds, accts = SCHEDULE_E_RENTAL_FUNDS, SCHEDULE_E_RENTAL_ACCOUNTS
    else:
        funds, accts = COMMERCIAL_FUNDS, COMMERCIAL_ACCOUNTS
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        _bind_or_verify_meta_for_write(con)
        for code, name, ftype, basis in funds:
            con.execute(
                "INSERT OR IGNORE INTO funds(code, name, fund_type, basis) VALUES (?, ?, ?, ?)",
                (code, name, ftype, basis),
            )
        for code, name, atype, gclass in accts:
            con.execute(
                "INSERT OR IGNORE INTO accounts(code, name, acct_type, normal_side, gasb34_class) VALUES (?, ?, ?, ?, ?)",
                (code, name, atype, ACCOUNT_TYPES[atype], gclass),
            )
        if is_sched_c or is_1120s or is_1065 or is_sched_e:
            from .schema_smb import ensure_smb_schema
            from .tax_tables import canonical_template_name

            canon_tpl = canonical_template_name(tpl)
            ensure_smb_schema(con, seed_template=canon_tpl)
            con.execute(
                "INSERT OR IGNORE INTO ext_meta(key, value) VALUES ('template', ?)",
                (canon_tpl,),
            )
        con.execute("COMMIT")
        in_tx = False
        _chmod_sqlite_files(path)
        n_funds = con.execute("SELECT COUNT(*) FROM funds").fetchone()[0]
        n_accts = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        meta = _read_meta(con)
        return {
            "db": str(path),
            "template": template,
            "funds": n_funds,
            "accounts": n_accts,
            "schema_version": meta.get("schema_version", SCHEMA_VERSION),
            "chain_mode": meta.get("chain_mode", "sha256"),
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def add_account(
    db_path: Optional[Path],
    code: str,
    name: str,
    acct_type: str,
    gasb34_class: str = "operating",
) -> Dict[str, Any]:
    at = acct_type.upper()
    if at not in ACCOUNT_TYPES:
        raise ValueError(f"Unsupported acct_type '{acct_type}'. Choose from: {sorted(ACCOUNT_TYPES)}")
    con = open_ledger(db_path)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        con.execute(
            "INSERT OR IGNORE INTO accounts(code, name, acct_type, normal_side, gasb34_class) VALUES (?, ?, ?, ?, ?)",
            (code, name, at, ACCOUNT_TYPES[at], gasb34_class),
        )
        con.execute("COMMIT")
        in_tx = False
        return {"account_code": code, "name": name, "acct_type": at, "normal_side": ACCOUNT_TYPES[at]}
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def post_entry(
    db_path: Optional[Path],
    entry_date: str,
    fund_code: str,
    description: str,
    lines: List[Dict[str, Any]],
    reference: str = "",
    reverses_entry_id: Optional[int] = None,
    timeout_s: float = 15.0,
) -> Dict[str, Any]:
    edate = validate_iso_date(entry_date, "entry_date")
    norm_lines, dr_sum = _normalize_lines(lines)
    con = open_ledger(db_path, timeout_s=timeout_s)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        res = _insert_entry_tx(con, edate, fund_code, description, norm_lines, dr_sum, reference, reverses_entry_id)
        con.execute("COMMIT")
        in_tx = False
        return res
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def _reverse_entry_tx(
    con: sqlite3.Connection,
    entry_id: int,
    reversal_date: str,
    reason: str = "Reversing entry",
    *,
    hmac_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Post a reversing entry inside a caller-managed `BEGIN IMMEDIATE` transaction (exact integer cents)."""
    rdate = validate_iso_date(reversal_date, "reversal_date")
    je = con.execute("SELECT * FROM journal_entries WHERE id = ?", (entry_id,)).fetchone()
    if not je:
        raise ValueError(f"Entry #{entry_id} not found")
    if je["reverses_entry_id"] is not None:
        raise ValueError(
            f"Entry #{entry_id} is itself a reversal (of #{je['reverses_entry_id']}). "
            "Cannot reverse a reversing entry; post a new correcting entry instead."
        )
    already = con.execute("SELECT id FROM journal_entries WHERE reverses_entry_id = ?", (entry_id,)).fetchone()
    if already:
        raise ValueError(f"Entry #{entry_id} has already been reversed by entry #{already['id']}.")
    rows = con.execute(
        "SELECT account_code, debit_cents, credit_cents, memo FROM journal_lines WHERE entry_id = ?",
        (entry_id,),
    ).fetchall()
    if len(rows) < 2:
        raise ValueError(f"Entry #{entry_id} has fewer than 2 journal lines.")
    norm_lines = [
        {
            "account_code": str(r["account_code"]),
            "debit_cents": int(r["credit_cents"]),
            "credit_cents": int(r["debit_cents"]),
            "memo": f"Reversal of #{entry_id}: {r['memo']}",
        }
        for r in rows
    ]
    dr_sum = sum(l["debit_cents"] for l in norm_lines)
    cr_sum = sum(l["credit_cents"] for l in norm_lines)
    if dr_sum != cr_sum or dr_sum <= 0:
        raise ValueError(f"Cannot reverse unbalanced entry #{entry_id} (DR={dr_sum}, CR={cr_sum}).")
    return _insert_entry_tx(
        con,
        entry_date=rdate,
        fund_code=je["fund_code"],
        description=f"REVERSAL of #{entry_id}: {reason}",
        norm_lines=norm_lines,
        dr_sum=dr_sum,
        reference=f"REV-{entry_id}",
        reverses_entry_id=entry_id,
        hmac_key=hmac_key,
    )


def reverse_entry(db_path: Optional[Path], entry_id: int, reversal_date: str, reason: str = "Reversing entry") -> Dict[str, Any]:
    rdate = validate_iso_date(reversal_date, "reversal_date")
    con = open_ledger(db_path)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        res = _reverse_entry_tx(con, entry_id, rdate, reason=reason)
        con.execute("COMMIT")
        in_tx = False
        return res
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


# ---------------- GASB Budgetary & Encumbrance Accounting ----------------

def post_budget(
    db_path: Optional[Path],
    entry_date: str,
    fund_code: str,
    estimated_revenues: Any,
    appropriations: Any,
    reference: str = "ADOPTED-BUDGET",
) -> Dict[str, Any]:
    edate = validate_iso_date(entry_date, "entry_date")
    est_c = to_cents(estimated_revenues)
    app_c = to_cents(appropriations)
    if est_c <= 0 or app_c <= 0:
        raise ValueError("estimated_revenues and appropriations must be positive")
    lines: List[Dict[str, Any]] = [
        {"account_code": "6010", "debit": from_cents(est_c), "memo": "Adopted Estimated Revenues"},
        {"account_code": "6020", "credit": from_cents(app_c), "memo": "Adopted Appropriations"},
    ]
    diff = est_c - app_c
    if diff > 0:
        lines.append({"account_code": "6030", "credit": from_cents(diff), "memo": "Planned Budgetary Surplus"})
    elif diff < 0:
        lines.append({"account_code": "6030", "debit": from_cents(abs(diff)), "memo": "Planned Use of Fund Balance"})
    res = post_entry(db_path, edate, fund_code, "Record Adopted Annual Budget (GASB)", lines, reference=reference)
    res["estimated_revenues"] = from_cents(est_c)
    res["appropriations"] = from_cents(app_c)
    res["planned_budgetary_balance_change"] = from_cents(diff)
    return res


def encumber(
    db_path: Optional[Path],
    entry_date: str,
    fund_code: str,
    amount: Any,
    po_number: str,
    description: str,
) -> Dict[str, Any]:
    edate = validate_iso_date(entry_date, "entry_date")
    po = po_number.strip()
    if not po:
        raise ValueError("po_number is required")
    amt = from_cents(to_cents(amount))
    lines = [
        {"account_code": "6110", "debit": amt, "memo": f"PO {po}: {description}"},
        {"account_code": "6120", "credit": amt, "memo": f"Reserve for PO {po}"},
    ]
    return post_entry(db_path, edate, fund_code, f"Encumber PO {po}: {description}", lines, reference=po)


def liquidate_encumbrance(
    db_path: Optional[Path],
    entry_date: str,
    fund_code: str,
    encumbered_amount: Any,
    actual_amount: Any,
    expenditure_account: str,
    po_number: str,
    description: str,
    payable_or_cash_account: str = "2010",
) -> Dict[str, Any]:
    """
    Atomically liquidate a GASB PO encumbrance and post the actual expenditure inside ONE transaction.
    Accounts for reversed/cancelled encumbrances and rejects unencumbered or over-liquidated POs.
    """
    edate = validate_iso_date(entry_date, "entry_date")
    po = po_number.strip()
    enc_cents = to_cents(encumbered_amount)
    act_cents = to_cents(actual_amount)
    if enc_cents <= 0 or act_cents <= 0:
        raise ValueError("encumbered_amount and actual_amount must be > 0")

    liq_norm, liq_sum = _normalize_lines([
        {"account_code": "6120", "debit": from_cents(enc_cents), "memo": f"Release Reserve PO {po}"},
        {"account_code": "6110", "credit": from_cents(enc_cents), "memo": f"Liquidate Encumbrance PO {po}"},
    ])
    exp_norm, exp_sum = _normalize_lines([
        {"account_code": expenditure_account, "debit": from_cents(act_cents), "memo": f"Invoice PO {po}: {description}"},
        {"account_code": payable_or_cash_account, "credit": from_cents(act_cents), "memo": f"Payable/Cash PO {po}"},
    ])

    con = open_ledger(db_path)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        row = con.execute(
            """
            SELECT COALESCE(SUM(jl.debit_cents - jl.credit_cents), 0) AS open_cents
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            WHERE je.fund_code = ? AND jl.account_code = '6110'
              AND (
                je.reference = ?
                OR je.reference = ?
                OR je.reverses_entry_id IN (
                    SELECT id FROM journal_entries
                    WHERE fund_code = ? AND (reference = ? OR reference = ?)
                )
              )
            """,
            (fund_code, po, f"LIQ-{po}", fund_code, po, f"LIQ-{po}"),
        ).fetchone()
        open_cents = int(row["open_cents"])
        if open_cents <= 0:
            raise ValueError(f"No open encumbrance found for PO '{po}' in fund '{fund_code}'.")
        if enc_cents > open_cents:
            raise ValueError(
                f"Cannot liquidate {from_cents(enc_cents):.2f} on PO '{po}': only {from_cents(open_cents):.2f} remains encumbered."
            )

        liq_entry = _insert_entry_tx(
            con, edate, fund_code, f"Liquidate Encumbrance PO {po}: {description}", liq_norm, liq_sum, reference=f"LIQ-{po}"
        )
        exp_entry = _insert_entry_tx(
            con, edate, fund_code, f"Record Expenditure PO {po}: {description}", exp_norm, exp_sum, reference=f"INV-{po}"
        )
        con.execute("COMMIT")
        in_tx = False
        return {
            "po_number": po,
            "encumbered_liquidated": from_cents(enc_cents),
            "actual_expenditure": from_cents(act_cents),
            "budget_variance_favorable": from_cents(enc_cents - act_cents),
            "liquidation_entry": liq_entry,
            "expenditure_entry": exp_entry,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def budget_vs_actual(
    db_path: Optional[Path],
    fund_code: str = "GF",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    con = open_ledger_ro(db_path)
    try:
        sql = """
            SELECT a.code, a.acct_type, SUM(jl.debit_cents) AS dr, SUM(jl.credit_cents) AS cr
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE je.fund_code = ?
        """
        params: list = [fund_code]
        if start_date:
            sql += " AND je.entry_date >= ?"
            params.append(validate_iso_date(start_date, "start_date"))
        if end_date:
            sql += " AND je.entry_date <= ?"
            params.append(validate_iso_date(end_date, "end_date"))
        sql += " GROUP BY a.code, a.acct_type"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    est_rev = approp = encumb = act_rev = act_exp = 0
    for r in rows:
        code, at = r["code"], r["acct_type"]
        dr_net, cr_net = r["dr"] - r["cr"], r["cr"] - r["dr"]
        if code == "6010":
            est_rev += dr_net
        elif code == "6020":
            approp += cr_net
        elif code == "6110":
            encumb += dr_net
        elif at in ("REVENUE", "OFS"):
            act_rev += cr_net
        elif at in ("EXPENDITURE", "OFU"):
            act_exp += dr_net

    available = approp - act_exp - encumb
    return {
        "standard": "GASB Budgetary Reporting (NCGA 1 / GASB 34)",
        "fund_code": fund_code,
        "start_date": start_date,
        "end_date": end_date,
        "estimated_revenues": from_cents(est_rev),
        "actual_revenues": from_cents(act_rev),
        "revenue_variance_favorable": from_cents(act_rev - est_rev),
        "appropriations": from_cents(approp),
        "actual_expenditures": from_cents(act_exp),
        "outstanding_encumbrances": from_cents(encumb),
        "available_unencumbered_balance": from_cents(available),
        "over_budget": available < 0,
    }


# ---------------- Trial Balance, GASB 34 Bridge & Audit Chain (Read-Only) ----------------

def trial_balance(
    db_path: Optional[Path] = None,
    fund_code: Optional[str] = None,
    as_of: Optional[str] = None,
    include_budgetary: bool = False,
) -> Dict[str, Any]:
    con = open_ledger_ro(db_path)
    try:
        sql = """
            SELECT a.code, a.name, a.acct_type, a.normal_side,
                   SUM(jl.debit_cents) AS dr_cents, SUM(jl.credit_cents) AS cr_cents
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE 1=1
        """
        params: list = []
        if fund_code:
            sql += " AND je.fund_code = ?"
            params.append(fund_code)
        if as_of:
            sql += " AND je.entry_date <= ?"
            params.append(validate_iso_date(as_of, "as_of"))
        if not include_budgetary:
            sql += " AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')"
        sql += " GROUP BY a.code, a.name, a.acct_type, a.normal_side ORDER BY a.code"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    tot_dr = tot_cr = 0
    out_rows = []
    for r in rows:
        net = r["dr_cents"] - r["cr_cents"]
        if net == 0:
            continue
        dr_bal = net if net > 0 else 0
        cr_bal = -net if net < 0 else 0
        tot_dr += dr_bal
        tot_cr += cr_bal
        out_rows.append({
            "account_code": r["code"],
            "account_name": r["name"],
            "acct_type": r["acct_type"],
            "debit_balance": from_cents(dr_bal),
            "credit_balance": from_cents(cr_bal),
        })
    return {
        "fund_code": fund_code or "ALL",
        "as_of": as_of or "LATEST",
        "include_budgetary": include_budgetary,
        "balanced": tot_dr == tot_cr,
        "total_debit": from_cents(tot_dr),
        "total_credit": from_cents(tot_cr),
        "accounts": out_rows,
    }


def gasb34_bridge_from_ledger(
    db_path: Optional[Path] = None,
    depreciation: float = 0.0,
    prior_unavail_inflow: float = 0.0,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    con = open_ledger_ro(db_path)
    try:
        sql = """
            SELECT a.acct_type, a.gasb34_class, SUM(jl.debit_cents) AS dr, SUM(jl.credit_cents) AS cr
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN funds f ON f.code = je.fund_code
            JOIN accounts a ON a.code = jl.account_code
            WHERE f.fund_type = 'governmental'
        """
        params: list = []
        if start_date:
            sql += " AND je.entry_date >= ?"
            params.append(validate_iso_date(start_date, "start_date"))
        if end_date:
            sql += " AND je.entry_date <= ?"
            params.append(validate_iso_date(end_date, "end_date"))
        sql += " GROUP BY a.acct_type, a.gasb34_class"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    revs_ofs = exps_ofu = cap_outlay = bond_proceeds = debt_principal = unavail_inflow_end = 0
    for r in rows:
        at, gc = r["acct_type"], r["gasb34_class"]
        cr_net, dr_net = r["cr"] - r["dr"], r["dr"] - r["cr"]
        if at in ("REVENUE", "OFS"):
            revs_ofs += cr_net
        elif at in ("EXPENDITURE", "OFU"):
            exps_ofu += dr_net
        if gc == "capital_outlay":
            cap_outlay += dr_net
        elif gc == "bond_proceeds":
            bond_proceeds += cr_net
        elif gc == "debt_principal":
            debt_principal += dr_net
        elif gc == "unavailable_revenue":
            unavail_inflow_end += cr_net

    fund_change = revs_ofs - exps_ofu
    depr_cents = to_cents(depreciation)
    # When start_date is supplied, unavail_inflow_end is already the period net change
    # (ending - beginning); subtracting prior_unavail_inflow again would double-subtract it.
    if start_date:
        unavail_delta = unavail_inflow_end
    else:
        unavail_delta = unavail_inflow_end - to_cents(prior_unavail_inflow)
    gw_change = fund_change + cap_outlay - depr_cents - bond_proceeds + debt_principal + unavail_delta

    return {
        "standard": "GASB 34",
        "start_date": start_date,
        "end_date": end_date,
        "governmental_fund_change": from_cents(fund_change),
        "plus_capital_outlay": from_cents(cap_outlay),
        "minus_depreciation": -from_cents(depr_cents),
        "minus_bond_proceeds": -from_cents(bond_proceeds),
        "plus_debt_principal_repaid": from_cents(debt_principal),
        "plus_unavail_rev_delta": from_cents(unavail_delta),
        "gw_change_in_net_position": from_cents(gw_change),
    }


def verify_chain(db_path: Optional[Path] = None, hmac_key: Optional[str] = None) -> Dict[str, Any]:
    con = open_ledger_ro(db_path)
    try:
        meta = _read_meta(con)
        ver = meta.get("schema_version", "1")
        bound_mode = meta.get("chain_mode", "sha256")
        bound_fp = meta.get("key_fingerprint", "")
        key = _active_hmac_key(hmac_key)

        if key and (ver != SCHEMA_VERSION or bound_mode != "hmac-sha256"):
            return {
                "valid": False,
                "error": "HMAC key configured but ledger is not in Schema v2 hmac-sha256 mode (possible downgrade tampering).",
                "schema_version": int(ver) if str(ver).isdigit() else 0,
                "mode": bound_mode,
            }

        if ver == SCHEMA_VERSION and bound_mode == "hmac-sha256":
            if not key or not hmac.compare_digest(_key_fingerprint(key).encode("ascii"), bound_fp.encode("ascii")):
                return {
                    "valid": False,
                    "error": "HMAC key missing or does not match ledger key fingerprint.",
                    "schema_version": int(ver),
                    "mode": bound_mode,
                }

        funds_map = {
            r["code"]: (r["fund_type"], r["basis"])
            for r in con.execute("SELECT code, fund_type, basis FROM funds").fetchall()
        }
        accts_map = {
            r["code"]: (r["acct_type"], r["normal_side"], r["gasb34_class"])
            for r in con.execute("SELECT code, acct_type, normal_side, gasb34_class FROM accounts").fetchall()
        }

        entries = con.execute("SELECT * FROM journal_entries ORDER BY id ASC").fetchall()
        prev = "GENESIS"
        for e in entries:
            lines = []
            for r in con.execute(
                "SELECT account_code, debit_cents, credit_cents, memo FROM journal_lines WHERE entry_id = ?",
                (e["id"],),
            ).fetchall():
                am = accts_map.get(r["account_code"], ("", "", ""))
                lines.append({
                    "account_code": r["account_code"],
                    "debit_cents": r["debit_cents"],
                    "credit_cents": r["credit_cents"],
                    "memo": r["memo"],
                    "acct_type": am[0],
                    "normal_side": am[1],
                    "gasb34_class": am[2],
                })
            dr = sum(l["debit_cents"] for l in lines)
            cr = sum(l["credit_cents"] for l in lines)
            if dr != cr or dr <= 0:
                return {"valid": False, "error": f"Entry #{e['id']} unbalanced", "checked": e["id"]}

            if ver == "1":
                expected = _compute_entry_hash_v1(prev, e["entry_date"], e["fund_code"], e["description"], e["reference"], lines)
            else:
                expected = compute_entry_hash(
                    prev,
                    e["entry_date"],
                    e["fund_code"],
                    e["description"],
                    e["reference"],
                    e["reverses_entry_id"],
                    e["created_at"],
                    lines,
                    fund_meta=funds_map.get(e["fund_code"]),
                    hmac_key=key if bound_mode == "hmac-sha256" else "",
                )
            if e["prev_hash"] != prev or e["entry_hash"] != expected:
                return {"valid": False, "error": f"Hash chain mismatch at entry #{e['id']}", "checked": e["id"]}
            prev = expected

        return {
            "valid": True,
            "entries_verified": len(entries),
            "head_hash": prev[:16],
            "schema_version": int(ver),
            "mode": bound_mode,
        }
    finally:
        con.close()


# ---------------- Reviewable Workpaper Exports (Beancount / CSV / Markdown) ----------------

def _beancount_root(acct_type: str) -> str:
    if acct_type in ("ASSET", "CONTRA_ASSET", "DEFERRED_OUTFLOW", "BUDGET_DR"):
        return "Assets"
    if acct_type in ("LIABILITY", "CONTRA_LIABILITY", "DEFERRED_INFLOW", "BUDGET_CR"):
        return "Liabilities"
    if acct_type in ("EQUITY", "FUND_BALANCE"):
        return "Equity"
    if acct_type in ("REVENUE", "CONTRA_REVENUE", "OFS"):
        return "Income"
    return "Expenses"


def _beancount_slug(name: str) -> str:
    parts = re.findall(r"[A-Za-z0-9]+", name)
    return "".join(p.capitalize() for p in parts)[:40] or "Account"


def _csv_safe_cell(val: Any) -> str:
    """Neutralize spreadsheet formula injection (=, +, -, @, tab, CR, LF, or leading whitespace + formula) on text columns."""
    if val is None:
        return ""
    s = str(val)
    if not s:
        return ""
    stripped = s.lstrip(" \t\r\n")
    if s[0] in ("=", "+", "-", "@", "\t", "\r", "\n") or (
        stripped and stripped[0] in ("=", "+", "-", "@")
    ):
        return "'" + s
    return s


def export_beancount(db_path: Optional[Path] = None, fund_code: Optional[str] = None, currency: str = "USD") -> str:
    con = open_ledger_ro(db_path)
    try:
        accts = {r["code"]: dict(r) for r in con.execute("SELECT * FROM accounts ORDER BY code").fetchall()}
        sql = "SELECT * FROM journal_entries"
        params: list = []
        if fund_code:
            sql += " WHERE fund_code = ?"
            params.append(fund_code)
        sql += " ORDER BY entry_date ASC, id ASC"
        entries = con.execute(sql, params).fetchall()

        out = [
            f'; Generated by LocalCPA Append-Only Ledger (fund={fund_code or "ALL"})',
            f'option "operating_currency" "{currency}"',
            "",
        ]
        open_date = entries[0]["entry_date"] if entries else "2026-01-01"
        used_accts: set[tuple[str, str]] = set()
        tx_blocks: List[str] = []

        for e in entries:
            lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents, memo FROM journal_lines WHERE entry_id = ? ORDER BY id ASC",
                (e["id"],),
            ).fetchall()
            desc = e["description"].replace('"', "'")
            block = [f'{e["entry_date"]} * "{desc}"']
            block.append(f'  fund: "{e["fund_code"]}"')
            if e["reference"]:
                block.append(f'  reference: "{e["reference"]}"')
            block.append(f'  entry_hash: "{e["entry_hash"][:16]}"')
            for ln in lines:
                a = accts[ln["account_code"]]
                bc_acct = f'{_beancount_root(a["acct_type"])}:{e["fund_code"]}:{a["code"]}-{_beancount_slug(a["name"])}'
                used_accts.add((bc_acct, open_date))
                amt_cents = ln["debit_cents"] if ln["debit_cents"] > 0 else -ln["credit_cents"]
                block.append(f"  {bc_acct:<56s} {from_cents(amt_cents):>12.2f} {currency}")
            tx_blocks.append("\n".join(block))

        for bc_acct, odate in sorted(used_accts):
            out.append(f"{odate} open {bc_acct} {currency}")
        out.append("")
        out.extend(tx_blocks)
        return "\n\n".join(out).strip() + "\n"
    finally:
        con.close()


def export_csv(db_path: Optional[Path] = None, fund_code: Optional[str] = None) -> str:
    con = open_ledger_ro(db_path)
    try:
        sql = """
            SELECT je.id AS entry_id, je.entry_date, je.fund_code, je.reference, je.description,
                   jl.account_code, a.name AS account_name, jl.debit_cents, jl.credit_cents,
                   jl.memo, je.entry_hash
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
        """
        params: list = []
        if fund_code:
            sql += " WHERE je.fund_code = ?"
            params.append(fund_code)
        sql += " ORDER BY je.entry_date ASC, je.id ASC, jl.id ASC"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["entry_id", "entry_date", "fund_code", "reference", "description", "account_code", "account_name", "debit", "credit", "memo", "entry_hash"])
    for r in rows:
        w.writerow([
            r["entry_id"], r["entry_date"], _csv_safe_cell(r["fund_code"]),
            _csv_safe_cell(r["reference"]), _csv_safe_cell(r["description"]),
            _csv_safe_cell(r["account_code"]), _csv_safe_cell(r["account_name"]),
            f"{from_cents(r['debit_cents']):.2f}", f"{from_cents(r['credit_cents']):.2f}",
            _csv_safe_cell(r["memo"]), r["entry_hash"][:16],
        ])
    return buf.getvalue()


def export_trial_balance_md(
    db_path: Optional[Path] = None,
    fund_code: Optional[str] = None,
    as_of: Optional[str] = None,
) -> str:
    tb = trial_balance(db_path, fund_code=fund_code, as_of=as_of)
    chain = verify_chain(db_path)
    lines = [
        f"# Trial Balance — Fund: `{tb['fund_code']}` (As of: `{tb['as_of']}`)",
        "",
        f"- **Tie-Out Status:** `{'BALANCED' if tb['balanced'] else 'OUT OF BALANCE'}`",
        f"- **Audit Hash Chain:** `{'VERIFIED' if chain['valid'] else 'INVALID'}` ({chain.get('entries_verified', 0)} entries, head `{chain.get('head_hash', 'N/A')}`, `{chain.get('mode', 'sha256')}`)",
        "",
        "| Code | Account | Type | Debit | Credit |",
        "|---|---|---|---:|---:|",
    ]
    for a in tb["accounts"]:
        dr = f"${a['debit_balance']:,.2f}" if a["debit_balance"] else ""
        cr = f"${a['credit_balance']:,.2f}" if a["credit_balance"] else ""
        lines.append(f"| {a['account_code']} | {a['account_name']} | {a['acct_type']} | {dr} | {cr} |")
    lines.append(f"| **TOTAL** | | | **${tb['total_debit']:,.2f}** | **${tb['total_credit']:,.2f}** |")
    return "\n".join(lines) + "\n"
