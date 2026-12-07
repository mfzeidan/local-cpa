"""
Statement reconciliation & immutable sign-off for LocalCPA v0.3+.

Non-negotiable accounting invariants:
- Zero floating-point math on money (100% exact integer cents).
- Zero reconciliation plugs: `finalize_reconciliation` refuses unless
  `variance_cents == 0`, `unposted_txn_count == 0`, and `verify_chain()["valid"] == True`.
- Asset vs. Credit-Card Liability balance conventions match `workspaces.add_bank_account`:
    * `checking` / `savings` (`ASSET`): `SUM(debit_cents - credit_cents)` for `entry_date <= as_of`
    * `credit_card` (`LIABILITY`): `SUM(credit_cents - debit_cents)` for `entry_date <= as_of`
- Reconciled rows in `recon_statements` are permanently frozen by SQLite triggers and bind
  the verified ledger `head_hash` at sign-off.
"""
from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import (
    _safe_rollback,
    _utc_now_iso,
    validate_iso_date,
    verify_chain,
)
from .schema_smb import (
    ensure_smb_schema,
    get_workspace_policy,
    has_recon_timing_columns,
    has_signoff_columns,
    has_smb_schema,
)
from .workspaces import (
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)


def adjusted_statement_closing_cents(
    kind: str,
    closing_cents: int,
    dit_cents: int = 0,
    oc_cents: int = 0,
) -> int:
    """
    Compute adjusted statement closing balance in exact integer cents.
    - Asset bank accounts (`checking` / `savings`):
        `closing_cents + dit_cents - oc_cents`
    - Liability credit-card accounts (`credit_card`):
        `closing_cents - dit_cents + oc_cents`
      (payments/credits in transit reduce liability; pending/unposted charges increase it).
    """
    if str(kind or "").lower() == "credit_card":
        return int(closing_cents) - int(dit_cents) + int(oc_cents)
    return int(closing_cents) + int(dit_cents) - int(oc_cents)


def _validate_int_not_bool(val: Any, field: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field} must be an integer (exact cents), got {val!r}")
    return val


def _validate_timing_items(
    items: Optional[List[Dict[str, Any]]],
    field: str,
) -> Tuple[int, List[Dict[str, Any]]]:
    """
    Validate a list of bank-rec timing items (deposits-in-transit or outstanding checks).
    Each item must have a non-negative integer `amount_cents`, at least one of
    `description` or `ref`, and an optional ISO `YYYY-MM-DD` `date`.
    """
    if items is None:
        return 0, []
    if not isinstance(items, (list, tuple)):
        raise ValueError(f"{field} must be a list of dicts, got {type(items).__name__}")

    item_type = (
        "deposit_in_transit"
        if field == "deposits_in_transit"
        else "outstanding_check"
    )
    total_cents = 0
    normalized: List[Dict[str, Any]] = []
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValueError(f"{field}[{idx}] must be a dict, got {type(raw).__name__}")
        amt = _validate_int_not_bool(raw.get("amount_cents"), f"{field}[{idx}].amount_cents")
        if amt < 0:
            raise ValueError(f"{field}[{idx}].amount_cents must be non-negative, got {amt}")
        desc = str(raw.get("description") or "").strip()
        ref = str(raw.get("ref") or "").strip()
        if not desc and not ref:
            raise ValueError(f"{field}[{idx}] requires a non-empty 'description' or 'ref'.")
        raw_date = raw.get("date")
        if raw_date is not None and str(raw_date).strip():
            dt = validate_iso_date(str(raw_date).strip(), f"{field}[{idx}].date")
        else:
            dt = ""
        total_cents += amt
        normalized.append(
            {
                "type": item_type,
                "amount_cents": amt,
                "description": desc,
                "ref": ref,
                "date": dt,
            }
        )
    return total_cents, normalized


def _day_before(iso_date: str) -> str:
    return (datetime.date.fromisoformat(iso_date) - datetime.timedelta(days=1)).isoformat()


