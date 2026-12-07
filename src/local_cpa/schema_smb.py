"""
Sidecar SQLite schema (SMB Schema v1) for LocalCPA v0.3+.

Lives inside each client's `books.sqlite` alongside the immutable Schema v2 core
ledger tables (`ledger_meta`, `funds`, `accounts`, `journal_entries`, `journal_lines`)
without modifying `ledger_meta` or `SCHEMA_VERSION = "2"`.

All DDL statements execute individually via `con.execute(...)` (never `executescript`),
so `ensure_smb_schema()` is 100% transaction-safe inside `BEGIN IMMEDIATE`.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .tax_tables import DEFAULT_SCHEDULE_C_TAX_MAP, get_default_tax_map_for_template

SMB_SCHEMA_VERSION = "1"

SMB_TABLES: Tuple[str, ...] = (
    "ext_meta",
    "bank_accounts",
    "source_documents",
    "import_batches",
    "bank_txns",
    "vendors",
    "payee_aliases",
    "txn_review",
    "review_events",
    "rules",
    "entry_links",
    "recon_statements",
    "period_locks",
    "account_tax_map",
    "tax_profile",
    "est_tax_payments",
    "llm_runs",
)

VALID_PERIOD_LOCK_EVENTS = frozenset({"soft_lock", "hard_lock", "reopen"})

# Individual DDL statements so ensure_smb_schema() never triggers sqlite3's
# implicit COMMIT inside executescript().
SMB_DDL_STATEMENTS: Tuple[str, ...] = (
    # 1. ext_meta (mutable client & sidecar metadata)
    """
    CREATE TABLE IF NOT EXISTS ext_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    # 2. bank_accounts (maps GL asset/liability account_code -> bank/card details)
    """
    CREATE TABLE IF NOT EXISTS bank_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_code TEXT NOT NULL UNIQUE REFERENCES accounts(code),
        institution TEXT NOT NULL DEFAULT '',
        last4 TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL CHECK (kind IN ('checking', 'savings', 'credit_card')),
        sign_convention TEXT NOT NULL DEFAULT 'positive_inflow'
            CHECK (sign_convention IN ('positive_inflow', 'positive_outflow', 'split_dr_cr')),
        column_map_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_used_bank_account_delete
    BEFORE DELETE ON bank_accounts
    WHEN EXISTS (SELECT 1 FROM import_batches WHERE bank_account_id = OLD.id)
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: cannot delete a bank_account referenced by import_batches.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_used_bank_account_core_update
    BEFORE UPDATE ON bank_accounts
    WHEN (NEW.id != OLD.id OR NEW.account_code != OLD.account_code OR NEW.kind != OLD.kind)
      AND EXISTS (SELECT 1 FROM import_batches WHERE bank_account_id = OLD.id)
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: cannot change account_code or kind on a bank_account referenced by import_batches.');
    END
    """,
    # 3. source_documents (append-only content-addressed files; NEVER named 'documents')
    """
    CREATE TABLE IF NOT EXISTS source_documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sha256 TEXT NOT NULL UNIQUE,
        filename TEXT NOT NULL,
        mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
        byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
        rel_path TEXT NOT NULL,
        uploaded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_source_documents_update
    BEFORE UPDATE ON source_documents
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: source_documents is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_source_documents_delete
    BEFORE DELETE ON source_documents
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: source_documents is append-only.');
    END
    """,
    # 4. import_batches (append-only statement intake records)
    """
    CREATE TABLE IF NOT EXISTS import_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
        source_document_id INTEGER NOT NULL REFERENCES source_documents(id),
        period_start TEXT NOT NULL DEFAULT '',
        period_end TEXT NOT NULL DEFAULT '',
        opening_cents INTEGER,
        closing_cents INTEGER,
        computed_closing_cents INTEGER,
        variance_cents INTEGER NOT NULL DEFAULT 0,
        reconciled_tie_out INTEGER NOT NULL DEFAULT 0 CHECK (reconciled_tie_out IN (0, 1)),
        continuity_status TEXT NOT NULL DEFAULT 'first_statement',
        continuity_note TEXT NOT NULL DEFAULT '',
        parser_version TEXT NOT NULL DEFAULT 'csv-v1',
        row_count INTEGER NOT NULL DEFAULT 0 CHECK (row_count >= 0),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_import_batches_bank_acct
    ON import_batches(bank_account_id, period_start, period_end)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_import_batches_update
    BEFORE UPDATE ON import_batches
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: import_batches is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_import_batches_delete
    BEFORE DELETE ON import_batches
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: import_batches is append-only.');
    END
    """,
    # 5. bank_txns (append-only raw statement lines)
    """
    CREATE TABLE IF NOT EXISTS bank_txns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id INTEGER NOT NULL REFERENCES import_batches(id),
        bank_account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
        row_num INTEGER NOT NULL CHECK (row_num >= 1),
        txn_date TEXT NOT NULL,
        raw_description TEXT NOT NULL,
        norm_payee TEXT NOT NULL DEFAULT '',
        signed_cents INTEGER NOT NULL,
        duplicate_ordinal INTEGER NOT NULL DEFAULT 1 CHECK (duplicate_ordinal >= 1),
        within_batch_repeat INTEGER NOT NULL DEFAULT 0 CHECK (within_batch_repeat IN (0, 1)),
        fingerprint TEXT NOT NULL UNIQUE,
        source_page INTEGER,
        source_row_index INTEGER,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_bank_txns_batch
    ON bank_txns(batch_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_bank_txns_acct_date
    ON bank_txns(bank_account_id, txn_date)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_bank_txns_norm_payee
    ON bank_txns(norm_payee)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_bank_txns_update
    BEFORE UPDATE ON bank_txns
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: bank_txns is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_bank_txns_delete
    BEFORE DELETE ON bank_txns
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: bank_txns is append-only.');
    END
    """,
    # 6. vendors & payee_aliases (mutable 1099 / W-9 vendor directory)
    """
    CREATE TABLE IF NOT EXISTS vendors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        tax_classification TEXT NOT NULL DEFAULT 'unknown'
            CHECK (tax_classification IN (
                'unknown', 'individual_sole_prop', 'single_member_llc',
                'partnership_llc', 'c_corp', 's_corp', 'nonprofit_gov', 'tpso_card'
            )),
        w9_status TEXT NOT NULL DEFAULT 'missing'
            CHECK (w9_status IN ('missing', 'requested', 'received', 'exempt')),
        w9_document_id INTEGER REFERENCES source_documents(id),
        tin_last4 TEXT NOT NULL DEFAULT '',
        is_legal_or_medical INTEGER NOT NULL DEFAULT 0 CHECK (is_legal_or_medical IN (0, 1)),
        default_account_code TEXT REFERENCES accounts(code),
        notes TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payee_aliases (
        norm_payee TEXT PRIMARY KEY,
        vendor_id INTEGER NOT NULL REFERENCES vendors(id)
    )
    """,
    # 7. txn_review (staging state per bank_txn_id; frozen once posted unless reversed)
    """
    CREATE TABLE IF NOT EXISTS txn_review (
        bank_txn_id INTEGER PRIMARY KEY REFERENCES bank_txns(id),
        status TEXT NOT NULL DEFAULT 'needs_review'
            CHECK (status IN ('needs_review', 'ready', 'ask_client', 'posted', 'excluded_dup')),
        target_account_code TEXT REFERENCES accounts(code),
        vendor_id INTEGER REFERENCES vendors(id),
        splits_json TEXT NOT NULL DEFAULT '[]',
        paired_bank_txn_id INTEGER REFERENCES bank_txns(id),
        suggestion_source TEXT NOT NULL DEFAULT 'none'
            CHECK (suggestion_source IN (
                'none', 'guardrail', 'firm_rule', 'client_rule',
                'merchant_pack', 'history', 'llm', 'manual'
            )),
        confidence REAL,
        reason TEXT NOT NULL DEFAULT '',
        guardrail_flags_json TEXT NOT NULL DEFAULT '[]',
        de_minimis_flag INTEGER NOT NULL DEFAULT 0 CHECK (de_minimis_flag IN (0, 1)),
        client_question TEXT NOT NULL DEFAULT '',
        client_answer TEXT NOT NULL DEFAULT '',
        review_note TEXT NOT NULL DEFAULT '',
        posted_entry_id INTEGER REFERENCES journal_entries(id),
        prepared_by TEXT NOT NULL DEFAULT '',
        prepared_at TEXT NOT NULL DEFAULT '',
        reviewed_by TEXT NOT NULL DEFAULT '',
        reviewed_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_txn_review_status
    ON txn_review(status)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_posted_txn_review_update
    BEFORE UPDATE ON txn_review
    WHEN OLD.status = 'posted'
      AND NOT (
          OLD.posted_entry_id IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM journal_entries
              WHERE reverses_entry_id = OLD.posted_entry_id
          )
      )
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: posted txn_review is frozen unless its posted journal entry has been reversed.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_txn_review_delete
    BEFORE DELETE ON txn_review
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: txn_review cannot be deleted; mark excluded_dup instead.');
    END
    """,
    # 8. review_events (append-only reviewer audit trail)
    """
    CREATE TABLE IF NOT EXISTS review_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_txn_id INTEGER NOT NULL REFERENCES bank_txns(id),
        actor TEXT NOT NULL DEFAULT 'cpa',
        action TEXT NOT NULL,
        before_json TEXT NOT NULL DEFAULT '{}',
        after_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_review_events_txn
    ON review_events(bank_txn_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_review_events_update
    BEFORE UPDATE ON review_events
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: review_events is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_review_events_delete
    BEFORE DELETE ON review_events
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: review_events is append-only.');
    END
    """,
    # 9. rules (mutable, versioned client-specific categorization rules)
    """
    CREATE TABLE IF NOT EXISTS rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pattern TEXT NOT NULL,
        match_type TEXT NOT NULL DEFAULT 'contains'
            CHECK (match_type IN ('exact', 'startswith', 'contains', 'regex')),
        target_account_code TEXT NOT NULL REFERENCES accounts(code),
        vendor_id INTEGER REFERENCES vendors(id),
        auto_approve INTEGER NOT NULL DEFAULT 0 CHECK (auto_approve IN (0, 1)),
        priority INTEGER NOT NULL DEFAULT 100,
        active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
        hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
        version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rules_active_priority
    ON rules(active, priority)
    """,
    # 10. entry_links (append-only JE <-> bank_txn / source_document / vendor lineage)
    """
    CREATE TABLE IF NOT EXISTS entry_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
        bank_txn_id INTEGER REFERENCES bank_txns(id),
        source_document_id INTEGER REFERENCES source_documents(id),
        vendor_id INTEGER REFERENCES vendors(id),
        link_type TEXT NOT NULL DEFAULT 'bank_post',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_entry_links_entry
    ON entry_links(entry_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_entry_links_bank_txn
    ON entry_links(bank_txn_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_entry_links_vendor
    ON entry_links(vendor_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_entry_links_update
    BEFORE UPDATE ON entry_links
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: entry_links is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_entry_links_delete
    BEFORE DELETE ON entry_links
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: entry_links is append-only.');
    END
    """,
    # 11. recon_statements (mutable while draft; frozen once reconciled)
    """
    CREATE TABLE IF NOT EXISTS recon_statements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_account_id INTEGER NOT NULL REFERENCES bank_accounts(id),
        batch_id INTEGER REFERENCES import_batches(id),
        period_start TEXT NOT NULL,
        period_end TEXT NOT NULL,
        opening_cents INTEGER NOT NULL,
        closing_cents INTEGER NOT NULL,
        deposits_in_transit_cents INTEGER NOT NULL DEFAULT 0,
        outstanding_checks_cents INTEGER NOT NULL DEFAULT 0,
        timing_items_json TEXT NOT NULL DEFAULT '[]',
        gl_closing_cents INTEGER NOT NULL,
        variance_cents INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'reconciled')),
        head_hash TEXT NOT NULL DEFAULT '',
        reconciled_by TEXT NOT NULL DEFAULT '',
        prepared_by TEXT NOT NULL DEFAULT '',
        prepared_at TEXT NOT NULL DEFAULT '',
        reviewed_by TEXT NOT NULL DEFAULT '',
        reviewed_at TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        reconciled_at TEXT NOT NULL DEFAULT '',
        UNIQUE(bank_account_id, period_start, period_end)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_reconciled_statement_update
    BEFORE UPDATE ON recon_statements
    WHEN OLD.status = 'reconciled'
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: reconciled statement is immutable.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_reconciled_statement_delete
    BEFORE DELETE ON recon_statements
    WHEN OLD.status = 'reconciled'
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: reconciled statement cannot be deleted.');
    END
    """,
    # 12. period_locks (append-only lock/reopen log + journal_entries hard lock trigger)
    """
    CREATE TABLE IF NOT EXISTS period_locks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL CHECK (event_type IN ('soft_lock', 'hard_lock', 'reopen')),
        lock_through_date TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'cpa',
        tb_digest TEXT NOT NULL DEFAULT '',
        head_hash TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_period_locks_update
    BEFORE UPDATE ON period_locks
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: period_locks is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_period_locks_delete
    BEFORE DELETE ON period_locks
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: period_locks is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS enforce_hard_period_lock
    BEFORE INSERT ON journal_entries
    WHEN EXISTS (
        SELECT 1 FROM period_locks h
        WHERE h.event_type = 'hard_lock'
          AND NEW.entry_date <= h.lock_through_date
          AND NOT EXISTS (
              SELECT 1 FROM period_locks r
              WHERE r.event_type = 'reopen'
                AND r.id > h.id
                AND r.lock_through_date <= h.lock_through_date
          )
    )
    BEGIN
        SELECT RAISE(ABORT, 'Period lock violation: cannot post journal entry on or before active hard_lock date.');
    END
    """,
    # 13. account_tax_map (Schedule C / tax-line & deductibility mapping outside v2 hash)
    """
    CREATE TABLE IF NOT EXISTS account_tax_map (
        account_code TEXT PRIMARY KEY REFERENCES accounts(code),
        tax_form TEXT NOT NULL DEFAULT 'sched_c',
        tax_line TEXT NOT NULL,
        report_section TEXT NOT NULL,
        cash_flow_section TEXT NOT NULL DEFAULT 'operating',
        deductibility_bps INTEGER NOT NULL DEFAULT 10000
            CHECK (deductibility_bps BETWEEN 0 AND 10000),
        track_1099 INTEGER NOT NULL DEFAULT 0 CHECK (track_1099 IN (0, 1))
    )
    """,
    # 14. tax_profile & est_tax_payments
    """
    CREATE TABLE IF NOT EXISTS tax_profile (
        tax_year INTEGER PRIMARY KEY,
        entity_type TEXT NOT NULL DEFAULT 'schedule_c',
        filing_status TEXT NOT NULL DEFAULT 'single',
        accounting_basis TEXT NOT NULL DEFAULT 'cash',
        prior_year_tax_cents INTEGER NOT NULL DEFAULT 0,
        prior_year_agi_cents INTEGER NOT NULL DEFAULT 0,
        w2_wages_cents INTEGER NOT NULL DEFAULT 0,
        is_sstb INTEGER DEFAULT 0 CHECK (is_sstb IS NULL OR is_sstb IN (0, 1)),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS est_tax_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tax_year INTEGER NOT NULL,
        quarter INTEGER NOT NULL CHECK (quarter IN (1, 2, 3, 4)),
        paid_date TEXT NOT NULL,
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        jurisdiction TEXT NOT NULL DEFAULT 'federal',
        reference TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    # 15. llm_runs (append-only local LLM classifier audit cache)
    """
    CREATE TABLE IF NOT EXISTS llm_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        input_hash TEXT NOT NULL,
        model_id TEXT NOT NULL,
        prompt_version TEXT NOT NULL,
        task_type TEXT NOT NULL,
        output_json TEXT NOT NULL,
        latency_ms INTEGER NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_llm_runs_lookup
    ON llm_runs(input_hash, model_id, prompt_version, task_type)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_llm_runs_update
    BEFORE UPDATE ON llm_runs
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: llm_runs is append-only.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_llm_runs_delete
    BEFORE DELETE ON llm_runs
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: llm_runs is append-only.');
    END
    """,
    # 16. receipt_attachments (v0.4.0 receipt drop & exact-cent matching metadata)
    """
    CREATE TABLE IF NOT EXISTS receipt_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_document_id INTEGER NOT NULL REFERENCES source_documents(id),
        bank_txn_id INTEGER REFERENCES bank_txns(id),
        entry_id INTEGER REFERENCES journal_entries(id),
        receipt_date TEXT NOT NULL DEFAULT '',
        amount_cents INTEGER,
        vendor_hint TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        matched_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_receipt_attachments_bank_txn
    ON receipt_attachments(bank_txn_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_receipt_attachments_entry
    ON receipt_attachments(entry_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_receipt_attachments_amount
    ON receipt_attachments(amount_cents)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_posted_receipt_attachment_delete
    BEFORE DELETE ON receipt_attachments
    WHEN OLD.entry_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM journal_entries
          WHERE reverses_entry_id = OLD.entry_id
      )
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: posted receipt_attachments cannot be deleted unless the linked journal entry has been reversed.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS prevent_posted_receipt_attachment_update
    BEFORE UPDATE ON receipt_attachments
    WHEN OLD.entry_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM journal_entries
          WHERE reverses_entry_id = OLD.entry_id
      )
    BEGIN
        SELECT RAISE(ABORT, 'NoCRUD violation: posted receipt_attachments cannot be modified unless the linked journal entry has been reversed.');
    END
    """,
    # 17. client_qa (durable cross-period client Q&A history)
    """
    CREATE TABLE IF NOT EXISTS client_qa (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_txn_id INTEGER REFERENCES bank_txns(id),
        payee_key TEXT NOT NULL,
        question TEXT,
        client_answer TEXT NOT NULL,
        suggested_account_code TEXT,
        promoted_rule_id INTEGER REFERENCES rules(id),
        source_filename TEXT,
        tax_year INTEGER,
        imported_by TEXT NOT NULL DEFAULT 'cpa',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_client_qa_payee_key
    ON client_qa(payee_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_client_qa_bank_txn
    ON client_qa(bank_txn_id)
    """,
)


def _ensure_column(con: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    """Idempotently add an additive column to an existing sidecar table."""
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def has_signoff_columns(con: sqlite3.Connection, table: str = "txn_review") -> bool:
    """Read-only check whether v0.5.0 two-step sign-off columns exist on `table`."""
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    return {"prepared_by", "prepared_at", "reviewed_by", "reviewed_at"}.issubset(cols)


def has_recon_timing_columns(con: sqlite3.Connection) -> bool:
    """Read-only check whether accrual bank-rec DIT/outstanding-check columns exist on `recon_statements`."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(recon_statements)").fetchall()}
    return {
        "deposits_in_transit_cents",
        "outstanding_checks_cents",
        "timing_items_json",
    }.issubset(cols)


def get_workspace_policy(con: sqlite3.Connection) -> Dict[str, Any]:
    """Read workspace workflow policies from `ext_meta` (strictly read-only)."""
    if not has_smb_schema(con):
        return {"require_two_step_signoff": False}
    rows = {
        r["key"]: r["value"]
        for r in con.execute(
            "SELECT key, value FROM ext_meta WHERE key IN ('require_two_step_signoff', 'policy_updated_by', 'policy_updated_at')"
        ).fetchall()
    }
    return {
        "require_two_step_signoff": rows.get("require_two_step_signoff", "0") == "1",
        "policy_updated_by": rows.get("policy_updated_by", ""),
        "policy_updated_at": rows.get("policy_updated_at", ""),
    }


def set_workspace_policy(
    db_path: Path,
    *,
    require_two_step_signoff: bool,
    actor: str = "cpa",
) -> Dict[str, Any]:
    """Update workspace sign-off policy in `ext_meta`."""
    from .ledger import _safe_rollback, _utc_now_iso, open_ledger

    if not isinstance(require_two_step_signoff, bool):
        raise ValueError("require_two_step_signoff must be a boolean.")
    actor_clean = str(actor).strip() or "cpa"
    now = _utc_now_iso()
    val = "1" if require_two_step_signoff else "0"

    con = open_ledger(db_path)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        con.execute(
            "INSERT OR REPLACE INTO ext_meta(key, value) VALUES ('require_two_step_signoff', ?)",
            (val,),
        )
        con.execute(
            "INSERT OR REPLACE INTO ext_meta(key, value) VALUES ('policy_updated_by', ?)",
            (actor_clean,),
        )
        con.execute(
            "INSERT OR REPLACE INTO ext_meta(key, value) VALUES ('policy_updated_at', ?)",
            (now,),
        )
        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    return {
        "require_two_step_signoff": require_two_step_signoff,
        "policy_updated_by": actor_clean,
        "policy_updated_at": now,
    }