def _fetch_bank_account(con: sqlite3.Connection, bank_account_id: int) -> sqlite3.Row:
    row = con.execute(
        """
        SELECT b.id, b.account_code, a.name AS account_name, b.institution, b.last4, b.kind
        FROM bank_accounts b
        JOIN accounts a ON a.code = b.account_code
        WHERE b.id = ?
        """,
        (bank_account_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"bank_account_id {bank_account_id} not found.")
    return row


def _validate_batch_for_account(
    con: sqlite3.Connection, batch_id: Optional[int], bank_account_id: int
) -> Optional[int]:
    if batch_id is None:
        return None
    bid = _validate_int_not_bool(batch_id, "batch_id")
    row = con.execute(
        "SELECT id, bank_account_id FROM import_batches WHERE id = ?",
        (bid,),
    ).fetchone()
    if row is None:
        raise ValueError(f"import_batch #{bid} not found.")
    if int(row["bank_account_id"]) != bank_account_id:
        raise ValueError(
            f"import_batch #{bid} belongs to bank_account #{row['bank_account_id']}, "
            f"not bank_account #{bank_account_id}."
        )
    return bid


def _gl_balance_cents(
    con: sqlite3.Connection, account_code: str, kind: str, as_of_date: str
) -> int:
    row = con.execute(
        """
        SELECT COALESCE(SUM(jl.debit_cents), 0) AS dr,
               COALESCE(SUM(jl.credit_cents), 0) AS cr
        FROM journal_lines jl
        JOIN journal_entries je ON je.id = jl.entry_id
        WHERE jl.account_code = ? AND je.entry_date <= ?
        """,
        (account_code, as_of_date),
    ).fetchone()
    dr = int(row["dr"])
    cr = int(row["cr"])
    if kind == "credit_card":
        return cr - dr
    return dr - cr


def _compute_metrics_on_con(
    con: sqlite3.Connection,
    bank_account_id: int,
    *,
    p_start: str,
    p_end: str,
    opening_cents: int,
    closing_cents: int,
    batch_id: Optional[int],
    chain_valid: bool,
    head_hash: str,
    chain_error: str = "",
    deposits_in_transit: Optional[List[Dict[str, Any]]] = None,
    outstanding_checks: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    bank_row = _fetch_bank_account(con, bank_account_id)
    valid_batch_id = _validate_batch_for_account(con, batch_id, bank_account_id)
    dit_total_cents, norm_dit = _validate_timing_items(deposits_in_transit, "deposits_in_transit")
    oc_total_cents, norm_oc = _validate_timing_items(outstanding_checks, "outstanding_checks")
    timing_items = norm_dit + norm_oc
    timing_items_json = json.dumps(timing_items, sort_keys=True)

    account_code = str(bank_row["account_code"])
    kind = str(bank_row["kind"])

    gl_opening_cents = _gl_balance_cents(con, account_code, kind, _day_before(p_start))
    gl_closing_cents = _gl_balance_cents(con, account_code, kind, p_end)

    period_row = con.execute(
        """
        SELECT COALESCE(SUM(jl.debit_cents), 0) AS dr,
               COALESCE(SUM(jl.credit_cents), 0) AS cr
        FROM journal_lines jl
        JOIN journal_entries je ON je.id = jl.entry_id
        WHERE jl.account_code = ?
          AND je.entry_date >= ?
          AND je.entry_date <= ?
        """,
        (account_code, p_start, p_end),
    ).fetchone()
    period_dr = int(period_row["dr"])
    period_cr = int(period_row["cr"])

    txn_counts = con.execute(
        """
        SELECT COUNT(*) AS total_cnt,
               COALESCE(SUM(CASE WHEN tr.status = 'posted' THEN 1 ELSE 0 END), 0) AS posted_cnt,
               COALESCE(SUM(CASE WHEN tr.status = 'excluded_dup' THEN 1 ELSE 0 END), 0) AS excluded_cnt,
               COALESCE(SUM(CASE WHEN COALESCE(tr.status, 'needs_review') NOT IN ('posted', 'excluded_dup') THEN 1 ELSE 0 END), 0) AS unposted_cnt
        FROM bank_txns bt
        LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
        WHERE bt.bank_account_id = ?
          AND bt.txn_date >= ?
          AND bt.txn_date <= ?
        """,
        (bank_account_id, p_start, p_end),
    ).fetchone()

    total_txn_count = int(txn_counts["total_cnt"])
    posted_txn_count = int(txn_counts["posted_cnt"])
    excluded_dup_count = int(txn_counts["excluded_cnt"])
    unposted_txn_count = int(txn_counts["unposted_cnt"])

    adjusted_bank_closing_cents = adjusted_statement_closing_cents(
        kind, closing_cents, dit_total_cents, oc_total_cents
    )
    variance_cents = adjusted_bank_closing_cents - gl_closing_cents

    has_timing_cols = has_recon_timing_columns(con)
    if has_timing_cols:
        prior_finalized = con.execute(
            """
            SELECT id, period_end, closing_cents,
                   deposits_in_transit_cents, outstanding_checks_cents
            FROM recon_statements
            WHERE bank_account_id = ?
              AND status = 'reconciled'
              AND period_end < ?
            ORDER BY period_end DESC
            LIMIT 1
            """,
            (bank_account_id, p_start),
        ).fetchone()
    else:
        prior_finalized = con.execute(
            """
            SELECT id, period_end, closing_cents
            FROM recon_statements
            WHERE bank_account_id = ?
              AND status = 'reconciled'
              AND period_end < ?
            ORDER BY period_end DESC
            LIMIT 1
            """,
            (bank_account_id, p_start),
        ).fetchone()

    has_prior_reconciliation = prior_finalized is not None
    prior_closing_cents = (
        int(prior_finalized["closing_cents"]) if has_prior_reconciliation else None
    )
    prior_dit_cents = (
        int(prior_finalized["deposits_in_transit_cents"] or 0)
        if (has_prior_reconciliation and has_timing_cols)
        else 0
    )
    prior_oc_cents = (
        int(prior_finalized["outstanding_checks_cents"] or 0)
        if (has_prior_reconciliation and has_timing_cols)
        else 0
    )

    if has_prior_reconciliation:
        adjusted_opening_cents = adjusted_statement_closing_cents(
            kind, opening_cents, prior_dit_cents, prior_oc_cents
        )
        opening_variance_cents = adjusted_opening_cents - gl_opening_cents
        statement_opening_continuity_blocks = opening_cents != prior_closing_cents
        gl_opening_continuity_blocks = (
            adjusted_statement_closing_cents(
                kind, int(prior_closing_cents), prior_dit_cents, prior_oc_cents
            )
            != gl_opening_cents
        )
        opening_variance_blocks = (
            statement_opening_continuity_blocks
            or gl_opening_continuity_blocks
            or opening_variance_cents != 0
        )
    else:
        opening_variance_cents = opening_cents - gl_opening_cents
        statement_opening_continuity_blocks = False
        gl_opening_continuity_blocks = False
        opening_variance_blocks = False

    blocking_reasons: List[str] = []
    if not chain_valid:
        blocking_reasons.append(
            f"Ledger hash chain verification failed: {chain_error or 'invalid chain'}"
        )
    if unposted_txn_count > 0:
        blocking_reasons.append(
            f"{unposted_txn_count} unposted bank transaction(s) remain in period {p_start}..{p_end}."
        )
    if statement_opening_continuity_blocks:
        blocking_reasons.append(
            f"Opening balance variance: statement opening ({opening_cents} cents) does not match "
            f"prior finalized reconciliation closing ({prior_closing_cents} cents through "
            f"{prior_finalized['period_end']}); resolve prior-period discrepancy before finalizing."
        )
    elif opening_variance_blocks:
        blocking_reasons.append(
            f"Opening balance variance is {opening_variance_cents} cents "
            f"(statement opening={opening_cents}, prior DIT={prior_dit_cents}, "
            f"prior OC={prior_oc_cents}, GL opening={gl_opening_cents} as of {_day_before(p_start)} "
            f"after prior finalized reconciliation through {prior_finalized['period_end']}); "
            "resolve prior-period discrepancy before finalizing."
        )
    if variance_cents != 0:
        blocking_reasons.append(
            f"Reconciliation variance is {variance_cents} cents "
            f"(statement closing={closing_cents}, DIT={dit_total_cents}, "
            f"outstanding checks={oc_total_cents}, adjusted bank closing={adjusted_bank_closing_cents}, "
            f"GL closing={gl_closing_cents}); zero plugs allowed."
        )

    can_reconcile = (
        variance_cents == 0
        and unposted_txn_count == 0
        and chain_valid
        and not opening_variance_blocks
    )

    return {
        "bank_account_id": bank_account_id,
        "account_code": account_code,
        "account_name": bank_row["account_name"],
        "institution": bank_row["institution"],
        "last4": bank_row["last4"],
        "kind": kind,
        "batch_id": valid_batch_id,
        "period_start": p_start,
        "period_end": p_end,
        "opening_cents": opening_cents,
        "closing_cents": closing_cents,
        "deposits_in_transit_cents": dit_total_cents,
        "outstanding_checks_cents": oc_total_cents,
        "adjusted_bank_closing_cents": adjusted_bank_closing_cents,
        "deposits_in_transit": norm_dit,
        "outstanding_checks": norm_oc,
        "timing_items": timing_items,
        "timing_items_json": timing_items_json,
        "gl_opening_cents": gl_opening_cents,
        "gl_closing_cents": gl_closing_cents,
        "opening_variance_cents": opening_variance_cents,
        "variance_cents": variance_cents,
        "period_debit_cents": period_dr,
        "period_credit_cents": period_cr,
        "total_txn_count": total_txn_count,
        "posted_txn_count": posted_txn_count,
        "excluded_dup_count": excluded_dup_count,
        "unposted_txn_count": unposted_txn_count,
        "chain_valid": chain_valid,
        "head_hash": head_hash,
        "can_reconcile": can_reconcile,
        "blocking_reasons": blocking_reasons,
    }


def _validate_recon_inputs(
    bank_account_id: int,
    period_start: str,
    period_end: str,
    opening_cents: int,
    closing_cents: int,
) -> tuple[int, str, str, int, int]:
    ba_id = _validate_int_not_bool(bank_account_id, "bank_account_id")
    p_start = validate_iso_date(period_start, "period_start")
    p_end = validate_iso_date(period_end, "period_end")
    if p_start > p_end:
        raise ValueError(
            f"period_start ({p_start}) must be on or before period_end ({p_end})."
        )
    o_cents = _validate_int_not_bool(opening_cents, "opening_cents")
    c_cents = _validate_int_not_bool(closing_cents, "closing_cents")
    return ba_id, p_start, p_end, o_cents, c_cents


def compute_reconciliation(
    slug: str,
    bank_account_id: int,
    *,
    period_start: str,
    period_end: str,
    opening_cents: int,
    closing_cents: int,
    batch_id: Optional[int] = None,
    deposits_in_transit: Optional[List[Dict[str, Any]]] = None,
    outstanding_checks: Optional[List[Dict[str, Any]]] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Read-only reconciliation check comparing statement balances against GL balances
    and confirming every statement row in `[period_start, period_end]` is posted or
    explicitly excluded, with a verified ledger hash chain.
    """
    ba_id, p_start, p_end, o_cents, c_cents = _validate_recon_inputs(
        bank_account_id, period_start, period_end, opening_cents, closing_cents
    )
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    chain = verify_chain(paths.books_db)
    chain_valid = bool(chain.get("valid"))
    head_hash = str(chain.get("head_hash", "GENESIS"))
    chain_error = str(chain.get("error", ""))

    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            raise ValueError(f"Workspace '{slug}' does not have SMB sidecar schema initialized.")
        return _compute_metrics_on_con(
            con,
            ba_id,
            p_start=p_start,
            p_end=p_end,
            opening_cents=o_cents,
            closing_cents=c_cents,
            batch_id=batch_id,
            chain_valid=chain_valid,
            head_hash=head_hash,
            chain_error=chain_error,
            deposits_in_transit=deposits_in_transit,
            outstanding_checks=outstanding_checks,
        )
    finally:
        con.close()


def save_draft_reconciliation(
    slug: str,
    bank_account_id: int,
    *,
    period_start: str,
    period_end: str,
    opening_cents: int,
    closing_cents: int,
    batch_id: Optional[int] = None,
    reconciled_by: str = "cpa",
    prepared_by: Optional[str] = None,
    note: str = "",
    deposits_in_transit: Optional[List[Dict[str, Any]]] = None,
    outstanding_checks: Optional[List[Dict[str, Any]]] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Save or update a draft reconciliation record in `recon_statements`.
    Refuses if this `(bank_account_id, period_start, period_end)` is already finalized.
    """
    ba_id, p_start, p_end, o_cents, c_cents = _validate_recon_inputs(
        bank_account_id, period_start, period_end, opening_cents, closing_cents
    )
    actor_clean = str(prepared_by if prepared_by is not None else reconciled_by).strip() or "cpa"
    note_clean = str(note).strip()
    now = _utc_now_iso()

    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    chain = verify_chain(paths.books_db)
    chain_valid = bool(chain.get("valid"))
    head_hash = str(chain.get("head_hash", "GENESIS"))
    chain_error = str(chain.get("error", ""))

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        metrics = _compute_metrics_on_con(
            con,
            ba_id,
            p_start=p_start,
            p_end=p_end,
            opening_cents=o_cents,
            closing_cents=c_cents,
            batch_id=batch_id,
            chain_valid=chain_valid,
            head_hash=head_hash,
            chain_error=chain_error,
            deposits_in_transit=deposits_in_transit,
            outstanding_checks=outstanding_checks,
        )

        existing = con.execute(
            """
            SELECT id, status FROM recon_statements
            WHERE bank_account_id = ? AND period_start = ? AND period_end = ?
            """,
            (ba_id, p_start, p_end),
        ).fetchone()
        if existing is not None and existing["status"] == "reconciled":
            raise ValueError(
                f"Reconciliation for bank_account #{ba_id} ({p_start}..{p_end}) is already reconciled and immutable."
            )

        if existing is not None:
            recon_id = int(existing["id"])
            con.execute(
                """
                UPDATE recon_statements
                SET batch_id = ?,
                    opening_cents = ?,
                    closing_cents = ?,
                    deposits_in_transit_cents = ?,
                    outstanding_checks_cents = ?,
                    timing_items_json = ?,
                    gl_closing_cents = ?,
                    variance_cents = ?,
                    status = 'draft',
                    head_hash = ?,
                    reconciled_by = ?,
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = '',
                    reviewed_at = '',
                    note = ?,
                    reconciled_at = ''
                WHERE id = ?
                """,
                (
                    metrics["batch_id"],
                    o_cents,
                    c_cents,
                    metrics["deposits_in_transit_cents"],
                    metrics["outstanding_checks_cents"],
                    metrics["timing_items_json"],
                    metrics["gl_closing_cents"],
                    metrics["variance_cents"],
                    head_hash,
                    actor_clean,
                    actor_clean,
                    now,
                    note_clean,
                    recon_id,
                ),
            )
        else:
            cur = con.execute(
                """
                INSERT INTO recon_statements(
                    bank_account_id, batch_id, period_start, period_end,
                    opening_cents, closing_cents,
                    deposits_in_transit_cents, outstanding_checks_cents, timing_items_json,
                    gl_closing_cents, variance_cents,
                    status, head_hash, reconciled_by, prepared_by, prepared_at,
                    reviewed_by, reviewed_at, note, reconciled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, '', '', ?, '')
                """,
                (
                    ba_id,
                    metrics["batch_id"],
                    p_start,
                    p_end,
                    o_cents,
                    c_cents,
                    metrics["deposits_in_transit_cents"],
                    metrics["outstanding_checks_cents"],
                    metrics["timing_items_json"],
                    metrics["gl_closing_cents"],
                    metrics["variance_cents"],
                    head_hash,
                    actor_clean,
                    actor_clean,
                    now,
                    note_clean,
                ),
            )
            recon_id = int(cur.lastrowid)

        con.execute("COMMIT")
        in_tx = False
        return {
            "id": recon_id,
            "status": "draft",
            "reconciled_by": actor_clean,
            "prepared_by": actor_clean,
            "prepared_at": now,
            "reviewed_by": "",
            "reviewed_at": "",
            "note": note_clean,
            "reconciled_at": "",
            **metrics,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def signoff_reconciliation(
    slug: str,
    bank_account_id: int,
    *,
    period_start: str,
    period_end: str,
    reviewer: str,
    note: str = "",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Record independent Reviewer sign-off on a draft statement reconciliation.
    Enforces segregation of duties: `reviewer` must be distinct from `prepared_by`.
    """
    ba_id = _validate_int_not_bool(bank_account_id, "bank_account_id")
    p_start = validate_iso_date(period_start, "period_start")
    p_end = validate_iso_date(period_end, "period_end")
    reviewer_clean = str(reviewer or "").strip()
    if not reviewer_clean:
        raise ValueError("reviewer name is required for reconciliation sign-off.")
    note_clean = str(note or "").strip()

    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    chain = verify_chain(paths.books_db)
    if not chain.get("valid"):
        raise ValueError(f"Cannot sign off reconciliation: ledger hash chain invalid ({chain.get('error')}).")
    signoff_head_hash = str(chain.get("head_hash") or "")

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        existing = con.execute(
            """
            SELECT id, status, batch_id, opening_cents, closing_cents, gl_closing_cents,
                   variance_cents, prepared_by, prepared_at, note
            FROM recon_statements
            WHERE bank_account_id = ? AND period_start = ? AND period_end = ?
            """,
            (ba_id, p_start, p_end),
        ).fetchone()
        if existing is None:
            raise ValueError(
                f"No draft reconciliation found for bank_account #{ba_id} ({p_start}..{p_end}). "
                "Save a draft reconciliation first."
            )
        if existing["status"] == "reconciled":
            raise ValueError(
                f"Reconciliation for bank_account #{ba_id} ({p_start}..{p_end}) is already reconciled and immutable."
            )
        if int(existing["variance_cents"]) != 0:
            raise ValueError(
                f"Cannot sign off draft reconciliation with non-zero variance ({int(existing['variance_cents'])} cents)."
            )
        prep = str(existing["prepared_by"] or "").strip()
        if prep and prep.lower() == reviewer_clean.lower():
            raise ValueError(
                f"Segregation of duties violation: reviewer ({reviewer_clean!r}) must be distinct from preparer ({prep!r})."
            )

        now = _utc_now_iso()
        merged_note = note_clean or str(existing["note"] or "")
        con.execute(
            """
            UPDATE recon_statements
            SET reviewed_by = ?,
                reviewed_at = ?,
                head_hash = ?,
                note = ?
            WHERE id = ?
            """,
            (reviewer_clean, now, signoff_head_hash, merged_note, int(existing["id"])),
        )
        con.execute("COMMIT")
        in_tx = False
        return {
            "id": int(existing["id"]),
            "bank_account_id": ba_id,
            "period_start": p_start,
            "period_end": p_end,
            "status": "draft",
            "prepared_by": prep,
            "prepared_at": str(existing["prepared_at"] or ""),
            "reviewed_by": reviewer_clean,
            "reviewed_at": now,
            "note": merged_note,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def finalize_reconciliation(
    slug: str,
    bank_account_id: int,
    *,
    period_start: str,
    period_end: str,
    opening_cents: int,
    closing_cents: int,
    batch_id: Optional[int] = None,
    reconciled_by: str = "cpa",
    note: str = "",
    deposits_in_transit: Optional[List[Dict[str, Any]]] = None,
    outstanding_checks: Optional[List[Dict[str, Any]]] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Finalize and permanently freeze a statement reconciliation in `recon_statements`
    (`status='reconciled'`, bound to verified ledger `head_hash`).

    Refuses with `ValueError` unless `can_reconcile` is True (zero variance, zero
    unposted transactions in period, and valid hash chain — zero plugs allowed).
    """
    ba_id, p_start, p_end, o_cents, c_cents = _validate_recon_inputs(
        bank_account_id, period_start, period_end, opening_cents, closing_cents
    )
    actor_clean = str(reconciled_by).strip() or "cpa"
    note_clean = str(note).strip()

    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    chain = verify_chain(paths.books_db)
    chain_valid = bool(chain.get("valid"))
    head_hash = str(chain.get("head_hash", "GENESIS"))
    chain_error = str(chain.get("error", ""))

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        # Re-check latest journal head hash inside the write lock so no concurrent post slipped in
        latest = con.execute(
            "SELECT entry_hash FROM journal_entries ORDER BY id DESC LIMIT 1"
        ).fetchone()
        locked_head = latest["entry_hash"][:16] if latest is not None else "GENESIS"
        if locked_head != head_hash:
            raise ValueError(
                "Ledger changed during reconciliation verification; retry finalize_reconciliation."
            )

        metrics = _compute_metrics_on_con(
            con,
            ba_id,
            p_start=p_start,
            p_end=p_end,
            opening_cents=o_cents,
            closing_cents=c_cents,
            batch_id=batch_id,
            chain_valid=chain_valid,
            head_hash=head_hash,
            chain_error=chain_error,
            deposits_in_transit=deposits_in_transit,
            outstanding_checks=outstanding_checks,
        )

        if not metrics["can_reconcile"]:
            raise ValueError(
                "Cannot finalize reconciliation: " + "; ".join(metrics["blocking_reasons"])
            )

        existing = con.execute(
            """
            SELECT id, status, batch_id, opening_cents, closing_cents,
                   deposits_in_transit_cents, outstanding_checks_cents, timing_items_json,
                   gl_closing_cents, head_hash, prepared_by, prepared_at, reviewed_by, reviewed_at
            FROM recon_statements
            WHERE bank_account_id = ? AND period_start = ? AND period_end = ?
            """,
            (ba_id, p_start, p_end),
        ).fetchone()
        if existing is not None and existing["status"] == "reconciled":
            raise ValueError(
                f"Reconciliation for bank_account #{ba_id} ({p_start}..{p_end}) is already reconciled and immutable."
            )

        policy = get_workspace_policy(con)
        now = _utc_now_iso()
        final_prepared_by = str(existing["prepared_by"] or "").strip() if existing is not None else actor_clean
        final_prepared_at = str(existing["prepared_at"] or "").strip() if existing is not None else now
        final_reviewed_by = str(existing["reviewed_by"] or "").strip() if existing is not None else ""
        final_reviewed_at = str(existing["reviewed_at"] or "").strip() if existing is not None else ""

        if policy.get("require_two_step_signoff", False):
            if existing is None or not final_prepared_by:
                raise ValueError(
                    "Two-step sign-off required by workspace policy: save a draft reconciliation "
                    "as preparer and have a distinct reviewer sign off before finalizing."
                )
            if not final_reviewed_by:
                if actor_clean.lower() == final_prepared_by.lower():
                    raise ValueError(
                        f"Two-step sign-off required: reconciliation prepared by {final_prepared_by!r} "
                        "cannot be finalized by the same actor without distinct reviewer sign-off."
                    )
                if (
                    int(existing["opening_cents"]) != o_cents
                    or int(existing["closing_cents"]) != c_cents
                    or int(existing["deposits_in_transit_cents"]) != int(metrics["deposits_in_transit_cents"])
                    or int(existing["outstanding_checks_cents"]) != int(metrics["outstanding_checks_cents"])
                    or str(existing["timing_items_json"] or "[]") != str(metrics["timing_items_json"])
                    or int(existing["gl_closing_cents"]) != int(metrics["gl_closing_cents"])
                    or existing["batch_id"] != metrics["batch_id"]
                ):
                    raise ValueError(
                        "Reconciliation figures or ledger state differ from the preparer's draft; "
                        "save a new draft before reviewer finalization."
                    )
                final_reviewed_by = actor_clean
                final_reviewed_at = now
            else:
                if final_reviewed_by.lower() == final_prepared_by.lower():
                    raise ValueError(
                        f"Segregation of duties violation: reviewer ({final_reviewed_by!r}) "
                        f"must be distinct from preparer ({final_prepared_by!r})."
                    )
                signed_hash = str(existing["head_hash"] or "").strip()
                if (
                    int(existing["opening_cents"]) != o_cents
                    or int(existing["closing_cents"]) != c_cents
                    or int(existing["deposits_in_transit_cents"]) != int(metrics["deposits_in_transit_cents"])
                    or int(existing["outstanding_checks_cents"]) != int(metrics["outstanding_checks_cents"])
                    or str(existing["timing_items_json"] or "[]") != str(metrics["timing_items_json"])
                    or int(existing["gl_closing_cents"]) != int(metrics["gl_closing_cents"])
                    or existing["batch_id"] != metrics["batch_id"]
                    or (signed_hash and signed_hash != head_hash)
                ):
                    raise ValueError(
                        "Reconciliation figures or ledger state changed after reviewer sign-off; "
                        "save a new draft and obtain fresh reviewer sign-off before finalizing."
                    )

        if existing is not None:
            recon_id = int(existing["id"])
            con.execute(
                """
                UPDATE recon_statements
                SET batch_id = ?,
                    opening_cents = ?,
                    closing_cents = ?,
                    deposits_in_transit_cents = ?,
                    outstanding_checks_cents = ?,
                    timing_items_json = ?,
                    gl_closing_cents = ?,
                    variance_cents = 0,
                    status = 'reconciled',
                    head_hash = ?,
                    reconciled_by = ?,
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = ?,
                    reviewed_at = ?,
                    note = ?,
                    reconciled_at = ?
                WHERE id = ?
                """,
                (
                    metrics["batch_id"],
                    o_cents,
                    c_cents,
                    metrics["deposits_in_transit_cents"],
                    metrics["outstanding_checks_cents"],
                    metrics["timing_items_json"],
                    metrics["gl_closing_cents"],
                    head_hash,
                    actor_clean,
                    final_prepared_by,
                    final_prepared_at,
                    final_reviewed_by,
                    final_reviewed_at,
                    note_clean,
                    now,
                    recon_id,
                ),
            )
        else:
            cur = con.execute(
                """
                INSERT INTO recon_statements(
                    bank_account_id, batch_id, period_start, period_end,
                    opening_cents, closing_cents,
                    deposits_in_transit_cents, outstanding_checks_cents, timing_items_json,
                    gl_closing_cents, variance_cents,
                    status, head_hash, reconciled_by, prepared_by, prepared_at,
                    reviewed_by, reviewed_at, note, reconciled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'reconciled', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ba_id,
                    metrics["batch_id"],
                    p_start,
                    p_end,
                    o_cents,
                    c_cents,
                    metrics["deposits_in_transit_cents"],
                    metrics["outstanding_checks_cents"],
                    metrics["timing_items_json"],
                    metrics["gl_closing_cents"],
                    head_hash,
                    actor_clean,
                    final_prepared_by,
                    final_prepared_at,
                    final_reviewed_by,
                    final_reviewed_at,
                    note_clean,
                    now,
                ),
            )
            recon_id = int(cur.lastrowid)

        con.execute("COMMIT")
        in_tx = False
        return {
            "id": recon_id,
            "status": "reconciled",
            "reconciled_by": actor_clean,
            "prepared_by": final_prepared_by,
            "prepared_at": final_prepared_at,
            "reviewed_by": final_reviewed_by,
            "reviewed_at": final_reviewed_at,
            "note": note_clean,
            "reconciled_at": now,
            **metrics,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def list_reconciliations(
    slug: str,
    bank_account_id: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List saved draft and finalized reconciliations for a workspace (read-only)."""
    acct_filter: Optional[int] = None
    if bank_account_id is not None:
        acct_filter = _validate_int_not_bool(bank_account_id, "bank_account_id")

    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return []
        signoff_cols = has_signoff_columns(con, "recon_statements")
        signoff_select = (
            ", rs.prepared_by, rs.prepared_at, rs.reviewed_by, rs.reviewed_at"
            if signoff_cols
            else ", '' AS prepared_by, '' AS prepared_at, '' AS reviewed_by, '' AS reviewed_at"
        )
        timing_cols = has_recon_timing_columns(con)
        timing_select = (
            ", rs.deposits_in_transit_cents, rs.outstanding_checks_cents, rs.timing_items_json"
            if timing_cols
            else ", 0 AS deposits_in_transit_cents, 0 AS outstanding_checks_cents, '[]' AS timing_items_json"
        )
        sql = f"""
            SELECT rs.id, rs.bank_account_id, ba.account_code, a.name AS account_name,
                   ba.institution, ba.last4, ba.kind,
                   rs.batch_id, rs.period_start, rs.period_end,
                   rs.opening_cents, rs.closing_cents, rs.gl_closing_cents,
                   rs.variance_cents, rs.status, rs.head_hash,
                   rs.reconciled_by, rs.note, rs.reconciled_at{signoff_select}{timing_select}
            FROM recon_statements rs
            JOIN bank_accounts ba ON ba.id = rs.bank_account_id
            JOIN accounts a ON a.code = ba.account_code
        """
        params: List[Any] = []
        if acct_filter is not None:
            sql += " WHERE rs.bank_account_id = ?"
            params.append(acct_filter)
        sql += " ORDER BY rs.period_end DESC, rs.period_start DESC, rs.id DESC"
        rows = con.execute(sql, params).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            closing_c = int(r["closing_cents"])
            dit_c = int(r["deposits_in_transit_cents"] or 0)
            oc_c = int(r["outstanding_checks_cents"] or 0)
            raw_timing = str(r["timing_items_json"] or "[]")
            try:
                parsed_timing = json.loads(raw_timing)
                if not isinstance(parsed_timing, list):
                    parsed_timing = []
            except (ValueError, TypeError):
                parsed_timing = []
            out.append(
                {
                    "id": int(r["id"]),
                    "bank_account_id": int(r["bank_account_id"]),
                    "account_code": r["account_code"],
                    "account_name": r["account_name"],
                    "institution": r["institution"],
                    "last4": r["last4"],
                    "kind": r["kind"],
                    "batch_id": r["batch_id"],
                    "period_start": r["period_start"],
                    "period_end": r["period_end"],
                    "opening_cents": int(r["opening_cents"]),
                    "closing_cents": closing_c,
                    "deposits_in_transit_cents": dit_c,
                    "outstanding_checks_cents": oc_c,
                    "adjusted_bank_closing_cents": adjusted_statement_closing_cents(
                        str(r["kind"] or ""), closing_c, dit_c, oc_c
                    ),
                    "timing_items_json": raw_timing,
                    "timing_items": parsed_timing,
                    "gl_closing_cents": int(r["gl_closing_cents"]),
                    "variance_cents": int(r["variance_cents"]),
                    "status": r["status"],
                    "head_hash": r["head_hash"],
                    "reconciled_by": r["reconciled_by"],
                    "prepared_by": r["prepared_by"] or "",
                    "prepared_at": r["prepared_at"] or "",
                    "reviewed_by": r["reviewed_by"] or "",
                    "reviewed_at": r["reviewed_at"] or "",
                    "note": r["note"],
                    "reconciled_at": r["reconciled_at"],
                }
            )
        return out
    finally:
        con.close()