def ensure_smb_schema(
    con: sqlite3.Connection,
    *,
    seed_schedule_c_tax_map: bool = False,
    seed_template: Optional[str] = None,
) -> None:
    """
    Apply all SMB v1 sidecar tables, indexes, and triggers to an open ledger connection.
    Safe to call inside an active `BEGIN IMMEDIATE` transaction (never uses executescript).
    """
    for stmt in SMB_DDL_STATEMENTS:
        con.execute(stmt)

    # Upgrade legacy `enforce_hard_period_lock` trigger so later-period reopens cannot
    # globally unlock earlier hard_locks.
    trig_row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='enforce_hard_period_lock'"
    ).fetchone()
    if trig_row and trig_row[0] and "r.lock_through_date <= h.lock_through_date" not in str(trig_row[0]):
        con.execute("DROP TRIGGER IF EXISTS enforce_hard_period_lock")
        con.execute(
            """
            CREATE TRIGGER enforce_hard_period_lock
            BEFORE INSERT ON journal_entries
            WHEN EXISTS (
                SELECT 1 FROM period_locks h
                WHERE h.event_type = 'hard_lock'
                  AND NEW.entry_date <= h.lock_through_date
                  AND NOT EXISTS (
                      SELECT 1 FROM period_locks r
                      WHERE r.event_type = 'reopen'
                        AND r.id > h.id
                        AND r.lock_through_date <= h.lock_through_date
                  )
            )
            BEGIN
                SELECT RAISE(ABORT, 'Period lock violation: cannot post journal entry on or before active hard_lock date.');
            END
            """
        )

    # Additive v0.5.0 migration for existing v0.3/v0.4 workspaces (safe inside BEGIN IMMEDIATE)
    _ensure_column(con, "txn_review", "prepared_by", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "txn_review", "prepared_at", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "txn_review", "reviewed_by", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "txn_review", "reviewed_at", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "recon_statements", "prepared_by", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "recon_statements", "prepared_at", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "recon_statements", "reviewed_by", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(con, "recon_statements", "reviewed_at", "TEXT NOT NULL DEFAULT ''")

    # Additive source-lineage provenance columns for bank_txns (safe inside BEGIN IMMEDIATE)
    _ensure_column(con, "bank_txns", "source_page", "INTEGER")
    _ensure_column(con, "bank_txns", "source_row_index", "INTEGER")

    # Additive review_note column for txn_review (safe inside BEGIN IMMEDIATE)
    _ensure_column(con, "txn_review", "review_note", "TEXT NOT NULL DEFAULT ''")

    # Additive accrual bank-rec timing columns for recon_statements (safe inside BEGIN IMMEDIATE)
    _ensure_column(con, "recon_statements", "deposits_in_transit_cents", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(con, "recon_statements", "outstanding_checks_cents", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(con, "recon_statements", "timing_items_json", "TEXT NOT NULL DEFAULT '[]'")

    con.execute(
        "INSERT OR IGNORE INTO ext_meta(key, value) VALUES ('smb_schema_version', ?)",
        (SMB_SCHEMA_VERSION,),
    )
    con.execute(
        "INSERT OR IGNORE INTO ext_meta(key, value) VALUES ('require_two_step_signoff', '0')"
    )

    tax_map_to_seed = None
    if seed_template is not None:
        tax_map_to_seed = get_default_tax_map_for_template(seed_template)
    elif seed_schedule_c_tax_map:
        tax_map_to_seed = DEFAULT_SCHEDULE_C_TAX_MAP

    if tax_map_to_seed:
        existing_codes = {
            r[0] for r in con.execute("SELECT code FROM accounts").fetchall()
        }
        for code, cfg in tax_map_to_seed.items():
            if code in existing_codes:
                con.execute(
                    """
                    INSERT OR IGNORE INTO account_tax_map(
                        account_code, tax_form, tax_line, report_section,
                        cash_flow_section, deductibility_bps, track_1099
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        code,
                        cfg["tax_form"],
                        cfg["tax_line"],
                        cfg["report_section"],
                        cfg["cash_flow_section"],
                        cfg["deductibility_bps"],
                        cfg["track_1099"],
                    ),
                )


def has_smb_schema(con: sqlite3.Connection) -> bool:
    """Return True if all SMB sidecar tables exist on `con`. Strictly read-only (safe on mode=ro)."""
    existing = {
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    return set(SMB_TABLES).issubset(existing)


def has_receipt_attachments_table(con: sqlite3.Connection) -> bool:
    """Return True if `receipt_attachments` sidecar table exists (strictly read-only)."""
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipt_attachments'"
        ).fetchone()
        is not None
    )


def has_client_qa_table(con: sqlite3.Connection) -> bool:
    """Return True if `client_qa` sidecar table exists (strictly read-only)."""
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_qa'"
        ).fetchone()
        is not None
    )


def get_fiscal_year_meta(con: sqlite3.Connection) -> Dict[str, Any]:
    """
    Read `fiscal_year_start`, `fiscal_year_end`, and `tax_year` from `ext_meta`
    (with `tax_profile` fallback for `tax_year`). Strictly read-only (safe on mode=ro).
    """
    if not has_smb_schema(con):
        return {
            "tax_year": None,
            "fiscal_year_start": None,
            "fiscal_year_end": None,
        }
    rows = {
        r["key"]: str(r["value"]).strip()
        for r in con.execute(
            "SELECT key, value FROM ext_meta WHERE key IN ('fiscal_year_start', 'fiscal_year_end', 'tax_year')"
        ).fetchall()
    }
    raw_ty = rows.get("tax_year", "")
    tax_year: Optional[int] = int(raw_ty) if raw_ty.isdigit() else None
    if tax_year is None:
        tp = con.execute(
            "SELECT tax_year FROM tax_profile ORDER BY tax_year DESC LIMIT 1"
        ).fetchone()
        if tp is not None:
            tax_year = int(tp["tax_year"])
    fy_start = rows.get("fiscal_year_start") or None
    fy_end = rows.get("fiscal_year_end") or None
    return {
        "tax_year": tax_year,
        "fiscal_year_start": fy_start,
        "fiscal_year_end": fy_end,
    }


def get_active_period_lock(con: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    """
    Return the effective active `period_locks` row as a dict, or None if no lock events exist
    or if the ledger predates SMB sidecar tables. Strictly read-only (safe on mode=ro).

    Precedence:
    1. Compute both `active_hard` (most recent un-reopened `hard_lock`) and
       `active_soft` (most recent un-reopened `soft_lock`).
    2. Return whichever has the greater `lock_through_date` (preferring `hard_lock`
       on tie), and always include `"active_hard_lock_through_date"` so callers can
       inspect both the latest active lock and any underlying active `hard_lock`.
    3. Otherwise, the most recent `period_locks` row (e.g., `reopen`).
    """
    has_table = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='period_locks'"
        ).fetchone()
        is not None
    )
    if not has_table:
        return None

    active_hard = con.execute(
        """
        SELECT h.id, h.event_type, h.lock_through_date, h.reason, h.actor,
               h.tb_digest, h.head_hash, h.created_at
        FROM period_locks h
        WHERE h.event_type = 'hard_lock'
          AND NOT EXISTS (
              SELECT 1 FROM period_locks r
              WHERE r.event_type = 'reopen'
                AND r.id > h.id
                AND r.lock_through_date <= h.lock_through_date
          )
        ORDER BY h.lock_through_date DESC, h.id DESC
        LIMIT 1
        """
    ).fetchone()

    active_soft = con.execute(
        """
        SELECT s.id, s.event_type, s.lock_through_date, s.reason, s.actor,
               s.tb_digest, s.head_hash, s.created_at
        FROM period_locks s
        WHERE s.event_type = 'soft_lock'
          AND NOT EXISTS (
              SELECT 1 FROM period_locks r
              WHERE r.event_type = 'reopen'
                AND r.id > s.id
                AND r.lock_through_date <= s.lock_through_date
          )
        ORDER BY s.lock_through_date DESC, s.id DESC
        LIMIT 1
        """
    ).fetchone()

    if active_hard is not None and active_soft is not None:
        if str(active_soft["lock_through_date"]) > str(active_hard["lock_through_date"]):
            row = active_soft
        else:
            row = active_hard
    else:
        row = active_hard or active_soft

    if row is None:
        row = con.execute(
            "SELECT id, event_type, lock_through_date, reason, actor, tb_digest, head_hash, created_at "
            "FROM period_locks ORDER BY id DESC LIMIT 1"
        ).fetchone()

    if not row:
        return None
    return {
        "id": row["id"],
        "event_type": row["event_type"],
        "lock_through_date": row["lock_through_date"],
        "active_hard_lock_through_date": (
            active_hard["lock_through_date"] if active_hard is not None else None
        ),
        "reason": row["reason"],
        "actor": row["actor"],
        "tb_digest": row["tb_digest"],
        "head_hash": row["head_hash"],
        "created_at": row["created_at"],
    }


def _verify_chain_on_con(con: sqlite3.Connection) -> Dict[str, Any]:
    """Verify the Schema v1/v2 journal hash chain using an already-open connection."""
    import hmac as _hmac

    from .ledger import (
        SCHEMA_VERSION,
        _active_hmac_key,
        _compute_entry_hash_v1,
        _key_fingerprint,
        _read_meta,
        compute_entry_hash,
    )

    meta = _read_meta(con)
    ver = meta.get("schema_version", "1")
    bound_mode = meta.get("chain_mode", "sha256")
    bound_fp = meta.get("key_fingerprint", "")
    key = _active_hmac_key(None)

    if key and (ver != SCHEMA_VERSION or bound_mode != "hmac-sha256"):
        return {
            "valid": False,
            "error": "HMAC key configured but ledger is not in Schema v2 hmac-sha256 mode (possible downgrade tampering).",
            "schema_version": int(ver) if str(ver).isdigit() else 0,
            "mode": bound_mode,
        }

    if ver == SCHEMA_VERSION and bound_mode == "hmac-sha256":
        if not key or not _hmac.compare_digest(
            _key_fingerprint(key).encode("ascii"),
            bound_fp.encode("ascii", errors="replace"),
        ):
            return {
                "valid": False,
                "error": "HMAC key missing or does not match ledger key fingerprint.",
            }

    funds_map = {
        r["code"]: (r["fund_type"], r["basis"])
        for r in con.execute("SELECT code, fund_type, basis FROM funds").fetchall()
    }
    accts_map = {
        r["code"]: (r["acct_type"], r["normal_side"], r["gasb34_class"])
        for r in con.execute(
            "SELECT code, acct_type, normal_side, gasb34_class FROM accounts"
        ).fetchall()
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
            lines.append(
                {
                    "account_code": r["account_code"],
                    "debit_cents": r["debit_cents"],
                    "credit_cents": r["credit_cents"],
                    "memo": r["memo"],
                    "acct_type": am[0],
                    "normal_side": am[1],
                    "gasb34_class": am[2],
                }
            )
        dr = sum(l["debit_cents"] for l in lines)
        cr = sum(l["credit_cents"] for l in lines)
        if dr != cr or dr <= 0:
            return {"valid": False, "error": f"Entry #{e['id']} unbalanced", "checked": e["id"]}

        if ver == "1":
            expected = _compute_entry_hash_v1(
                prev, e["entry_date"], e["fund_code"], e["description"], e["reference"], lines
            )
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
            return {
                "valid": False,
                "error": f"Hash chain mismatch at entry #{e['id']}",
                "checked": e["id"],
            }
        prev = expected

    return {
        "valid": True,
        "entries_verified": len(entries),
        "head_hash": prev[:16],
    }


def _compute_tb_digest_on_con(con: sqlite3.Connection, as_of: str) -> str:
    """Compute the deterministic integer-cent SHA-256 trial balance digest on `con`."""
    rows = con.execute(
        """
        SELECT a.code,
               SUM(jl.debit_cents) AS dr_cents,
               SUM(jl.credit_cents) AS cr_cents
        FROM journal_lines jl
        JOIN journal_entries je ON je.id = jl.entry_id
        JOIN accounts a ON a.code = jl.account_code
        WHERE je.entry_date <= ?
          AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')
        GROUP BY a.code
        ORDER BY a.code
        """,
        (as_of,),
    ).fetchall()

    tot_dr = 0
    tot_cr = 0
    accounts_list = []
    for r in rows:
        net = int(r["dr_cents"]) - int(r["cr_cents"])
        if net == 0:
            continue
        dr_bal = net if net > 0 else 0
        cr_bal = -net if net < 0 else 0
        tot_dr += dr_bal
        tot_cr += cr_bal
        accounts_list.append([r["code"], dr_bal, cr_bal])

    canonical_tb = json.dumps(
        {
            "as_of": as_of,
            "accounts": accounts_list,
            "total_debit_cents": tot_dr,
            "total_credit_cents": tot_cr,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical_tb).hexdigest()


def set_period_lock(
    db_path: Path,
    event_type: str,
    lock_through_date: str,
    reason: str,
    actor: str = "cpa",
) -> Dict[str, Any]:
    """
    Append an immutable `soft_lock`, `hard_lock`, or `reopen` event to `period_locks`,
    recording a deterministic integer-cent SHA-256 `tb_digest` and the verified ledger
    `head_hash` inside a single `BEGIN IMMEDIATE` transaction (no TOCTOU window).
    """
    from .ledger import (
        _safe_rollback,
        _utc_now_iso,
        open_ledger,
        validate_iso_date,
    )

    etype = str(event_type).strip().lower()
    if etype not in VALID_PERIOD_LOCK_EVENTS:
        raise ValueError(
            f"Invalid event_type {event_type!r}. Choose from: {sorted(VALID_PERIOD_LOCK_EVENTS)}"
        )
    ldate = validate_iso_date(lock_through_date, "lock_through_date")
    reason_clean = str(reason).strip()
    if not reason_clean:
        raise ValueError("reason is required for period lock/reopen events.")
    actor_clean = str(actor).strip() or "cpa"

    con = open_ledger(db_path)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        chain = _verify_chain_on_con(con)
        if not chain.get("valid"):
            raise ValueError(
                f"Cannot record period lock on invalid hash chain: {chain.get('error', 'unknown error')}"
            )
        head_hash = str(chain.get("head_hash", "GENESIS"))
        tb_digest = _compute_tb_digest_on_con(con, ldate)
        created_at = _utc_now_iso()

        cur = con.execute(
            """
            INSERT INTO period_locks(
                event_type, lock_through_date, reason, actor, tb_digest, head_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (etype, ldate, reason_clean, actor_clean, tb_digest, head_hash, created_at),
        )
        lock_id = cur.lastrowid
        con.execute("COMMIT")
        in_tx = False
        return {
            "id": lock_id,
            "event_type": etype,
            "lock_through_date": ldate,
            "reason": reason_clean,
            "actor": actor_clean,
            "tb_digest": tb_digest,
            "head_hash": head_hash,
            "created_at": created_at,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()
