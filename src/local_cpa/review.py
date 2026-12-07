"""
Payee-grouped review queue, client/firm rule engine, atomic batch posting,
and post-posting corrections (reclass & reversal-reopen) for LocalCPA v0.3+.

All monetary math is exact integer cents (zero floating-point drift).
All ledger/review mutations execute inside `BEGIN IMMEDIATE` transactions with
append-only `review_events` audit logs and strict NoCRUD invariants.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .guardrails import is_auto_approve_blocked as _guardrails_auto_approve_blocked
from .ledger import (
    _insert_entry_tx,
    _reverse_entry_tx,
    _safe_rollback,
    _utc_now_iso,
    reverse_entry,
    validate_iso_date,
)
from .reports import format_source_citation
from .schema_smb import (
    ensure_smb_schema,
    get_workspace_policy,
    has_receipt_attachments_table,
    has_signoff_columns,
    has_smb_schema,
)
from .tax_tables import canonical_template_name
from .workspaces import (
    _firm_db_for,
    open_firm_db,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)

VALID_REVIEW_STATUSES = frozenset(
    {"needs_review", "ready", "ask_client", "posted", "excluded_dup"}
)
VALID_MATCH_TYPES = frozenset({"exact", "startswith", "contains", "regex"})
VALID_RULE_SCOPES = frozenset({"client", "firm"})
VALID_TAX_CLASSIFICATIONS = frozenset(
    {
        "unknown",
        "individual_sole_prop",
        "single_member_llc",
        "partnership_llc",
        "c_corp",
        "s_corp",
        "nonprofit_gov",
        "tpso_card",
    }
)
VALID_W9_STATUSES = frozenset({"missing", "requested", "received", "exempt"})

_STATUS_SORT_ORDER = {
    "needs_review": 0,
    "ask_client": 1,
    "ready": 2,
    "excluded_dup": 3,
    "posted": 4,
}

_STAGE_SORT_ORDER = {
    "needs_review": 0,
    "ask_client": 0,
    "ready": 1,
    "excluded_dup": 2,
    "posted": 3,
}

LOW_CONFIDENCE_THRESHOLD = 0.80

EXCEPTION_BUCKET_ORDER: Dict[str, int] = {
    "guardrail_block": 0,
    "category_drift": 1,
    "low_confidence": 2,
    "uncategorized": 3,
    "routine_rule_match": 4,
}

_LOW_CONFIDENCE_SOURCES = frozenset({"llm", "llm_suggested", "ai", "unverified"})


def _empty_drift_meta(prior_acct: Optional[str] = None) -> Dict[str, Any]:
    return {
        "prior_posted_account_code": prior_acct,
        "category_drift": False,
        "drift_prior_account": None,
        "drift_prior_account_name": "",
        "drift_prior_months": 0,
        "drift_summary": "",
    }


def _compute_prior_month_drift(
    norm_payee: str,
    txn_date: str,
    suggested_account_code: Optional[str],
    status: str,
    posted_history_by_payee: Dict[str, List[Tuple[str, str, str]]],
    account_names: Dict[str, str],
) -> Dict[str, Any]:
    """
    Compare a staged transaction's suggested account against the dominant posted
    account for `norm_payee` in strictly earlier YYYY-MM months.
    """
    pkey = (norm_payee or "").strip().upper()
    if status == "posted" or not pkey or not txn_date or len(txn_date) < 7:
        return _empty_drift_meta(None)

    staged_ym = txn_date[:7]
    hist = posted_history_by_payee.get(pkey)
    if not hist:
        return _empty_drift_meta(None)

    prior_rows = [item for item in hist if item[0] < staged_ym]
    if not prior_rows:
        return _empty_drift_meta(None)

    counts: Dict[str, int] = {}
    months_by_acct: Dict[str, set[str]] = {}
    last_date_by_acct: Dict[str, str] = {}
    for ym, hdate, acct_code in prior_rows:
        counts[acct_code] = counts.get(acct_code, 0) + 1
        months_by_acct.setdefault(acct_code, set()).add(ym)
        prev_last = last_date_by_acct.get(acct_code, "")
        if hdate > prev_last:
            last_date_by_acct[acct_code] = hdate

    def _date_rank(d: str) -> int:
        digits = re.sub(r"\D", "", d or "")[:8]
        return int(digits) if digits else 0

    dominant_acct = min(
        counts.keys(),
        key=lambda c: (-counts[c], -len(months_by_acct[c]), -_date_rank(last_date_by_acct[c]), c),
    )
    prior_months = len(months_by_acct[dominant_acct])
    prior_name = account_names.get(dominant_acct, "")

    cur_code = (suggested_account_code or "").strip()
    if cur_code and cur_code != dominant_acct:
        cur_name = account_names.get(cur_code, "")
        prior_label = f"{dominant_acct} {prior_name}".strip()
        cur_label = f"{cur_code} {cur_name}".strip()
        month_word = "month" if prior_months == 1 else "months"
        return {
            "prior_posted_account_code": dominant_acct,
            "category_drift": True,
            "drift_prior_account": dominant_acct,
            "drift_prior_account_name": prior_name,
            "drift_prior_months": prior_months,
            "drift_summary": f"Posted to {prior_label} in {prior_months} prior {month_word} → suggested {cur_label}",
        }
    return _empty_drift_meta(dominant_acct)


def _classify_exception_bucket(
    *,
    status: str,
    suggested_account_code: Optional[str],
    suggestion_source: Optional[str],
    confidence: Optional[float],
    guardrail_flags: Sequence[str],
    de_minimis_flag: bool,
    category_drift: bool,
    valid_account_codes: set[str],
) -> str:
    """
    Classify a review item or payee group into an explicit exception bucket
    in deterministic priority order:
      1. guardrail_block
      2. category_drift
      3. low_confidence
      4. uncategorized
      5. routine_rule_match
    """
    acct = (suggested_account_code or "").strip()
    src = (suggestion_source or "none").strip().lower()

    if (
        status == "ask_client"
        or bool(guardrail_flags)
        or bool(de_minimis_flag)
        or (bool(acct) and valid_account_codes and acct not in valid_account_codes)
    ):
        return "guardrail_block"

    if category_drift:
        return "category_drift"

    if not acct:
        return "uncategorized"

    if (
        (confidence is not None and float(confidence) < LOW_CONFIDENCE_THRESHOLD)
        or src in _LOW_CONFIDENCE_SOURCES
        or src.startswith("llm")
    ):
        return "low_confidence"

    return "routine_rule_match"


def _detect_workspace_template_on_con(con: sqlite3.Connection) -> str:
    if has_smb_schema(con):
        row = con.execute("SELECT value FROM ext_meta WHERE key = 'template'").fetchone()
        if row and row[0]:
            return canonical_template_name(str(row[0]).strip())
    row2 = con.execute("SELECT value FROM ledger_meta WHERE key = 'template'").fetchone()
    if row2 and row2[0]:
        return canonical_template_name(str(row2[0]).strip())
    return "schedule-c-cash"


def is_auto_approve_blocked(
    norm_payee: str, raw_description: str = ""
) -> Tuple[bool, str]:
    """
    Return `(True, reason)` if the payee/pattern is blocked from `auto_approve=1` rules.
    Delegates to `local_cpa.guardrails.is_auto_approve_blocked`, also testing normalized
    alphanumeric tokens so regex patterns like `^AMAZON.*$` cannot bypass the blocklist.
    """
    blocked, reason = _guardrails_auto_approve_blocked(norm_payee, raw_description)
    if blocked:
        return True, reason
    cleaned = re.sub(r"[^A-Za-z0-9'\s]+", " ", f"{norm_payee or ''} {raw_description or ''}").strip()
    if cleaned and cleaned != (norm_payee or "").strip():
        blocked2, reason2 = _guardrails_auto_approve_blocked(cleaned, cleaned)
        if blocked2:
            return True, reason2
    return False, ""


def _validate_int_not_bool(val: Any, field: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field} must be an integer, got {val!r}")
    return val


def _normalize_id_list(bank_txn_ids: Sequence[int], field: str = "bank_txn_ids") -> List[int]:
    if not bank_txn_ids:
        raise ValueError(f"{field} must contain at least one bank_txn_id.")
    seen: set[int] = set()
    out: List[int] = []
    for raw_id in bank_txn_ids:
        bid = _validate_int_not_bool(raw_id, field)
        if bid <= 0:
            raise ValueError(f"{field} entries must be positive integers, got {bid!r}")
        if bid not in seen:
            seen.add(bid)
            out.append(bid)
    return out


def _clean_actor(actor: str) -> str:
    return str(actor).strip() or "cpa"


def _review_snapshot(row: sqlite3.Row) -> Dict[str, Any]:
    keys = set(row.keys())
    return {
        "status": row["status"],
        "target_account_code": row["target_account_code"],
        "vendor_id": row["vendor_id"],
        "splits_json": row["splits_json"],
        "paired_bank_txn_id": row["paired_bank_txn_id"],
        "suggestion_source": row["suggestion_source"],
        "confidence": row["confidence"],
        "reason": row["reason"],
        "guardrail_flags_json": row["guardrail_flags_json"],
        "de_minimis_flag": row["de_minimis_flag"],
        "client_question": row["client_question"],
        "client_answer": row["client_answer"],
        "posted_entry_id": row["posted_entry_id"],
        "prepared_by": row["prepared_by"] if "prepared_by" in keys else "",
        "prepared_at": row["prepared_at"] if "prepared_at" in keys else "",
        "reviewed_by": row["reviewed_by"] if "reviewed_by" in keys else "",
        "reviewed_at": row["reviewed_at"] if "reviewed_at" in keys else "",
    }


def _log_review_event(
    con: sqlite3.Connection,
    bank_txn_id: int,
    actor: str,
    action: str,
    before: Dict[str, Any],
    after: Dict[str, Any],
    created_at: str,
) -> None:
    con.execute(
        """
        INSERT INTO review_events(
            bank_txn_id, actor, action, before_json, after_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            bank_txn_id,
            actor,
            action,
            json.dumps(before, sort_keys=True, separators=(",", ":")),
            json.dumps(after, sort_keys=True, separators=(",", ":")),
            created_at,
        ),
    )


def _fetch_txn_and_review(con: sqlite3.Connection, bank_txn_id: int) -> sqlite3.Row:
    row = con.execute(
        """
        SELECT bt.id AS bank_txn_id, bt.batch_id, bt.bank_account_id, bt.txn_date,
               bt.raw_description, bt.norm_payee, bt.signed_cents, bt.fingerprint,
               ba.account_code AS bank_account_code, ba.kind AS bank_kind,
               ib.source_document_id,
               tr.status, tr.target_account_code, tr.vendor_id, tr.splits_json,
               tr.paired_bank_txn_id, tr.suggestion_source, tr.confidence, tr.reason,
               tr.guardrail_flags_json, tr.de_minimis_flag, tr.client_question,
               tr.client_answer, tr.posted_entry_id,
               tr.prepared_by, tr.prepared_at, tr.reviewed_by, tr.reviewed_at,
               tr.updated_at
        FROM bank_txns bt
        JOIN bank_accounts ba ON ba.id = bt.bank_account_id
        JOIN import_batches ib ON ib.id = bt.batch_id
        JOIN txn_review tr ON tr.bank_txn_id = bt.id
        WHERE bt.id = ?
        """,
        (bank_txn_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"bank_txn #{bank_txn_id} not found.")
    return row


def _ensure_not_posted(row: sqlite3.Row) -> None:
    if row["status"] == "posted":
        raise ValueError(
            f"bank_txn #{row['bank_txn_id']} is already posted (entry #{row['posted_entry_id']}); "
            "use reclass_posted_entry or reverse_and_reopen_txn instead."
        )


def _ensure_account_exists(con: sqlite3.Connection, account_code: str) -> str:
    code = str(account_code).strip()
    if not code:
        raise ValueError("account_code is required.")
    row = con.execute("SELECT code FROM accounts WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown GL account_code: {code!r}")
    return code


def _ensure_vendor_exists(con: sqlite3.Connection, vendor_id: Optional[int]) -> Optional[int]:
    if vendor_id is None:
        return None
    vid = _validate_int_not_bool(vendor_id, "vendor_id")
    row = con.execute("SELECT id FROM vendors WHERE id = ?", (vid,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown vendor_id: {vid}")
    return vid


def _unpair_counterpart_if_needed(
    con: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    actor: str,
    now: str,
    skip_ids: Optional[set[int]] = None,
) -> None:
    """If `row` was paired with another bank_txn, cleanly clear the counterpart's link."""
    other_id = row["paired_bank_txn_id"]
    if other_id is None:
        return
    if skip_ids and other_id in skip_ids:
        return
    other = _fetch_txn_and_review(con, other_id)
    if other["status"] == "posted":
        raise ValueError(
            f"Cannot unpair bank_txn #{row['bank_txn_id']}: paired counterpart #{other_id} is already posted."
        )
    before = _review_snapshot(other)
    new_status = other["status"]
    if new_status == "ready" and other["target_account_code"] is None and (other["splits_json"] or "[]") == "[]":
        new_status = "needs_review"
    con.execute(
        """
        UPDATE txn_review
        SET paired_bank_txn_id = NULL,
            status = ?,
            reason = ?,
            updated_at = ?
        WHERE bank_txn_id = ?
        """,
        (
            new_status,
            f"Unpaired from bank_txn #{row['bank_txn_id']}",
            now,
            other_id,
        ),
    )
    after = _review_snapshot(_fetch_txn_and_review(con, other_id))
    _log_review_event(con, other_id, actor, "unpair_transfer", before, after, now)


def _get_default_fund_code(con: sqlite3.Connection) -> str:
    row = con.execute(
        "SELECT code FROM funds ORDER BY CASE WHEN code = 'MAIN' THEN 0 ELSE 1 END, code ASC LIMIT 1"
    ).fetchone()
    if row is None:
        raise ValueError("No fund configured in workspace ledger.")
    return str(row["code"])


def _safe_json_list(raw: Optional[str]) -> List[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


# ---------------- Read-Only Payee-Grouped Review Queue ----------------


def get_review_queue(
    slug: str,
    *,
    status_filter: Optional[str] = None,
    bank_account_id: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Read-only payee-grouped review queue for a client workspace.

    Groups transactions by `(norm_payee or raw_description, status)` so a CPA can
    resolve dozens of lines from the same merchant in one keystroke.
    """
    sfilter: Optional[str] = None
    if status_filter is not None:
        sfilter = str(status_filter).strip().lower()
        if sfilter not in VALID_REVIEW_STATUSES:
            raise ValueError(
                f"Invalid status_filter {status_filter!r}. Choose from: {sorted(VALID_REVIEW_STATUSES)}"
            )
    acct_id_filter: Optional[int] = None
    if bank_account_id is not None:
        acct_id_filter = _validate_int_not_bool(bank_account_id, "bank_account_id")

    counts_by_status: Dict[str, int] = {
        "needs_review": 0,
        "ready": 0,
        "ask_client": 0,
        "posted": 0,
        "excluded_dup": 0,
    }

    empty_exception_counts: Dict[str, int] = {k: 0 for k in EXCEPTION_BUCKET_ORDER}

    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return {
                "counts_by_status": counts_by_status,
                "require_two_step_signoff": False,
                "drift_group_count": 0,
                "exception_counts": empty_exception_counts,
                "routine_count": 0,
                "exception_group_count": 0,
                "total_groups": 0,
                "groups": [],
            }

        count_sql = """
            SELECT tr.status, COUNT(*) AS cnt
            FROM txn_review tr
            JOIN bank_txns bt ON bt.id = tr.bank_txn_id
        """
        count_params: List[Any] = []
        if acct_id_filter is not None:
            count_sql += " WHERE bt.bank_account_id = ?"
            count_params.append(acct_id_filter)
        count_sql += " GROUP BY tr.status"
        for r in con.execute(count_sql, count_params).fetchall():
            counts_by_status[r["status"]] = int(r["cnt"])

        policy = get_workspace_policy(con)
        signoff_cols = has_signoff_columns(con, "txn_review")
        signoff_select = (
            ", tr.prepared_by, tr.prepared_at, tr.reviewed_by, tr.reviewed_at"
            if signoff_cols
            else ", '' AS prepared_by, '' AS prepared_at, '' AS reviewed_by, '' AS reviewed_at"
        )

        bt_cols = {r[1] for r in con.execute("PRAGMA table_info(bank_txns)").fetchall()}
        page_col_sql = "bt.source_page" if "source_page" in bt_cols else "NULL"
        row_col_sql = (
            "COALESCE(bt.source_row_index, bt.row_num)"
            if "source_row_index" in bt_cols
            else "bt.row_num"
        )

        account_names: Dict[str, str] = {
            str(ar["code"]): str(ar["name"] or "")
            for ar in con.execute("SELECT code, name FROM accounts").fetchall()
        }
        valid_account_codes: set[str] = set(account_names.keys())

        sql = f"""
            SELECT bt.id AS bank_txn_id, bt.batch_id, bt.bank_account_id,
                   ba.account_code AS bank_account_code, ba.kind AS bank_kind,
                   bt.row_num, bt.txn_date, bt.raw_description, bt.norm_payee,
                   bt.signed_cents, bt.duplicate_ordinal, bt.within_batch_repeat,
                   bt.fingerprint,
                   {page_col_sql} AS source_page,
                   {row_col_sql} AS source_row_index,
                   sd.filename AS source_file,
                   tr.status, tr.target_account_code, tr.vendor_id,
                   v.name AS vendor_name,
                   tr.splits_json, tr.paired_bank_txn_id,
                   tr.suggestion_source, tr.confidence, tr.reason,
                   tr.guardrail_flags_json, tr.de_minimis_flag,
                   tr.client_question, tr.client_answer,
                   tr.posted_entry_id, tr.updated_at{signoff_select}
            FROM bank_txns bt
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            JOIN txn_review tr ON tr.bank_txn_id = bt.id
            LEFT JOIN import_batches ib ON ib.id = bt.batch_id
            LEFT JOIN source_documents sd ON sd.id = ib.source_document_id
            LEFT JOIN vendors v ON v.id = tr.vendor_id
            WHERE 1=1
        """
        params: List[Any] = []
        if sfilter is not None:
            sql += " AND tr.status = ?"
            params.append(sfilter)
        if acct_id_filter is not None:
            sql += " AND bt.bank_account_id = ?"
            params.append(acct_id_filter)
        sql += " ORDER BY bt.txn_date ASC, bt.id ASC"

        rows = con.execute(sql, params).fetchall()

        # Fetch posted history by normalized payee (strictly non-reversed entries).
        # Covers both standard txn_review postings and entry_links/journal_lines postings.
        posted_history_by_payee: Dict[str, List[Tuple[str, str, str]]] = {}
        seen_posted_txn_ids: set[int] = set()
        posted_hist = con.execute(
            """
            SELECT bt.id AS bank_txn_id, bt.norm_payee, bt.txn_date, tr.target_account_code
            FROM txn_review tr
            JOIN bank_txns bt ON bt.id = tr.bank_txn_id
            LEFT JOIN journal_entries je_rev ON je_rev.reverses_entry_id = tr.posted_entry_id
            WHERE tr.status = 'posted'
              AND tr.target_account_code IS NOT NULL
              AND bt.norm_payee != ''
              AND je_rev.id IS NULL
            ORDER BY bt.txn_date ASC, bt.id ASC
            """
        ).fetchall()
        for phr in posted_hist:
            pkey = str(phr["norm_payee"]).strip().upper()
            hdate = str(phr["txn_date"] or "")
            acct_code = str(phr["target_account_code"]).strip()
            if pkey and len(hdate) >= 7 and acct_code:
                posted_history_by_payee.setdefault(pkey, []).append((hdate[:7], hdate, acct_code))
                seen_posted_txn_ids.add(int(phr["bank_txn_id"]))

        # Fallback: non-reversed journal_entries linked via entry_links whose bank_txn wasn't
        # covered by txn_review.target_account_code (e.g. direct entry_links or splits).
        link_hist = con.execute(
            """
            SELECT bt.id AS bank_txn_id, bt.norm_payee, bt.txn_date,
                   jl.account_code,
                   MAX(jl.debit_cents, jl.credit_cents) AS line_amt
            FROM entry_links el
            JOIN bank_txns bt ON bt.id = el.bank_txn_id
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            JOIN journal_entries je ON je.id = el.entry_id
            JOIN journal_lines jl ON jl.entry_id = je.id
            LEFT JOIN journal_entries je_rev ON je_rev.reverses_entry_id = je.id
            WHERE bt.norm_payee != ''
              AND je.reverses_entry_id IS NULL
              AND je_rev.id IS NULL
              AND el.link_type != 'transfer'
              AND jl.account_code != ba.account_code
              AND jl.account_code NOT IN (SELECT account_code FROM bank_accounts)
            ORDER BY bt.id ASC, line_amt DESC, jl.id ASC
            """
        ).fetchall()
        for lhr in link_hist:
            bid = int(lhr["bank_txn_id"])
            if bid in seen_posted_txn_ids:
                continue
            pkey = str(lhr["norm_payee"]).strip().upper()
            hdate = str(lhr["txn_date"] or "")
            acct_code = str(lhr["account_code"]).strip()
            if pkey and len(hdate) >= 7 and acct_code:
                posted_history_by_payee.setdefault(pkey, []).append((hdate[:7], hdate, acct_code))
                seen_posted_txn_ids.add(bid)

        # Fetch attached receipt metadata for all returned bank_txns
        receipts_by_txn: Dict[int, List[Dict[str, Any]]] = {}
        if rows and has_receipt_attachments_table(con):
            txn_ids = sorted({int(r["bank_txn_id"]) for r in rows})
            for i in range(0, len(txn_ids), 500):
                chunk = txn_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                r_rows = con.execute(
                    f"""
                    SELECT ra.id AS receipt_id, ra.bank_txn_id, ra.entry_id,
                           ra.receipt_date, ra.amount_cents, ra.vendor_hint, ra.note,
                           sd.id AS source_document_id, sd.filename, sd.mime_type, sd.byte_size
                    FROM receipt_attachments ra
                    JOIN source_documents sd ON sd.id = ra.source_document_id
                    WHERE ra.bank_txn_id IN ({ph})
                    ORDER BY ra.id ASC
                    """,
                    chunk,
                ).fetchall()
                for rr in r_rows:
                    bid = int(rr["bank_txn_id"])
                    receipts_by_txn.setdefault(bid, []).append(
                        {
                            "receipt_id": int(rr["receipt_id"]),
                            "source_document_id": int(rr["source_document_id"]),
                            "filename": rr["filename"],
                            "mime_type": rr["mime_type"],
                            "byte_size": int(rr["byte_size"]),
                            "receipt_date": rr["receipt_date"] or "",
                            "note": rr["note"] or "",
                            "vendor_hint": rr["vendor_hint"] or "",
                            "amount_cents": int(rr["amount_cents"]) if rr["amount_cents"] is not None else None,
                        }
                    )
    finally:
        con.close()

    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in rows:
        group_payee = (r["norm_payee"] or "").strip() or r["raw_description"]
        key = (group_payee, r["status"])
        cur_acct = r["target_account_code"]
        drift = _compute_prior_month_drift(
            r["norm_payee"] or "",
            r["txn_date"] or "",
            cur_acct,
            r["status"],
            posted_history_by_payee,
            account_names,
        )
        g_flags = _safe_json_list(r["guardrail_flags_json"])
        de_min = bool(r["de_minimis_flag"])
        txn_bucket = _classify_exception_bucket(
            status=r["status"],
            suggested_account_code=cur_acct,
            suggestion_source=r["suggestion_source"],
            confidence=r["confidence"],
            guardrail_flags=g_flags,
            de_minimis_flag=de_min,
            category_drift=drift["category_drift"],
            valid_account_codes=valid_account_codes,
        )
        src_file = r["source_file"] or None
        src_page = int(r["source_page"]) if r["source_page"] is not None else None
        src_row_idx = int(r["source_row_index"]) if r["source_row_index"] is not None else None
        src_citation = format_source_citation(src_file, page=src_page, row_index=src_row_idx)
        bid = int(r["bank_txn_id"])
        evidence = {
            "raw_memo": r["raw_description"],
            "source_file": src_file,
            "source_page": src_page,
            "source_row_index": src_row_idx,
            "source_citation": src_citation,
            "receipts": receipts_by_txn.get(bid, []),
        }
        txn_dict = {
            "bank_txn_id": bid,
            "batch_id": int(r["batch_id"]),
            "bank_account_id": int(r["bank_account_id"]),
            "bank_account_code": r["bank_account_code"],
            "bank_kind": r["bank_kind"],
            "row_num": int(r["row_num"]),
            "txn_date": r["txn_date"],
            "raw_description": r["raw_description"],
            "norm_payee": r["norm_payee"],
            "signed_cents": int(r["signed_cents"]),
            "duplicate_ordinal": int(r["duplicate_ordinal"]),
            "within_batch_repeat": bool(r["within_batch_repeat"]),
            "fingerprint": r["fingerprint"],
            "status": r["status"],
            "target_account_code": cur_acct,
            "vendor_id": r["vendor_id"],
            "vendor_name": r["vendor_name"] or "",
            "splits": _safe_json_list(r["splits_json"]),
            "paired_bank_txn_id": r["paired_bank_txn_id"],
            "suggestion_source": r["suggestion_source"],
            "confidence": r["confidence"],
            "reason": r["reason"],
            "guardrail_flags": g_flags,
            "de_minimis_flag": de_min,
            "prior_posted_account_code": drift["prior_posted_account_code"],
            "prior_month_drift": drift["category_drift"],
            "category_drift": drift["category_drift"],
            "drift_prior_account": drift["drift_prior_account"],
            "drift_prior_account_name": drift["drift_prior_account_name"],
            "drift_prior_months": drift["drift_prior_months"],
            "drift_summary": drift["drift_summary"],
            "exception_bucket": txn_bucket,
            "evidence": evidence,
            "client_question": r["client_question"],
            "client_answer": r["client_answer"],
            "posted_entry_id": r["posted_entry_id"],
            "prepared_by": r["prepared_by"] or "",
            "prepared_at": r["prepared_at"] or "",
            "reviewed_by": r["reviewed_by"] or "",
            "reviewed_at": r["reviewed_at"] or "",
            "updated_at": r["updated_at"],
        }
        grouped.setdefault(key, []).append(txn_dict)

    groups: List[Dict[str, Any]] = []
    for (payee, status), txns in grouped.items():
        net_cents = sum(t["signed_cents"] for t in txns)
        total_abs_cents = sum(abs(t["signed_cents"]) for t in txns)

        # Representative target_account_code (mode among non-None)
        acct_counts: Dict[str, int] = {}
        for t in txns:
            if t["target_account_code"]:
                acct_counts[t["target_account_code"]] = acct_counts.get(t["target_account_code"], 0) + 1
        suggested_account_code = (
            max(acct_counts.items(), key=lambda kv: kv[1])[0] if acct_counts else None
        )

        # Representative suggestion_source (mode among non-'none')
        src_counts: Dict[str, int] = {}
        for t in txns:
            if t["suggestion_source"] and t["suggestion_source"] != "none":
                src_counts[t["suggestion_source"]] = src_counts.get(t["suggestion_source"], 0) + 1
        suggestion_source = (
            max(src_counts.items(), key=lambda kv: kv[1])[0] if src_counts else "none"
        )

        confidences = [t["confidence"] for t in txns if t["confidence"] is not None]
        confidence = min(confidences) if confidences else None
        reason = next((t["reason"] for t in txns if t["reason"]), "")

        flags_set: set[str] = set()
        for t in txns:
            for fl in t["guardrail_flags"]:
                flags_set.add(str(fl))

        preparers = sorted({t["prepared_by"] for t in txns if t.get("prepared_by")})
        reviewers = sorted({t["reviewed_by"] for t in txns if t.get("reviewed_by")})
        needs_signoff = status == "ready" and any(
            not t.get("reviewed_by")
            or (t.get("prepared_by") and t["reviewed_by"].strip().lower() == t["prepared_by"].strip().lower())
            for t in txns
        )

        drifting_txns = [t for t in txns if t["category_drift"]]
        if drifting_txns:
            rep_drift = max(drifting_txns, key=lambda t: (t["drift_prior_months"], t["txn_date"]))
            grp_category_drift = True
            grp_drift_prior_account = rep_drift["drift_prior_account"]
            grp_drift_prior_account_name = rep_drift["drift_prior_account_name"]
            grp_drift_prior_months = rep_drift["drift_prior_months"]
            grp_drift_summary = rep_drift["drift_summary"]
            grp_prior_posted = rep_drift["prior_posted_account_code"]
        else:
            grp_category_drift = False
            grp_drift_prior_account = None
            grp_drift_prior_account_name = ""
            grp_drift_prior_months = 0
            grp_drift_summary = ""
            grp_prior_posted = next(
                (t["prior_posted_account_code"] for t in txns if t.get("prior_posted_account_code")),
                None,
            )

        has_de_minimis = any(t["de_minimis_flag"] for t in txns)
        grp_bucket = _classify_exception_bucket(
            status=status,
            suggested_account_code=suggested_account_code,
            suggestion_source=suggestion_source,
            confidence=confidence,
            guardrail_flags=sorted(flags_set),
            de_minimis_flag=has_de_minimis,
            category_drift=grp_category_drift,
            valid_account_codes=valid_account_codes,
        )
        # Ensure group bucket reflects the highest-priority exception among its txns
        txn_min_bucket = min(
            (t["exception_bucket"] for t in txns),
            key=lambda b: EXCEPTION_BUCKET_ORDER.get(b, 99),
            default=grp_bucket,
        )
        if EXCEPTION_BUCKET_ORDER.get(txn_min_bucket, 99) < EXCEPTION_BUCKET_ORDER.get(grp_bucket, 99):
            grp_bucket = txn_min_bucket

        group_receipts: List[Dict[str, Any]] = []
        seen_receipt_ids: set[int] = set()
        group_citations: List[str] = []
        for t in txns:
            ev = t["evidence"]
            cit = ev.get("source_citation")
            if cit and cit not in group_citations:
                group_citations.append(cit)
            for rc in ev.get("receipts") or []:
                rid = int(rc["receipt_id"])
                if rid not in seen_receipt_ids:
                    seen_receipt_ids.add(rid)
                    group_receipts.append(rc)
        first_ev = txns[0]["evidence"] if txns else {}
        group_evidence = {
            "raw_memo": first_ev.get("raw_memo", ""),
            "source_file": first_ev.get("source_file"),
            "source_page": first_ev.get("source_page"),
            "source_row_index": first_ev.get("source_row_index"),
            "source_citation": first_ev.get("source_citation"),
            "source_citations": group_citations,
            "receipts": group_receipts,
        }

        groups.append(
            {
                "norm_payee": payee,
                "status": status,
                "txn_count": len(txns),
                "net_cents": net_cents,
                "total_abs_cents": total_abs_cents,
                "bank_txn_ids": [t["bank_txn_id"] for t in txns],
                "suggested_account_code": suggested_account_code,
                "suggested_account_name": account_names.get(suggested_account_code or "", ""),
                "suggestion_source": suggestion_source,
                "confidence": confidence,
                "reason": reason,
                "guardrail_flags": sorted(flags_set),
                "has_de_minimis_flag": has_de_minimis,
                "prior_posted_account_code": grp_prior_posted,
                "has_prior_month_drift": grp_category_drift,
                "category_drift": grp_category_drift,
                "drift_prior_account": grp_drift_prior_account,
                "drift_prior_account_name": grp_drift_prior_account_name,
                "drift_prior_months": grp_drift_prior_months,
                "drift_summary": grp_drift_summary,
                "exception_bucket": grp_bucket,
                "evidence": group_evidence,
                "paired_count": sum(1 for t in txns if t["paired_bank_txn_id"] is not None),
                "prepared_by": preparers[0] if len(preparers) == 1 else (", ".join(preparers) if preparers else ""),
                "reviewed_by": reviewers[0] if len(reviewers) == 1 else (", ".join(reviewers) if reviewers else ""),
                "needs_reviewer_signoff": needs_signoff,
                "transactions": txns,
            }
        )

    groups.sort(
        key=lambda g: (
            _STAGE_SORT_ORDER.get(g["status"], 99),
            EXCEPTION_BUCKET_ORDER.get(g["exception_bucket"], 99),
            -g["total_abs_cents"],
            g["norm_payee"],
        )
    )

    exception_counts: Dict[str, int] = {k: 0 for k in EXCEPTION_BUCKET_ORDER}
    for g in groups:
        b = g["exception_bucket"]
        if b in exception_counts:
            exception_counts[b] += 1

    return {
        "counts_by_status": counts_by_status,
        "require_two_step_signoff": bool(policy.get("require_two_step_signoff", False)),
        "drift_group_count": sum(1 for g in groups if g["has_prior_month_drift"]),
        "exception_counts": exception_counts,
        "routine_count": exception_counts["routine_rule_match"],
        "exception_group_count": sum(
            v for k, v in exception_counts.items() if k != "routine_rule_match"
        ),
        "total_groups": len(groups),
        "groups": groups,
    }


# ---------------- Vendors & Rules ----------------


def upsert_vendor(
    slug: str,
    *,
    name: str,
    tax_classification: str = "unknown",
    w9_status: str = "missing",
    w9_document_id: Optional[int] = None,
    tin_last4: str = "",
    is_legal_or_medical: bool = False,
    default_account_code: Optional[str] = None,
    aliases: Optional[List[str]] = None,
    notes: str = "",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create or update a client vendor record (and optional normalized payee aliases)."""
    name_clean = str(name).strip()
    if not name_clean:
        raise ValueError("Vendor name is required.")
    tc_clean = str(tax_classification).strip().lower()
    if tc_clean not in VALID_TAX_CLASSIFICATIONS:
        raise ValueError(
            f"Invalid tax_classification {tax_classification!r}. "
            f"Choose from: {sorted(VALID_TAX_CLASSIFICATIONS)}"
        )
    w9_clean = str(w9_status).strip().lower()
    if w9_clean not in VALID_W9_STATUSES:
        raise ValueError(
            f"Invalid w9_status {w9_status!r}. Choose from: {sorted(VALID_W9_STATUSES)}"
        )
    tin_clean = str(tin_last4).strip()
    if tin_clean and not re.fullmatch(r"\d{4}", tin_clean):
        raise ValueError("tin_last4 must be empty or exactly 4 digits (never store full TIN/SSN).")
    legal_med = 1 if bool(is_legal_or_medical) else 0
    notes_clean = str(notes).strip()

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        def_acct: Optional[str] = None
        if default_account_code is not None and str(default_account_code).strip():
            def_acct = _ensure_account_exists(con, str(default_account_code))

        w9_doc_id: Optional[int] = None
        if w9_document_id is not None:
            w9_doc_id = _validate_int_not_bool(w9_document_id, "w9_document_id")
            if con.execute("SELECT id FROM source_documents WHERE id = ?", (w9_doc_id,)).fetchone() is None:
                raise ValueError(f"Unknown w9_document_id: {w9_doc_id}")

        now = _utc_now_iso()
        existing = con.execute(
            "SELECT id, created_at FROM vendors WHERE name = ?",
            (name_clean,),
        ).fetchone()
        if existing is not None:
            vendor_id = int(existing["id"])
            created_at = existing["created_at"]
            con.execute(
                """
                UPDATE vendors
                SET tax_classification = ?,
                    w9_status = ?,
                    w9_document_id = ?,
                    tin_last4 = ?,
                    is_legal_or_medical = ?,
                    default_account_code = ?,
                    notes = ?
                WHERE id = ?
                """,
                (tc_clean, w9_clean, w9_doc_id, tin_clean, legal_med, def_acct, notes_clean, vendor_id),
            )
        else:
            created_at = now
            cur = con.execute(
                """
                INSERT INTO vendors(
                    name, tax_classification, w9_status, w9_document_id,
                    tin_last4, is_legal_or_medical, default_account_code, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (name_clean, tc_clean, w9_clean, w9_doc_id, tin_clean, legal_med, def_acct, notes_clean, created_at),
            )
            vendor_id = int(cur.lastrowid)

        if aliases is not None:
            for raw_alias in aliases:
                alias_clean = str(raw_alias).strip().upper()
                if alias_clean:
                    con.execute(
                        "INSERT OR REPLACE INTO payee_aliases(norm_payee, vendor_id) VALUES (?, ?)",
                        (alias_clean, vendor_id),
                    )

        stored_aliases = [
            r["norm_payee"]
            for r in con.execute(
                "SELECT norm_payee FROM payee_aliases WHERE vendor_id = ? ORDER BY norm_payee ASC",
                (vendor_id,),
            ).fetchall()
        ]

        # Retroactively link vendor_id (and default_account_code when un-suggested) on
        # existing unposted review rows matching any of this vendor's normalized aliases.
        retro_linked = 0
        if stored_aliases:
            ph = ",".join("?" for _ in stored_aliases)
            matching_rows = con.execute(
                f"""
                SELECT tr.bank_txn_id, tr.target_account_code, tr.suggestion_source
                FROM txn_review tr
                JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                WHERE tr.status IN ('needs_review', 'ask_client')
                  AND tr.vendor_id IS NULL
                  AND UPPER(bt.norm_payee) IN ({ph})
                """,
                stored_aliases,
            ).fetchall()
            for mr in matching_rows:
                bid = int(mr["bank_txn_id"])
                if def_acct and (mr["target_account_code"] is None or mr["suggestion_source"] == "none"):
                    con.execute(
                        """
                        UPDATE txn_review
                        SET vendor_id = ?,
                            target_account_code = ?,
                            suggestion_source = 'client_rule',
                            reason = CASE WHEN reason = '' THEN ? ELSE reason END,
                            updated_at = ?
                        WHERE bank_txn_id = ?
                        """,
                        (vendor_id, def_acct, f"Linked to vendor {name_clean} default account {def_acct}.", now, bid),
                    )
                else:
                    con.execute(
                        "UPDATE txn_review SET vendor_id = ?, updated_at = ? WHERE bank_txn_id = ?",
                        (vendor_id, now, bid),
                    )
                retro_linked += 1

        con.execute("COMMIT")
        in_tx = False
        return {
            "id": vendor_id,
            "name": name_clean,
            "tax_classification": tc_clean,
            "w9_status": w9_clean,
            "w9_document_id": w9_doc_id,
            "tin_last4": tin_clean,
            "is_legal_or_medical": bool(legal_med),
            "default_account_code": def_acct,
            "aliases": stored_aliases,
            "retroactively_linked_txns": retro_linked,
            "notes": notes_clean,
            "created_at": created_at,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def list_vendors(slug: str, data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List all vendors and their normalized payee aliases for a workspace (read-only)."""
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return []
        vrows = con.execute(
            """
            SELECT id, name, tax_classification, w9_status, w9_document_id,
                   tin_last4, is_legal_or_medical, default_account_code, notes, created_at
            FROM vendors
            ORDER BY name ASC
            """
        ).fetchall()
        alias_map: Dict[int, List[str]] = {}
        for ar in con.execute(
            "SELECT norm_payee, vendor_id FROM payee_aliases ORDER BY norm_payee ASC"
        ).fetchall():
            alias_map.setdefault(int(ar["vendor_id"]), []).append(ar["norm_payee"])
        return [
            {
                "id": int(r["id"]),
                "name": r["name"],
                "tax_classification": r["tax_classification"],
                "w9_status": r["w9_status"],
                "w9_document_id": r["w9_document_id"],
                "tin_last4": r["tin_last4"],
                "is_legal_or_medical": bool(r["is_legal_or_medical"]),
                "default_account_code": r["default_account_code"],
                "aliases": alias_map.get(int(r["id"]), []),
                "notes": r["notes"],
                "created_at": r["created_at"],
            }
            for r in vrows
        ]
    finally:
        con.close()


def _upsert_client_rule_tx(
    con: sqlite3.Connection,
    *,
    pattern: str,
    target_account_code: str,
    match_type: str,
    vendor_id: Optional[int],
    auto_approve: bool,
    priority: int,
    now: str,
) -> Dict[str, Any]:
    existing = con.execute(
        "SELECT id, version, hit_count, created_at FROM rules WHERE pattern = ? AND match_type = ?",
        (pattern, match_type),
    ).fetchone()
    auto_int = 1 if auto_approve else 0
    if existing is not None:
        rule_id = int(existing["id"])
        new_version = int(existing["version"]) + 1
        hit_count = int(existing["hit_count"])
        created_at = existing["created_at"]
        con.execute(
            """
            UPDATE rules
            SET target_account_code = ?,
                vendor_id = ?,
                auto_approve = ?,
                priority = ?,
                active = 1,
                version = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (target_account_code, vendor_id, auto_int, priority, new_version, now, rule_id),
        )
    else:
        new_version = 1
        hit_count = 0
        created_at = now
        cur = con.execute(
            """
            INSERT INTO rules(
                pattern, match_type, target_account_code, vendor_id,
                auto_approve, priority, active, hit_count, version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, 1, ?, ?)
            """,
            (pattern, match_type, target_account_code, vendor_id, auto_int, priority, now, now),
        )
        rule_id = int(cur.lastrowid)

    return {
        "id": rule_id,
        "scope": "client",
        "pattern": pattern,
        "match_type": match_type,
        "target_account_code": target_account_code,
        "vendor_id": vendor_id,
        "auto_approve": bool(auto_int),
        "priority": priority,
        "active": True,
        "hit_count": hit_count,
        "version": new_version,
        "created_at": created_at,
        "updated_at": now,
    }


def _upsert_firm_rule(
    *,
    pattern: str,
    target_account_code: str,
    match_type: str,
    vendor_name: str,
    auto_approve: bool,
    priority: int,
    template: str = "schedule-c-cash",
    data_dir: Optional[Path],
) -> Dict[str, Any]:
    now = _utc_now_iso()
    auto_int = 1 if auto_approve else 0
    canon_tpl = canonical_template_name(template or "schedule-c-cash")
    fcon = open_firm_db(_firm_db_for(data_dir))
    in_tx = False
    try:
        fcon.execute("BEGIN IMMEDIATE")
        in_tx = True
        existing = fcon.execute(
            """
            SELECT id, version, hit_count, created_at
            FROM firm_rules
            WHERE pattern = ? AND match_type = ? AND COALESCE(template, 'schedule-c-cash') = ?
            """,
            (pattern, match_type, canon_tpl),
        ).fetchone()
        if existing is not None:
            rule_id = int(existing["id"])
            new_version = int(existing["version"]) + 1
            hit_count = int(existing["hit_count"])
            created_at = existing["created_at"]
            fcon.execute(
                """
                UPDATE firm_rules
                SET target_account_code = ?,
                    template = ?,
                    vendor_name = ?,
                    auto_approve = ?,
                    priority = ?,
                    active = 1,
                    version = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (target_account_code, canon_tpl, vendor_name, auto_int, priority, new_version, now, rule_id),
            )
        else:
            new_version = 1
            hit_count = 0
            created_at = now
            cur = fcon.execute(
                """
                INSERT INTO firm_rules(
                    pattern, match_type, target_account_code, template, vendor_name,
                    auto_approve, priority, active, hit_count, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 1, ?, ?)
                """,
                (pattern, match_type, target_account_code, canon_tpl, vendor_name, auto_int, priority, now, now),
            )
            rule_id = int(cur.lastrowid)
        fcon.execute("COMMIT")
        in_tx = False
        return {
            "id": rule_id,
            "scope": "firm",
            "template": canon_tpl,
            "pattern": pattern,
            "match_type": match_type,
            "target_account_code": target_account_code,
            "vendor_name": vendor_name,
            "auto_approve": bool(auto_int),
            "priority": priority,
            "active": True,
            "hit_count": hit_count,
            "version": new_version,
            "created_at": created_at,
            "updated_at": now,
        }
    except Exception:
        _safe_rollback(fcon, in_tx)
        raise
    finally:
        fcon.close()


def upsert_rule(
    slug: str,
    *,
    pattern: str,
    target_account_code: str,
    match_type: str = "contains",
    scope: str = "client",
    vendor_id: Optional[int] = None,
    vendor_name: str = "",
    auto_approve: bool = False,
    priority: int = 100,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Create or update a client-specific (`rules`) or firm-wide (`firm_rules`) categorization rule.

    Enforces the non-negotiable `auto_approve` blocklist: raises `ValueError` if
    `auto_approve=True` is requested on a split-required, transfer, processor, tax,
    or ambiguous merchant pattern.
    """
    pat_clean = str(pattern).strip()
    if not pat_clean:
        raise ValueError("Rule pattern is required.")
    mt_clean = str(match_type).strip().lower()
    if mt_clean not in VALID_MATCH_TYPES:
        raise ValueError(
            f"Invalid match_type {match_type!r}. Choose from: {sorted(VALID_MATCH_TYPES)}"
        )
    if mt_clean == "regex":
        try:
            re.compile(pat_clean)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern {pat_clean!r}: {exc}") from exc

    scope_clean = str(scope).strip().lower()
    if scope_clean not in VALID_RULE_SCOPES:
        raise ValueError(
            f"Invalid scope {scope!r}. Choose from: {sorted(VALID_RULE_SCOPES)}"
        )
    prio = _validate_int_not_bool(priority, "priority")

    if auto_approve:
        blocked, reason = is_auto_approve_blocked(pat_clean, pat_clean)
        if blocked:
            raise ValueError(
                f"Auto-approve rule rejected for pattern {pat_clean!r}: {reason}"
            )

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    resolved_vendor_name = str(vendor_name).strip()
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        acct_code = _ensure_account_exists(con, target_account_code)
        vid = _ensure_vendor_exists(con, vendor_id)
        if vid is not None and not resolved_vendor_name:
            vrow = con.execute("SELECT name FROM vendors WHERE id = ?", (vid,)).fetchone()
            if vrow is not None:
                resolved_vendor_name = vrow["name"]

        if scope_clean == "client":
            now = _utc_now_iso()
            rule = _upsert_client_rule_tx(
                con,
                pattern=pat_clean,
                target_account_code=acct_code,
                match_type=mt_clean,
                vendor_id=vid,
                auto_approve=bool(auto_approve),
                priority=prio,
                now=now,
            )
            con.execute("COMMIT")
            in_tx = False
            return rule

        ws_template = _detect_workspace_template_on_con(con)
        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    return _upsert_firm_rule(
        pattern=pat_clean,
        target_account_code=acct_code,
        match_type=mt_clean,
        vendor_name=resolved_vendor_name,
        auto_approve=bool(auto_approve),
        priority=prio,
        template=ws_template,
        data_dir=data_dir,
    )


def list_rules(
    slug: str,
    *,
    include_firm: bool = True,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List active and inactive client rules, optionally followed by firm-wide rules."""
    out: List[Dict[str, Any]] = []
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    ws_template = "schedule-c-cash"
    valid_accounts: set[str] = set()
    try:
        ws_template = _detect_workspace_template_on_con(con)
        valid_accounts = {r[0] for r in con.execute("SELECT code FROM accounts").fetchall()}
        if has_smb_schema(con):
            rows = con.execute(
                """
                SELECT r.id, r.pattern, r.match_type, r.target_account_code, r.vendor_id,
                       v.name AS vendor_name, r.auto_approve, r.priority, r.active,
                       r.hit_count, r.version, r.created_at, r.updated_at
                FROM rules r
                LEFT JOIN vendors v ON v.id = r.vendor_id
                ORDER BY r.priority ASC, r.id ASC
                """
            ).fetchall()
            for r in rows:
                out.append(
                    {
                        "id": int(r["id"]),
                        "scope": "client",
                        "pattern": r["pattern"],
                        "match_type": r["match_type"],
                        "target_account_code": r["target_account_code"],
                        "vendor_id": r["vendor_id"],
                        "vendor_name": r["vendor_name"] or "",
                        "auto_approve": bool(r["auto_approve"]),
                        "priority": int(r["priority"]),
                        "active": bool(r["active"]),
                        "hit_count": int(r["hit_count"]),
                        "version": int(r["version"]),
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                    }
                )
    finally:
        con.close()

    if include_firm:
        from .smb_intake import _translate_sched_c_code

        fcon = open_firm_db(_firm_db_for(data_dir))
        try:
            frows = fcon.execute(
                """
                SELECT id, pattern, match_type, target_account_code,
                       COALESCE(template, 'schedule-c-cash') AS template,
                       vendor_name, auto_approve, priority, active, hit_count, version, created_at, updated_at
                FROM firm_rules
                ORDER BY priority ASC, id ASC
                """
            ).fetchall()
            for r in frows:
                rtpl = canonical_template_name(str(r["template"] or "schedule-c-cash"))
                raw_code = str(r["target_account_code"])
                if rtpl == ws_template:
                    eff_code: Optional[str] = raw_code if (not valid_accounts or raw_code in valid_accounts) else None
                elif rtpl == "schedule-c-cash":
                    eff_code = _translate_sched_c_code(raw_code, ws_template, valid_accounts) if valid_accounts else raw_code
                else:
                    eff_code = None
                if eff_code is None:
                    continue
                out.append(
                    {
                        "id": int(r["id"]),
                        "scope": "firm",
                        "template": rtpl,
                        "pattern": r["pattern"],
                        "match_type": r["match_type"],
                        "target_account_code": eff_code,
                        "vendor_id": None,
                        "vendor_name": r["vendor_name"],
                        "auto_approve": bool(r["auto_approve"]),
                        "priority": int(r["priority"]),
                        "active": bool(r["active"]),
                        "hit_count": int(r["hit_count"]),
                        "version": int(r["version"]),
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                    }
                )
        finally:
            fcon.close()

    return out


# ---------------- Reviewer Mutations ----------------


def approve_transactions(
    slug: str,
    bank_txn_ids: List[int],
    *,
    target_account_code: str,
    vendor_id: Optional[int] = None,
    create_rule: bool = False,
    rule_scope: str = "client",
    auto_approve_rule: bool = False,
    rule_pattern: Optional[str] = None,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Approve one or more bank transactions to `status='ready'` on `target_account_code`,
    optionally saving a reusable client- or firm-scoped categorization rule.

    Raises `ValueError` if `auto_approve_rule=True` is requested on a guardrail-blocked payee.
    """
    ids = _normalize_id_list(bank_txn_ids)
    actor_clean = _clean_actor(actor)
    scope_clean = str(rule_scope).strip().lower()
    if create_rule and scope_clean not in VALID_RULE_SCOPES:
        raise ValueError(
            f"Invalid rule_scope {rule_scope!r}. Choose from: {sorted(VALID_RULE_SCOPES)}"
        )

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    created_rule: Optional[Dict[str, Any]] = None
    firm_rule_payload: Optional[Dict[str, Any]] = None
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        acct_code = _ensure_account_exists(con, target_account_code)
        vid = _ensure_vendor_exists(con, vendor_id)
        ws_template = _detect_workspace_template_on_con(con)
        rows = [_fetch_txn_and_review(con, bid) for bid in ids]
        for r in rows:
            _ensure_not_posted(r)
            if acct_code == str(r["bank_account_code"]):
                raise ValueError(
                    f"Self-referencing account {acct_code!r} rejected on bank_txn #{r['bank_txn_id']}: "
                    "cannot code a bank/card line directly to its own GL account (use mark_transfer for transfers)."
                )

        resolved_pattern: Optional[str] = None
        if create_rule:
            if rule_pattern is not None and str(rule_pattern).strip():
                resolved_pattern = str(rule_pattern).strip()
            else:
                first = rows[0]
                resolved_pattern = ((first["norm_payee"] or "").strip() or first["raw_description"].strip())
            if not resolved_pattern:
                raise ValueError("Cannot create rule: empty pattern.")
            if auto_approve_rule:
                blocked, reason = is_auto_approve_blocked(resolved_pattern, resolved_pattern)
                if blocked:
                    raise ValueError(
                        f"Auto-approve rule rejected for pattern {resolved_pattern!r}: {reason}"
                    )
                for r in rows:
                    b2, r2 = is_auto_approve_blocked(r["norm_payee"], r["raw_description"])
                    if b2:
                        payee_label = r["norm_payee"] or r["raw_description"]
                        raise ValueError(
                            f"Auto-approve rule rejected for payee {payee_label!r}: {r2}"
                        )

        now = _utc_now_iso()
        id_set = set(ids)
        for r in rows:
            _unpair_counterpart_if_needed(con, r, actor=actor_clean, now=now, skip_ids=id_set)
            before = _review_snapshot(r)
            final_vid = vid if vid is not None else r["vendor_id"]
            con.execute(
                """
                UPDATE txn_review
                SET status = 'ready',
                    target_account_code = ?,
                    vendor_id = ?,
                    splits_json = '[]',
                    paired_bank_txn_id = NULL,
                    suggestion_source = 'manual',
                    confidence = 1.0,
                    reason = 'Approved by reviewer',
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = '',
                    reviewed_at = '',
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (acct_code, final_vid, actor_clean, now, now, r["bank_txn_id"]),
            )
            after = _review_snapshot(_fetch_txn_and_review(con, r["bank_txn_id"]))
            _log_review_event(con, r["bank_txn_id"], actor_clean, "approve", before, after, now)

        if create_rule and resolved_pattern is not None:
            if scope_clean == "client":
                created_rule = _upsert_client_rule_tx(
                    con,
                    pattern=resolved_pattern,
                    target_account_code=acct_code,
                    match_type="contains",
                    vendor_id=vid,
                    auto_approve=bool(auto_approve_rule),
                    priority=100,
                    now=now,
                )
            else:
                vname = ""
                if vid is not None:
                    vrow = con.execute("SELECT name FROM vendors WHERE id = ?", (vid,)).fetchone()
                    if vrow is not None:
                        vname = vrow["name"]
                firm_rule_payload = {
                    "pattern": resolved_pattern,
                    "target_account_code": acct_code,
                    "match_type": "contains",
                    "vendor_name": vname,
                    "auto_approve": bool(auto_approve_rule),
                    "priority": 100,
                    "template": ws_template,
                }

        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    if firm_rule_payload is not None:
        created_rule = _upsert_firm_rule(**firm_rule_payload, data_dir=data_dir)

    return {
        "updated_count": len(ids),
        "bank_txn_ids": ids,
        "status": "ready",
        "target_account_code": acct_code,
        "vendor_id": vid,
        "rule": created_rule,
    }


def _detect_workspace_template_tx(con: sqlite3.Connection) -> str:
    row = con.execute("SELECT value FROM ext_meta WHERE key = 'template'").fetchone()
    if row and row[0]:
        return canonical_template_name(str(row[0]))
    row2 = con.execute("SELECT value FROM ledger_meta WHERE key = 'template'").fetchone()
    if row2 and row2[0]:
        return canonical_template_name(str(row2[0]))
    return "schedule-c-cash"


def _equity_code_for_owner_flow(template: str, is_outflow: bool) -> Tuple[str, str]:
    """Return `(account_code, reason)` for owner/shareholder/partner draws vs. contributions."""
    canon = canonical_template_name(template)
    if canon == "s-corp-1120s":
        if is_outflow:
            return ("3200", "Shareholder distribution (M-2 / AAA, 0% deductible)")
        return ("3300", "Shareholder capital contribution (equity inflow, 3300)")
    if canon == "partnership-1065":
        if is_outflow:
            return ("3200", "Partner distribution / draw (0% deductible)")
        return ("3100", "Partner capital contribution (equity inflow)")
    if is_outflow:
        return ("3200", "Owner draw / personal spending (0% deductible)")
    return ("3100", "Owner contribution (equity inflow)")


def mark_owner_draw(
    slug: str,
    bank_txn_ids: List[int],
    *,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Mark commingled personal/equity transactions as Draw/Distribution (`3200` for outflows)
    or Capital Contribution (`3300` on `s-corp-1120s`, `3100` on Schedule C / 1065 / Schedule E
    for inflows), clearing any splits/pairs.
    """
    ids = _normalize_id_list(bank_txn_ids)
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        ws_template = _detect_workspace_template_tx(con)

        rows = [_fetch_txn_and_review(con, bid) for bid in ids]
        for r in rows:
            _ensure_not_posted(r)
            if int(r["signed_cents"]) == 0:
                raise ValueError(
                    f"bank_txn #{r['bank_txn_id']} has signed_cents=0 and cannot be marked as owner draw/contribution."
                )

        needed_accts = {
            _equity_code_for_owner_flow(ws_template, int(r["signed_cents"]) < 0)[0]
            for r in rows
        }
        for code in needed_accts:
            _ensure_account_exists(con, code)

        now = _utc_now_iso()
        id_set = set(ids)
        assigned: Dict[int, str] = {}
        for r in rows:
            _unpair_counterpart_if_needed(con, r, actor=actor_clean, now=now, skip_ids=id_set)
            before = _review_snapshot(r)
            is_outflow = int(r["signed_cents"]) < 0
            acct_code, reason = _equity_code_for_owner_flow(ws_template, is_outflow)
            con.execute(
                """
                UPDATE txn_review
                SET status = 'ready',
                    target_account_code = ?,
                    splits_json = '[]',
                    paired_bank_txn_id = NULL,
                    suggestion_source = 'manual',
                    confidence = 1.0,
                    reason = ?,
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = '',
                    reviewed_at = '',
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (acct_code, reason, actor_clean, now, now, r["bank_txn_id"]),
            )
            after = _review_snapshot(_fetch_txn_and_review(con, r["bank_txn_id"]))
            _log_review_event(con, r["bank_txn_id"], actor_clean, "mark_owner_draw", before, after, now)
            assigned[int(r["bank_txn_id"])] = acct_code

        con.execute("COMMIT")
        in_tx = False
        return {
            "updated_count": len(ids),
            "bank_txn_ids": ids,
            "status": "ready",
            "assigned_accounts": assigned,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def mark_transfer(
    slug: str,
    bank_txn_id: int,
    *,
    paired_bank_txn_id: Optional[int] = None,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Mark a bank transaction as either:
      - A symmetrically paired two-statement transfer (`paired_bank_txn_id` given: verifies
        distinct `bank_account_id` and opposite non-zero `signed_cents`, marks both `'ready'`), or
      - An unpaired single-sided transfer routed to `1099 Transfers Clearing` (`paired_bank_txn_id=None`).
    """
    bid = _validate_int_not_bool(bank_txn_id, "bank_txn_id")
    pid = (
        _validate_int_not_bool(paired_bank_txn_id, "paired_bank_txn_id")
        if paired_bank_txn_id is not None
        else None
    )
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        row_a = _fetch_txn_and_review(con, bid)
        _ensure_not_posted(row_a)
        now = _utc_now_iso()

        if pid is not None:
            if pid == bid:
                raise ValueError("Cannot pair a bank transaction with itself.")
            row_b = _fetch_txn_and_review(con, pid)
            _ensure_not_posted(row_b)

            if int(row_a["bank_account_id"]) == int(row_b["bank_account_id"]):
                raise ValueError(
                    "Paired transfer transactions must belong to distinct bank_accounts."
                )
            cents_a = int(row_a["signed_cents"])
            cents_b = int(row_b["signed_cents"])
            if cents_a == 0 or cents_a != -cents_b:
                raise ValueError(
                    f"Paired transfer amounts must be non-zero and exact opposites "
                    f"(got {cents_a} and {cents_b} cents)."
                )

            skip = {bid, pid}
            _unpair_counterpart_if_needed(con, row_a, actor=actor_clean, now=now, skip_ids=skip)
            _unpair_counterpart_if_needed(con, row_b, actor=actor_clean, now=now, skip_ids=skip)

            before_a = _review_snapshot(row_a)
            before_b = _review_snapshot(row_b)

            con.execute(
                """
                UPDATE txn_review
                SET status = 'ready',
                    target_account_code = NULL,
                    splits_json = '[]',
                    paired_bank_txn_id = ?,
                    suggestion_source = 'manual',
                    confidence = 1.0,
                    reason = ?,
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = '',
                    reviewed_at = '',
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (pid, f"Paired transfer with bank_txn #{pid}", actor_clean, now, now, bid),
            )
            con.execute(
                """
                UPDATE txn_review
                SET status = 'ready',
                    target_account_code = NULL,
                    splits_json = '[]',
                    paired_bank_txn_id = ?,
                    suggestion_source = 'manual',
                    confidence = 1.0,
                    reason = ?,
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = '',
                    reviewed_at = '',
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (bid, f"Paired transfer with bank_txn #{bid}", actor_clean, now, now, pid),
            )

            after_a = _review_snapshot(_fetch_txn_and_review(con, bid))
            after_b = _review_snapshot(_fetch_txn_and_review(con, pid))
            _log_review_event(con, bid, actor_clean, "mark_transfer_pair", before_a, after_a, now)
            _log_review_event(con, pid, actor_clean, "mark_transfer_pair", before_b, after_b, now)

            con.execute("COMMIT")
            in_tx = False
            return {
                "mode": "paired",
                "bank_txn_ids": [bid, pid],
                "status": "ready",
            }

        # Unpaired single-sided transfer -> 1099 Transfers Clearing
        _ensure_account_exists(con, "1099")
        _unpair_counterpart_if_needed(con, row_a, actor=actor_clean, now=now)
        before_a = _review_snapshot(row_a)
        con.execute(
            """
            UPDATE txn_review
            SET status = 'ready',
                target_account_code = '1099',
                splits_json = '[]',
                paired_bank_txn_id = NULL,
                suggestion_source = 'manual',
                confidence = 1.0,
                reason = 'Unpaired transfer routed to 1099 Transfers Clearing',
                prepared_by = ?,
                prepared_at = ?,
                reviewed_by = '',
                reviewed_at = '',
                updated_at = ?
            WHERE bank_txn_id = ?
            """,
            (actor_clean, now, now, bid),
        )
        after_a = _review_snapshot(_fetch_txn_and_review(con, bid))
        _log_review_event(con, bid, actor_clean, "mark_transfer_clearing", before_a, after_a, now)

        con.execute("COMMIT")
        in_tx = False
        return {
            "mode": "clearing",
            "bank_txn_ids": [bid],
            "target_account_code": "1099",
            "status": "ready",
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def _validate_and_normalize_splits(
    con: sqlite3.Connection,
    splits: List[Dict[str, Any]],
    expected_signed_cents: int,
) -> List[Dict[str, Any]]:
    if not isinstance(splits, list) or len(splits) < 2:
        raise ValueError("splits must be a list of at least 2 split items.")
    if expected_signed_cents == 0:
        raise ValueError("Cannot split a zero-cent transaction.")

    normalized: List[Dict[str, Any]] = []
    running_sum = 0
    for idx, item in enumerate(splits):
        if not isinstance(item, dict):
            raise ValueError(f"Split item #{idx} must be a dict.")
        acct = _ensure_account_exists(con, item.get("account_code", ""))
        sc = _validate_int_not_bool(item.get("signed_cents"), f"splits[{idx}].signed_cents")
        if sc == 0:
            raise ValueError(f"splits[{idx}].signed_cents must be non-zero.")
        memo = str(item.get("memo", "")).strip()
        vid = _ensure_vendor_exists(con, item.get("vendor_id"))
        running_sum += sc
        normalized.append(
            {
                "account_code": acct,
                "signed_cents": sc,
                "memo": memo,
                "vendor_id": vid,
            }
        )

    if running_sum != expected_signed_cents:
        raise ValueError(
            f"Split algebraic sum ({running_sum} cents) does not equal "
            f"transaction signed_cents ({expected_signed_cents} cents)."
        )
    return normalized


def split_transaction(
    slug: str,
    bank_txn_id: int,
    splits: List[Dict[str, Any]],
    *,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Assign algebraic mixed-sign splits (`sum(s["signed_cents"]) == bank_txn.signed_cents`)
    to a bank transaction and mark it `status='ready'`.

    Supports both standard expense splits (e.g., loan principal + interest) and net-deposit
    gross-ups (e.g., Stripe `+$971` -> `+$1,000` Gross Receipts `4010` + `-$29` Fee `6272`).
    """
    bid = _validate_int_not_bool(bank_txn_id, "bank_txn_id")
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        row = _fetch_txn_and_review(con, bid)
        _ensure_not_posted(row)
        expected = int(row["signed_cents"])
        normalized = _validate_and_normalize_splits(con, splits, expected)
        bank_acct_code = str(row["bank_account_code"])
        for sp in normalized:
            if sp["account_code"] == bank_acct_code:
                raise ValueError(
                    f"Self-referencing split account {bank_acct_code!r} rejected on bank_txn #{bid}: "
                    "split lines cannot target the transaction's own bank/card GL account."
                )

        now = _utc_now_iso()
        _unpair_counterpart_if_needed(con, row, actor=actor_clean, now=now)
        before = _review_snapshot(row)
        splits_json = json.dumps(normalized, sort_keys=True, separators=(",", ":"))

        con.execute(
            """
            UPDATE txn_review
            SET status = 'ready',
                target_account_code = NULL,
                splits_json = ?,
                paired_bank_txn_id = NULL,
                suggestion_source = 'manual',
                confidence = 1.0,
                reason = ?,
                prepared_by = ?,
                prepared_at = ?,
                reviewed_by = '',
                reviewed_at = '',
                updated_at = ?
            WHERE bank_txn_id = ?
            """,
            (splits_json, f"Split across {len(normalized)} accounts", actor_clean, now, now, bid),
        )
        after = _review_snapshot(_fetch_txn_and_review(con, bid))
        _log_review_event(con, bid, actor_clean, "split", before, after, now)

        con.execute("COMMIT")
        in_tx = False
        return {
            "bank_txn_id": bid,
            "status": "ready",
            "signed_cents": expected,
            "splits": normalized,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def flag_ask_client(
    slug: str,
    bank_txn_ids: List[int],
    question: str,
    *,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Flag one or more bank transactions as `ask_client` with a question for the business owner."""
    ids = _normalize_id_list(bank_txn_ids)
    q_clean = str(question).strip()
    if not q_clean:
        raise ValueError("question is required when flagging transactions for client follow-up.")
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        rows = [_fetch_txn_and_review(con, bid) for bid in ids]
        for r in rows:
            _ensure_not_posted(r)

        now = _utc_now_iso()
        for r in rows:
            before = _review_snapshot(r)
            con.execute(
                """
                UPDATE txn_review
                SET status = 'ask_client',
                    client_question = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (q_clean, now, r["bank_txn_id"]),
            )
            after = _review_snapshot(_fetch_txn_and_review(con, r["bank_txn_id"]))
            _log_review_event(con, r["bank_txn_id"], actor_clean, "flag_ask_client", before, after, now)

        con.execute("COMMIT")
        in_tx = False
        return {
            "updated_count": len(ids),
            "bank_txn_ids": ids,
            "status": "ask_client",
            "question": q_clean,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def resolve_client_answer(
    slug: str,
    bank_txn_id: int,
    answer: str,
    *,
    target_account_code: Optional[str] = None,
    vendor_id: Optional[int] = None,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Record a client's answer on a transaction. If `target_account_code` is provided,
    promotes directly to `status='ready'`; otherwise returns to `status='needs_review'`.
    """
    bid = _validate_int_not_bool(bank_txn_id, "bank_txn_id")
    ans_clean = str(answer).strip()
    if not ans_clean:
        raise ValueError("answer is required.")
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        row = _fetch_txn_and_review(con, bid)
        _ensure_not_posted(row)
        acct_code = (
            _ensure_account_exists(con, target_account_code)
            if target_account_code is not None
            else None
        )
        if acct_code is not None and acct_code == str(row["bank_account_code"]):
            raise ValueError(
                f"Self-referencing account {acct_code!r} rejected on bank_txn #{bid}: "
                "cannot code a bank/card line directly to its own GL account (use mark_transfer for transfers)."
            )
        vid = _ensure_vendor_exists(con, vendor_id)
        final_vid = vid if vid is not None else row["vendor_id"]

        now = _utc_now_iso()
        before = _review_snapshot(row)

        if acct_code is not None:
            _unpair_counterpart_if_needed(con, row, actor=actor_clean, now=now)
            new_status = "ready"
            con.execute(
                """
                UPDATE txn_review
                SET status = 'ready',
                    client_answer = ?,
                    target_account_code = ?,
                    vendor_id = ?,
                    splits_json = '[]',
                    paired_bank_txn_id = NULL,
                    suggestion_source = 'manual',
                    confidence = 1.0,
                    reason = ?,
                    prepared_by = ?,
                    prepared_at = ?,
                    reviewed_by = '',
                    reviewed_at = '',
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (ans_clean, acct_code, final_vid, f"Resolved from client answer: {ans_clean}", actor_clean, now, now, bid),
            )
            final_acct = acct_code
        else:
            new_status = "needs_review"
            con.execute(
                """
                UPDATE txn_review
                SET status = 'needs_review',
                    client_answer = ?,
                    vendor_id = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (ans_clean, final_vid, now, bid),
            )
            final_acct = row["target_account_code"]

        after = _review_snapshot(_fetch_txn_and_review(con, bid))
        _log_review_event(con, bid, actor_clean, "resolve_client_answer", before, after, now)

        con.execute("COMMIT")
        in_tx = False
        return {
            "bank_txn_id": bid,
            "status": new_status,
            "client_answer": ans_clean,
            "target_account_code": final_acct,
            "vendor_id": final_vid,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def import_ask_client_answers(
    slug: str,
    *,
    csv_text: Optional[str] = None,
    answers: Optional[Sequence[Dict[str, Any]]] = None,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Round-trip bulk importer for client Q&A spreadsheets (`export_ask_client_sheet(fmt='csv')`)
    or structured JSON answer lists.

    - Strips leading `'` formula-neutralization prefixes produced by `_csv_safe_cell`.
    - Skips rows where `your_answer` / `answer` is blank so partially completed sheets import cleanly.
    - Applies optional `target_account_code` (`account_code`) and `vendor_id` columns if present.
    """
    import csv
    import io

    if (csv_text is None and answers is None) or (csv_text is not None and answers is not None):
        raise ValueError("Provide exactly one of `csv_text` or `answers`.")

    def _strip_csv_quote(val: Any) -> str:
        s = str(val or "").strip()
        if len(s) >= 2 and s[0] == "'" and s[1] in ("=", "+", "-", "@", "\t", "\r"):
            return s[1:].strip()
        return s

    parsed_items: List[Dict[str, Any]] = []
    if csv_text is not None:
        raw = str(csv_text).lstrip("\ufeff")
        if not raw.strip():
            raise ValueError("csv_text is empty.")
        reader = csv.DictReader(io.StringIO(raw))
        if not reader.fieldnames:
            raise ValueError("Client answers CSV is missing a header row.")
        norm_headers = {h.strip().lower(): h for h in reader.fieldnames if h}
        id_col = norm_headers.get("bank_txn_id") or norm_headers.get("txn_id")
        ans_col = (
            norm_headers.get("your_answer")
            or norm_headers.get("client_answer")
            or norm_headers.get("answer")
        )
        acct_col = norm_headers.get("target_account_code") or norm_headers.get("account_code")
        vid_col = norm_headers.get("vendor_id")
        if not id_col or not ans_col:
            raise ValueError(
                "Client answers CSV must contain 'bank_txn_id' and 'your_answer' (or 'answer') columns."
            )
        for row_idx, row in enumerate(reader, start=2):
            raw_id = (row.get(id_col) or "").strip()
            if not raw_id:
                continue
            try:
                bid = int(raw_id)
            except ValueError as exc:
                raise ValueError(f"Invalid bank_txn_id {raw_id!r} on CSV line {row_idx}.") from exc
            ans_txt = _strip_csv_quote(row.get(ans_col))
            acct_txt = _strip_csv_quote(row.get(acct_col)) if acct_col else ""
            vid_val: Optional[int] = None
            if vid_col and (row.get(vid_col) or "").strip():
                try:
                    vid_val = int(str(row[vid_col]).strip())
                except ValueError as exc:
                    raise ValueError(f"Invalid vendor_id {row[vid_col]!r} on CSV line {row_idx}.") from exc
            parsed_items.append(
                {
                    "bank_txn_id": bid,
                    "answer": ans_txt,
                    "target_account_code": acct_txt or None,
                    "vendor_id": vid_val,
                }
            )
    else:
        if not isinstance(answers, (list, tuple)):
            raise ValueError("answers must be a list of answer objects.")
        for idx, item in enumerate(answers):
            if not isinstance(item, dict):
                raise ValueError(f"answers[{idx}] must be an object.")
            bid = _validate_int_not_bool(item.get("bank_txn_id"), f"answers[{idx}].bank_txn_id")
            ans_txt = _strip_csv_quote(item.get("answer") or item.get("your_answer") or item.get("client_answer"))
            raw_acct = item.get("target_account_code") or item.get("account_code")
            acct_txt = str(raw_acct).strip() if raw_acct else ""
            vid_val = (
                _validate_int_not_bool(item["vendor_id"], f"answers[{idx}].vendor_id")
                if item.get("vendor_id") is not None
                else None
            )
            parsed_items.append(
                {
                    "bank_txn_id": bid,
                    "answer": ans_txt,
                    "target_account_code": acct_txt or None,
                    "vendor_id": vid_val,
                }
            )

    resolved: List[Dict[str, Any]] = []
    skipped_blank = 0
    for item in parsed_items:
        if not item["answer"]:
            skipped_blank += 1
            continue
        res = resolve_client_answer(
            slug,
            item["bank_txn_id"],
            item["answer"],
            target_account_code=item["target_account_code"],
            vendor_id=item["vendor_id"],
            actor=actor,
            data_dir=data_dir,
        )
        resolved.append(res)

    return {
        "resolved_count": len(resolved),
        "skipped_blank_count": skipped_blank,
        "resolved": resolved,
    }


def exclude_duplicate(
    slug: str,
    bank_txn_ids: List[int],
    reason: str,
    *,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Mark one or more unposted transactions as `excluded_dup` with an audit reason."""
    ids = _normalize_id_list(bank_txn_ids)
    reason_clean = str(reason).strip()
    if not reason_clean:
        raise ValueError("reason is required when excluding duplicate transactions.")
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        rows = [_fetch_txn_and_review(con, bid) for bid in ids]
        for r in rows:
            _ensure_not_posted(r)

        now = _utc_now_iso()
        id_set = set(ids)
        for r in rows:
            _unpair_counterpart_if_needed(con, r, actor=actor_clean, now=now, skip_ids=id_set)
            before = _review_snapshot(r)
            con.execute(
                """
                UPDATE txn_review
                SET status = 'excluded_dup',
                    paired_bank_txn_id = NULL,
                    reason = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (reason_clean, now, r["bank_txn_id"]),
            )
            after = _review_snapshot(_fetch_txn_and_review(con, r["bank_txn_id"]))
            _log_review_event(con, r["bank_txn_id"], actor_clean, "exclude_duplicate", before, after, now)

        con.execute("COMMIT")
        in_tx = False
        return {
            "updated_count": len(ids),
            "bank_txn_ids": ids,
            "status": "excluded_dup",
            "reason": reason_clean,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


# ---------------- Atomic Batch Posting ----------------


def _propagate_receipt_links(
    con: sqlite3.Connection,
    bank_txn_id: int,
    entry_id: int,
    vendor_id: Optional[int],
    now: str,
) -> None:
    """Propagate any pre-attached `receipt_attachments` for `bank_txn_id` into append-only `entry_links`."""
    rows = con.execute(
        "SELECT id, source_document_id FROM receipt_attachments WHERE bank_txn_id = ?",
        (bank_txn_id,),
    ).fetchall()
    for r in rows:
        doc_id = int(r["source_document_id"])
        existing = con.execute(
            """
            SELECT 1 FROM entry_links
            WHERE entry_id = ? AND source_document_id = ? AND link_type = 'receipt'
            LIMIT 1
            """,
            (entry_id, doc_id),
        ).fetchone()
        if existing is None:
            con.execute(
                """
                INSERT INTO entry_links(
                    entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                ) VALUES (?, ?, ?, ?, 'receipt', ?)
                """,
                (entry_id, bank_txn_id, doc_id, vendor_id, now),
            )
        con.execute(
            "UPDATE receipt_attachments SET entry_id = ?, matched_at = CASE WHEN matched_at = '' THEN ? ELSE matched_at END WHERE id = ?",
            (entry_id, now, int(r["id"])),
        )


def signoff_review_transactions(
    slug: str,
    bank_txn_ids: List[int],
    *,
    reviewer: str,
    note: str = "",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Record independent Reviewer sign-off on one or more `status='ready'` transactions.

    Enforces segregation of duties: `reviewer` must be non-empty and strictly distinct
    (case-insensitive) from `prepared_by`. Appends an immutable `review_events` row
    (`action='reviewer_signoff'`) for every signed transaction.
    """
    ids = _normalize_id_list(bank_txn_ids)
    reviewer_clean = str(reviewer or "").strip()
    if not reviewer_clean:
        raise ValueError("reviewer name is required for two-step sign-off.")
    note_clean = str(note or "").strip()

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        rows = [_fetch_txn_and_review(con, bid) for bid in ids]
        for r in rows:
            if r["status"] != "ready":
                raise ValueError(
                    f"bank_txn #{r['bank_txn_id']} has status={r['status']!r}; only 'ready' transactions can receive reviewer sign-off."
                )
            prep = str(r["prepared_by"] or "").strip()
            if prep and prep.lower() == reviewer_clean.lower():
                raise ValueError(
                    f"Segregation of duties violation on bank_txn #{r['bank_txn_id']}: "
                    f"reviewer ({reviewer_clean!r}) must be distinct from preparer ({prep!r})."
                )

        now = _utc_now_iso()
        for r in rows:
            before = _review_snapshot(r)
            con.execute(
                """
                UPDATE txn_review
                SET reviewed_by = ?,
                    reviewed_at = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (reviewer_clean, now, now, r["bank_txn_id"]),
            )
            after = _review_snapshot(_fetch_txn_and_review(con, r["bank_txn_id"]))
            if note_clean:
                after["signoff_note"] = note_clean
            _log_review_event(con, r["bank_txn_id"], reviewer_clean, "reviewer_signoff", before, after, now)

        con.execute("COMMIT")
        in_tx = False
        return {
            "signed_off_count": len(ids),
            "bank_txn_ids": ids,
            "reviewer": reviewer_clean,
            "reviewed_at": now,
            "note": note_clean,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def post_ready_transactions(
    slug: str,
    *,
    batch_id: Optional[int] = None,
    bank_txn_ids: Optional[List[int]] = None,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Atomically post all eligible `status='ready'` transactions inside ONE `BEGIN IMMEDIATE`
    SQLite transaction using `_insert_entry_tx`.

    - Standard / clearing / owner-draw lines: `reference = f"TXN:{fingerprint}"`
    - Algebraic mixed-sign splits: `reference = f"TXN:{fingerprint}"` with exact balance check
    - Paired transfers: deduplicated into ONE journal entry with
      `reference = f"XFER:{min(fp_a, fp_b)}:{max(fp_a, fp_b)}"`, marking both `txn_review`
      rows `status='posted'` and inserting two `entry_links` rows (one per bank line).
    """
    actor_clean = _clean_actor(actor)
    explicit_ids: Optional[List[int]] = None
    if bank_txn_ids is not None:
        if len(bank_txn_ids) == 0:
            return {
                "posted_entries": 0,
                "posted_txns": 0,
                "paired_transfers_posted": 0,
                "entry_ids": [],
                "bank_txn_ids": [],
                "entries": [],
            }
        explicit_ids = _normalize_id_list(bank_txn_ids)

    batch_filter: Optional[int] = None
    if batch_id is not None:
        batch_filter = _validate_int_not_bool(batch_id, "batch_id")

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        fund_code = _get_default_fund_code(con)

        if explicit_ids is not None:
            eligible_rows: List[sqlite3.Row] = []
            for bid in explicit_ids:
                row = _fetch_txn_and_review(con, bid)
                if row["status"] != "ready":
                    raise ValueError(
                        f"bank_txn #{bid} has status={row['status']!r}, expected 'ready'."
                    )
                if batch_filter is not None and int(row["batch_id"]) != batch_filter:
                    raise ValueError(
                        f"bank_txn #{bid} belongs to batch #{row['batch_id']}, not batch #{batch_filter}."
                    )
                eligible_rows.append(row)
            eligible_rows.sort(key=lambda r: (r["txn_date"], int(r["bank_txn_id"])))
        else:
            sql = """
                SELECT bt.id AS bank_txn_id, bt.batch_id, bt.bank_account_id, bt.txn_date,
                       bt.raw_description, bt.norm_payee, bt.signed_cents, bt.fingerprint,
                       ba.account_code AS bank_account_code, ba.kind AS bank_kind,
                       ib.source_document_id,
                       tr.status, tr.target_account_code, tr.vendor_id, tr.splits_json,
                       tr.paired_bank_txn_id, tr.suggestion_source, tr.confidence, tr.reason,
                       tr.guardrail_flags_json, tr.de_minimis_flag, tr.client_question,
                       tr.client_answer, tr.posted_entry_id,
                       tr.prepared_by, tr.prepared_at, tr.reviewed_by, tr.reviewed_at,
                       tr.updated_at
                FROM bank_txns bt
                JOIN bank_accounts ba ON ba.id = bt.bank_account_id
                JOIN import_batches ib ON ib.id = bt.batch_id
                JOIN txn_review tr ON tr.bank_txn_id = bt.id
                WHERE tr.status = 'ready'
            """
            params: List[Any] = []
            if batch_filter is not None:
                sql += " AND bt.batch_id = ?"
                params.append(batch_filter)
            sql += " ORDER BY bt.txn_date ASC, bt.id ASC"
            eligible_rows = con.execute(sql, params).fetchall()

        policy = get_workspace_policy(con)
        if policy.get("require_two_step_signoff", False) and eligible_rows:
            unsigned_ids: List[int] = []
            same_actor_ids: List[int] = []
            missing_prep_ids: List[int] = []
            for row in eligible_rows:
                prep = str(row["prepared_by"] or "").strip()
                rev = str(row["reviewed_by"] or "").strip()
                if not prep:
                    missing_prep_ids.append(int(row["bank_txn_id"]))
                if not rev:
                    unsigned_ids.append(int(row["bank_txn_id"]))
                elif prep and rev.lower() == prep.lower():
                    same_actor_ids.append(int(row["bank_txn_id"]))
            if unsigned_ids or same_actor_ids or missing_prep_ids:
                parts: List[str] = []
                if missing_prep_ids:
                    parts.append(f"missing preparer attribution on bank_txn(s): {missing_prep_ids}")
                if unsigned_ids:
                    parts.append(f"missing reviewer sign-off on bank_txn(s): {unsigned_ids}")
                if same_actor_ids:
                    parts.append(f"preparer and reviewer are identical on bank_txn(s): {same_actor_ids}")
                raise ValueError(
                    "Two-step sign-off required by workspace policy before posting: "
                    + "; ".join(parts)
                    + ". Run review sign-off by a distinct reviewer first."
                )

        now = _utc_now_iso()
        visited: set[int] = set()
        entries_posted: List[Dict[str, Any]] = []
        posted_txn_ids: List[int] = []
        paired_transfers_count = 0

        for row in eligible_rows:
            bid = int(row["bank_txn_id"])
            if bid in visited:
                continue

            # Case 1: Paired two-statement transfer
            if row["paired_bank_txn_id"] is not None:
                other_id = int(row["paired_bank_txn_id"])
                other = _fetch_txn_and_review(con, other_id)
                if other["status"] != "ready":
                    raise ValueError(
                        f"Cannot post paired transfer #{bid} <-> #{other_id}: "
                        f"counterpart #{other_id} has status={other['status']!r}, expected 'ready'."
                    )
                if policy.get("require_two_step_signoff", False):
                    other_prep = str(other["prepared_by"] or "").strip()
                    other_rev = str(other["reviewed_by"] or "").strip()
                    if not other_prep or not other_rev:
                        raise ValueError(
                            f"Two-step sign-off required by workspace policy before posting paired transfer "
                            f"#{bid} <-> #{other_id}: counterpart #{other_id} is missing preparer or reviewer sign-off."
                        )
                    if other_rev.lower() == other_prep.lower():
                        raise ValueError(
                            f"Two-step sign-off required by workspace policy before posting paired transfer "
                            f"#{bid} <-> #{other_id}: counterpart #{other_id} has identical preparer and reviewer ({other_prep!r})."
                        )
                if other["paired_bank_txn_id"] != bid:
                    raise ValueError(
                        f"Broken transfer pairing: bank_txn #{bid} points to #{other_id}, "
                        f"but #{other_id} points to {other['paired_bank_txn_id']!r}."
                    )
                if int(row["bank_account_id"]) == int(other["bank_account_id"]):
                    raise ValueError(
                        f"Paired transfer #{bid} <-> #{other_id} must be on distinct bank accounts."
                    )
                cents_a = int(row["signed_cents"])
                cents_b = int(other["signed_cents"])
                if cents_a == 0 or cents_a != -cents_b:
                    raise ValueError(
                        f"Paired transfer #{bid} <-> #{other_id} amounts must be non-zero opposites "
                        f"({cents_a} vs {cents_b})."
                    )

                inflow, outflow = (row, other) if cents_a > 0 else (other, row)
                abs_cents = int(inflow["signed_cents"])
                fp_min, fp_max = sorted([row["fingerprint"], other["fingerprint"]])
                label = outflow["norm_payee"] or outflow["raw_description"]

                if outflow["txn_date"] == inflow["txn_date"]:
                    ref = f"XFER:{fp_min}:{fp_max}"
                    edate = outflow["txn_date"]
                    desc = f"Transfer {outflow['bank_account_code']} -> {inflow['bank_account_code']}: {label}"
                    norm_lines = [
                        {
                            "account_code": inflow["bank_account_code"],
                            "debit_cents": abs_cents,
                            "credit_cents": 0,
                            "memo": f"Transfer in: {inflow['raw_description']}",
                        },
                        {
                            "account_code": outflow["bank_account_code"],
                            "debit_cents": 0,
                            "credit_cents": abs_cents,
                            "memo": f"Transfer out: {outflow['raw_description']}",
                        },
                    ]
                    je_res = _insert_entry_tx(
                        con,
                        entry_date=edate,
                        fund_code=fund_code,
                        description=desc,
                        norm_lines=norm_lines,
                        dr_sum=abs_cents,
                        reference=ref,
                    )
                    entry_id = int(je_res["entry_id"])

                    for side in (row, other):
                        sid = int(side["bank_txn_id"])
                        before = _review_snapshot(side)
                        con.execute(
                            """
                            INSERT INTO entry_links(
                                entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                            ) VALUES (?, ?, ?, ?, 'transfer_pair', ?)
                            """,
                            (entry_id, sid, side["source_document_id"], side["vendor_id"], now),
                        )
                        _propagate_receipt_links(con, sid, entry_id, side["vendor_id"], now)
                        con.execute(
                            """
                            UPDATE txn_review
                            SET status = 'posted',
                                posted_entry_id = ?,
                                updated_at = ?
                            WHERE bank_txn_id = ?
                            """,
                            (entry_id, now, sid),
                        )
                        after = _review_snapshot(_fetch_txn_and_review(con, sid))
                        _log_review_event(con, sid, actor_clean, "post", before, after, now)
                        visited.add(sid)
                        posted_txn_ids.append(sid)

                    paired_transfers_count += 1
                    entries_posted.append(
                        {
                            **je_res,
                            "reference": ref,
                            "bank_txn_ids": [bid, other_id],
                            "link_type": "transfer_pair",
                        }
                    )
                else:
                    # Cross-date paired transfer: post two balanced JEs through 1099 (Transfers Clearing)
                    # on each leg's respective txn_date so period-end bank balances never distort across cutoffs.
                    clearing_acct = _ensure_account_exists(con, "1099")
                    legs = [
                        (
                            outflow["txn_date"],
                            0,
                            outflow,
                            f"XFER:{fp_min}:{fp_max}:OUT",
                            f"Transfer out {outflow['bank_account_code']} -> {clearing_acct} ({inflow['bank_account_code']}): {label}",
                            [
                                {
                                    "account_code": clearing_acct,
                                    "debit_cents": abs_cents,
                                    "credit_cents": 0,
                                    "memo": f"Transfer out to clearing: {outflow['raw_description']}",
                                },
                                {
                                    "account_code": outflow["bank_account_code"],
                                    "debit_cents": 0,
                                    "credit_cents": abs_cents,
                                    "memo": f"Transfer out: {outflow['raw_description']}",
                                },
                            ],
                        ),
                        (
                            inflow["txn_date"],
                            1,
                            inflow,
                            f"XFER:{fp_min}:{fp_max}:IN",
                            f"Transfer in {clearing_acct} -> {inflow['bank_account_code']} ({outflow['bank_account_code']}): {label}",
                            [
                                {
                                    "account_code": inflow["bank_account_code"],
                                    "debit_cents": abs_cents,
                                    "credit_cents": 0,
                                    "memo": f"Transfer in: {inflow['raw_description']}",
                                },
                                {
                                    "account_code": clearing_acct,
                                    "debit_cents": 0,
                                    "credit_cents": abs_cents,
                                    "memo": f"Transfer in from clearing: {inflow['raw_description']}",
                                },
                            ],
                        ),
                    ]
                    legs.sort(key=lambda item: (item[0], item[1]))
                    for leg_date, _ord, side, leg_ref, leg_desc, leg_lines in legs:
                        sid = int(side["bank_txn_id"])
                        je_res = _insert_entry_tx(
                            con,
                            entry_date=leg_date,
                            fund_code=fund_code,
                            description=leg_desc,
                            norm_lines=leg_lines,
                            dr_sum=abs_cents,
                            reference=leg_ref,
                        )
                        entry_id = int(je_res["entry_id"])
                        before = _review_snapshot(side)
                        con.execute(
                            """
                            INSERT INTO entry_links(
                                entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                            ) VALUES (?, ?, ?, ?, 'transfer_pair', ?)
                            """,
                            (entry_id, sid, side["source_document_id"], side["vendor_id"], now),
                        )
                        _propagate_receipt_links(con, sid, entry_id, side["vendor_id"], now)
                        con.execute(
                            """
                            UPDATE txn_review
                            SET status = 'posted',
                                posted_entry_id = ?,
                                updated_at = ?
                            WHERE bank_txn_id = ?
                            """,
                            (entry_id, now, sid),
                        )
                        after = _review_snapshot(_fetch_txn_and_review(con, sid))
                        _log_review_event(con, sid, actor_clean, "post", before, after, now)
                        visited.add(sid)
                        posted_txn_ids.append(sid)
                        entries_posted.append(
                            {
                                **je_res,
                                "reference": leg_ref,
                                "bank_txn_ids": [sid],
                                "link_type": "transfer_pair",
                            }
                        )
                    paired_transfers_count += 1
                continue

            # Case 2: Algebraic mixed-sign splits
            splits = _safe_json_list(row["splits_json"])
            sc = int(row["signed_cents"])
            if sc == 0:
                raise ValueError(f"bank_txn #{bid} has signed_cents=0 and cannot be posted.")

            if splits:
                norm_splits = _validate_and_normalize_splits(con, splits, sc)
                bank_acct_code = str(row["bank_account_code"])
                for s in norm_splits:
                    if s["account_code"] == bank_acct_code:
                        raise ValueError(
                            f"Self-referencing split account {bank_acct_code!r} rejected on bank_txn #{bid}: "
                            "split lines cannot target the transaction's own bank/card GL account."
                        )
                norm_lines = []
                if sc > 0:
                    norm_lines.append(
                        {
                            "account_code": row["bank_account_code"],
                            "debit_cents": sc,
                            "credit_cents": 0,
                            "memo": row["raw_description"],
                        }
                    )
                else:
                    norm_lines.append(
                        {
                            "account_code": row["bank_account_code"],
                            "debit_cents": 0,
                            "credit_cents": abs(sc),
                            "memo": row["raw_description"],
                        }
                    )
                for s in norm_splits:
                    ssc = int(s["signed_cents"])
                    if ssc < 0:
                        norm_lines.append(
                            {
                                "account_code": s["account_code"],
                                "debit_cents": abs(ssc),
                                "credit_cents": 0,
                                "memo": s["memo"] or row["raw_description"],
                            }
                        )
                    else:
                        norm_lines.append(
                            {
                                "account_code": s["account_code"],
                                "debit_cents": 0,
                                "credit_cents": ssc,
                                "memo": s["memo"] or row["raw_description"],
                            }
                        )

                dr_sum = sum(l["debit_cents"] for l in norm_lines)
                cr_sum = sum(l["credit_cents"] for l in norm_lines)
                if dr_sum != cr_sum or dr_sum <= 0:
                    raise ValueError(
                        f"Internal split balance failure on bank_txn #{bid}: DR={dr_sum} != CR={cr_sum}"
                    )

                ref = f"TXN:{row['fingerprint']}"
                desc = f"{row['norm_payee'] or row['raw_description']} (Split)"
                je_res = _insert_entry_tx(
                    con,
                    entry_date=row["txn_date"],
                    fund_code=fund_code,
                    description=desc,
                    norm_lines=norm_lines,
                    dr_sum=dr_sum,
                    reference=ref,
                )
                entry_id = int(je_res["entry_id"])

                split_vendors = list(
                    dict.fromkeys(
                        s["vendor_id"] for s in norm_splits if s.get("vendor_id") is not None
                    )
                )
                if len(split_vendors) > 1:
                    for svid in split_vendors:
                        con.execute(
                            """
                            INSERT INTO entry_links(
                                entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                            ) VALUES (?, ?, ?, ?, 'bank_split', ?)
                            """,
                            (entry_id, bid, row["source_document_id"], svid, now),
                        )
                else:
                    link_vid = split_vendors[0] if split_vendors else row["vendor_id"]
                    con.execute(
                        """
                        INSERT INTO entry_links(
                            entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                        ) VALUES (?, ?, ?, ?, 'bank_split', ?)
                        """,
                        (entry_id, bid, row["source_document_id"], link_vid, now),
                    )

                _propagate_receipt_links(
                    con,
                    bid,
                    entry_id,
                    split_vendors[0] if split_vendors else row["vendor_id"],
                    now,
                )
                before = _review_snapshot(row)
                con.execute(
                    """
                    UPDATE txn_review
                    SET status = 'posted',
                        posted_entry_id = ?,
                        updated_at = ?
                    WHERE bank_txn_id = ?
                    """,
                    (entry_id, now, bid),
                )
                after = _review_snapshot(_fetch_txn_and_review(con, bid))
                _log_review_event(con, bid, actor_clean, "post", before, after, now)
                visited.add(bid)
                posted_txn_ids.append(bid)
                entries_posted.append(
                    {
                        **je_res,
                        "reference": ref,
                        "bank_txn_ids": [bid],
                        "link_type": "bank_split",
                    }
                )
                continue

            # Case 3: Standard single-target entry (expense, revenue, owner draw, or 1099 clearing)
            target_acct = row["target_account_code"]
            if not target_acct:
                raise ValueError(
                    f"Ready bank_txn #{bid} has no target_account_code, splits, or paired_bank_txn_id."
                )
            _ensure_account_exists(con, target_acct)
            if str(target_acct) == str(row["bank_account_code"]):
                raise ValueError(
                    f"Self-referencing account {target_acct!r} rejected on bank_txn #{bid}: "
                    "cannot post a bank/card line directly to its own GL account (use mark_transfer for transfers)."
                )

            abs_cents = abs(sc)
            if sc < 0:
                norm_lines = [
                    {
                        "account_code": target_acct,
                        "debit_cents": abs_cents,
                        "credit_cents": 0,
                        "memo": row["raw_description"],
                    },
                    {
                        "account_code": row["bank_account_code"],
                        "debit_cents": 0,
                        "credit_cents": abs_cents,
                        "memo": row["raw_description"],
                    },
                ]
            else:
                norm_lines = [
                    {
                        "account_code": row["bank_account_code"],
                        "debit_cents": abs_cents,
                        "credit_cents": 0,
                        "memo": row["raw_description"],
                    },
                    {
                        "account_code": target_acct,
                        "debit_cents": 0,
                        "credit_cents": abs_cents,
                        "memo": row["raw_description"],
                    },
                ]

            ref = f"TXN:{row['fingerprint']}"
            desc = row["norm_payee"] or row["raw_description"]
            je_res = _insert_entry_tx(
                con,
                entry_date=row["txn_date"],
                fund_code=fund_code,
                description=desc,
                norm_lines=norm_lines,
                dr_sum=abs_cents,
                reference=ref,
            )
            entry_id = int(je_res["entry_id"])

            con.execute(
                """
                INSERT INTO entry_links(
                    entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                ) VALUES (?, ?, ?, ?, 'bank_post', ?)
                """,
                (entry_id, bid, row["source_document_id"], row["vendor_id"], now),
            )
            _propagate_receipt_links(con, bid, entry_id, row["vendor_id"], now)
            before = _review_snapshot(row)
            con.execute(
                """
                UPDATE txn_review
                SET status = 'posted',
                    posted_entry_id = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (entry_id, now, bid),
            )
            after = _review_snapshot(_fetch_txn_and_review(con, bid))
            _log_review_event(con, bid, actor_clean, "post", before, after, now)
            visited.add(bid)
            posted_txn_ids.append(bid)
            entries_posted.append(
                {
                    **je_res,
                    "reference": ref,
                    "bank_txn_ids": [bid],
                    "link_type": "bank_post",
                }
            )

        con.execute("COMMIT")
        in_tx = False
        return {
            "posted_entries": len(entries_posted),
            "posted_txns": len(posted_txn_ids),
            "paired_transfers_posted": paired_transfers_count,
            "entry_ids": [int(e["entry_id"]) for e in entries_posted],
            "bank_txn_ids": posted_txn_ids,
            "entries": entries_posted,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


# ---------------- Post-Posting Corrections ----------------


def reclass_posted_entry(
    slug: str,
    entry_id: int,
    *,
    from_account_code: str,
    to_account_code: str,
    amount_cents: int,
    reclass_date: str,
    reason: str,
    side_to_move: Optional[str] = None,
    vendor_id: Optional[int] = None,
    actor: str = "cpa",
    reviewed_by: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Post a linked reclassifying journal entry (`reference=f"RECLASS:{entry_id}"`)
    moving `amount_cents` from `from_account_code` to `to_account_code` without
    mutating the original immutable journal entry.
    """
    orig_id = _validate_int_not_bool(entry_id, "entry_id")
    amt = _validate_int_not_bool(amount_cents, "amount_cents")
    if amt <= 0:
        raise ValueError("amount_cents must be a positive integer.")
    rdate = validate_iso_date(reclass_date, "reclass_date")
    reason_clean = str(reason).strip()
    if not reason_clean:
        raise ValueError("reason is required for reclass entries.")
    actor_clean = _clean_actor(actor)

    explicit_side: Optional[str] = None
    if side_to_move is not None:
        s_up = str(side_to_move).strip().upper()
        if s_up not in ("DR", "CR"):
            raise ValueError(f"Invalid side_to_move {side_to_move!r}. Expected 'DR' or 'CR'.")
        explicit_side = s_up

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        rev_clean = str(reviewed_by or "").strip()
        policy = get_workspace_policy(con)
        if policy.get("require_two_step_signoff", False):
            if not rev_clean:
                raise ValueError(
                    "Two-step sign-off required by workspace policy: pass a distinct `reviewed_by` "
                    "actor to post a post-close reclass entry."
                )
            if rev_clean.lower() == actor_clean.lower():
                raise ValueError(
                    f"Segregation of duties violation: reviewer ({rev_clean!r}) must be distinct from preparer ({actor_clean!r})."
                )

        orig_je = con.execute(
            "SELECT id, fund_code, entry_date, description, reference, reverses_entry_id FROM journal_entries WHERE id = ?",
            (orig_id,),
        ).fetchone()
        if orig_je is None:
            raise ValueError(f"Journal entry #{orig_id} not found.")
        if orig_je["reverses_entry_id"] is not None:
            raise ValueError(
                f"Cannot reclass journal entry #{orig_id}: it is itself a reversal of entry #{orig_je['reverses_entry_id']}."
            )

        rev_row = con.execute(
            "SELECT id FROM journal_entries WHERE reverses_entry_id = ?",
            (orig_id,),
        ).fetchone()
        if rev_row is not None:
            raise ValueError(
                f"Cannot reclass journal entry #{orig_id}: it has already been reversed by entry #{rev_row['id']}."
            )

        from_acct = _ensure_account_exists(con, from_account_code)
        to_acct = _ensure_account_exists(con, to_account_code)
        if from_acct == to_acct:
            raise ValueError("from_account_code and to_account_code must be different.")

        for check_acct in (from_acct, to_acct):
            recon_row = con.execute(
                """
                SELECT MAX(rs.period_end) AS max_period_end
                FROM recon_statements rs
                JOIN bank_accounts ba ON ba.id = rs.bank_account_id
                WHERE ba.account_code = ?
                  AND rs.status = 'reconciled'
                """,
                (check_acct,),
            ).fetchone()
            max_pe = recon_row["max_period_end"] if recon_row is not None else None
            if max_pe is not None and (
                str(orig_je["entry_date"]) <= str(max_pe) or rdate <= str(max_pe)
            ):
                raise ValueError(
                    f"Cannot reclass account '{check_acct}': bank account is reconciled through {max_pe} "
                    f"(entry_date={orig_je['entry_date']}, reclass_date={rdate})."
                )
        vid = _ensure_vendor_exists(con, vendor_id)

        orig_lines = con.execute(
            """
            SELECT COALESCE(SUM(debit_cents), 0) AS dr, COALESCE(SUM(credit_cents), 0) AS cr
            FROM journal_lines
            WHERE entry_id = ? AND account_code = ?
            """,
            (orig_id, from_acct),
        ).fetchone()
        orig_dr = int(orig_lines["dr"])
        orig_cr = int(orig_lines["cr"])
        if orig_dr == 0 and orig_cr == 0:
            raise ValueError(
                f"Journal entry #{orig_id} has no lines on account '{from_acct}'."
            )

        prior_reclass = con.execute(
            """
            SELECT COALESCE(SUM(jl.credit_cents), 0) AS moved_dr,
                   COALESCE(SUM(jl.debit_cents), 0) AS moved_cr
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            WHERE je.reference = ?
              AND jl.account_code = ?
              AND NOT EXISTS (
                  SELECT 1 FROM journal_entries rv WHERE rv.reverses_entry_id = je.id
              )
            """,
            (f"RECLASS:{orig_id}", from_acct),
        ).fetchone()
        moved_dr = int(prior_reclass["moved_dr"])
        moved_cr = int(prior_reclass["moved_cr"])
        rem_dr = max(0, orig_dr - moved_dr)
        rem_cr = max(0, orig_cr - moved_cr)

        if explicit_side is not None:
            resolved_side = explicit_side
            if resolved_side == "DR" and amt > rem_dr:
                raise ValueError(
                    f"Cannot reclass {amt} debit cents from '{from_acct}' on entry #{orig_id} "
                    f"(original={orig_dr}, already reclassed={moved_dr}, remaining={rem_dr})."
                )
            if resolved_side == "CR" and amt > rem_cr:
                raise ValueError(
                    f"Cannot reclass {amt} credit cents from '{from_acct}' on entry #{orig_id} "
                    f"(original={orig_cr}, already reclassed={moved_cr}, remaining={rem_cr})."
                )
        else:
            if orig_dr > 0 and orig_cr == 0:
                resolved_side = "DR"
                if amt > rem_dr:
                    raise ValueError(
                        f"Cannot reclass {amt} cents from '{from_acct}' on entry #{orig_id} "
                        f"(original={orig_dr}, already reclassed={moved_dr}, remaining={rem_dr})."
                    )
            elif orig_cr > 0 and orig_dr == 0:
                resolved_side = "CR"
                if amt > rem_cr:
                    raise ValueError(
                        f"Cannot reclass {amt} cents from '{from_acct}' on entry #{orig_id} "
                        f"(original={orig_cr}, already reclassed={moved_cr}, remaining={rem_cr})."
                    )
            else:
                raise ValueError(
                    f"Entry #{orig_id} has both debit and credit lines on '{from_acct}'; "
                    "pass side_to_move='DR' or 'CR'."
                )

        if resolved_side == "DR":
            norm_lines = [
                {
                    "account_code": to_acct,
                    "debit_cents": amt,
                    "credit_cents": 0,
                    "memo": f"Reclass from {from_acct} (entry #{orig_id}): {reason_clean}",
                },
                {
                    "account_code": from_acct,
                    "debit_cents": 0,
                    "credit_cents": amt,
                    "memo": f"Reclass to {to_acct} (entry #{orig_id}): {reason_clean}",
                },
            ]
        else:
            norm_lines = [
                {
                    "account_code": from_acct,
                    "debit_cents": amt,
                    "credit_cents": 0,
                    "memo": f"Reclass to {to_acct} (entry #{orig_id}): {reason_clean}",
                },
                {
                    "account_code": to_acct,
                    "debit_cents": 0,
                    "credit_cents": amt,
                    "memo": f"Reclass from {from_acct} (entry #{orig_id}): {reason_clean}",
                },
            ]

        ref = f"RECLASS:{orig_id}"
        desc = f"RECLASS #{orig_id} ({from_acct} -> {to_acct}): {reason_clean}"
        je_res = _insert_entry_tx(
            con,
            entry_date=rdate,
            fund_code=orig_je["fund_code"],
            description=desc,
            norm_lines=norm_lines,
            dr_sum=amt,
            reference=ref,
        )
        new_entry_id = int(je_res["entry_id"])
        now = _utc_now_iso()

        orig_links = con.execute(
            """
            SELECT bank_txn_id, source_document_id, vendor_id
            FROM entry_links
            WHERE entry_id = ?
            ORDER BY id ASC
            """,
            (orig_id,),
        ).fetchall()

        if orig_links:
            seen_bank_txns: set[int] = set()
            for lk in orig_links:
                link_vid = vid if vid is not None else lk["vendor_id"]
                con.execute(
                    """
                    INSERT INTO entry_links(
                        entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                    ) VALUES (?, ?, ?, ?, 'reclass', ?)
                    """,
                    (new_entry_id, lk["bank_txn_id"], lk["source_document_id"], link_vid, now),
                )
                if lk["bank_txn_id"] is not None and int(lk["bank_txn_id"]) not in seen_bank_txns:
                    bt_id = int(lk["bank_txn_id"])
                    seen_bank_txns.add(bt_id)
                    _log_review_event(
                        con,
                        bt_id,
                        actor_clean,
                        "reclass",
                        {"entry_id": orig_id, "account_code": from_acct},
                        {
                            "reclass_entry_id": new_entry_id,
                            "from_account_code": from_acct,
                            "to_account_code": to_acct,
                            "amount_cents": amt,
                            "side_moved": resolved_side,
                            "reason": reason_clean,
                            "reviewed_by": rev_clean,
                        },
                        now,
                    )
        else:
            con.execute(
                """
                INSERT INTO entry_links(
                    entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                ) VALUES (?, NULL, NULL, ?, 'reclass', ?)
                """,
                (new_entry_id, vid, now),
            )

        con.execute("COMMIT")
        in_tx = False
        return {
            "reclass_entry_id": new_entry_id,
            "original_entry_id": orig_id,
            "from_account_code": from_acct,
            "to_account_code": to_acct,
            "side_moved": resolved_side,
            "amount_cents": amt,
            "reclass_date": rdate,
            "reference": ref,
            "reason": reason_clean,
            "entry": je_res,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def reverse_and_reopen_txn(
    slug: str,
    bank_txn_id: int,
    *,
    reversal_date: str,
    reason: str,
    actor: str = "cpa",
    reviewed_by: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Atomically reverse the posted journal entry for `bank_txn_id` via `_reverse_entry_tx`
    and reopen ALL `txn_review` rows sharing that `posted_entry_id` (including both legs
    of a paired transfer) back to `status='needs_review'` inside ONE `BEGIN IMMEDIATE`
    SQLite transaction.
    """
    bid = _validate_int_not_bool(bank_txn_id, "bank_txn_id")
    rdate = validate_iso_date(reversal_date, "reversal_date")
    reason_clean = str(reason).strip()
    if not reason_clean:
        raise ValueError("reason is required when reversing and reopening a posted transaction.")
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        rev_clean = str(reviewed_by or "").strip()
        policy = get_workspace_policy(con)
        if policy.get("require_two_step_signoff", False):
            if not rev_clean:
                raise ValueError(
                    "Two-step sign-off required by workspace policy: pass a distinct `reviewed_by` "
                    "actor to reverse and reopen a posted transaction."
                )
            if rev_clean.lower() == actor_clean.lower():
                raise ValueError(
                    f"Segregation of duties violation: reviewer ({rev_clean!r}) must be distinct from preparer ({actor_clean!r})."
                )

        row = con.execute(
            "SELECT status, posted_entry_id, paired_bank_txn_id FROM txn_review WHERE bank_txn_id = ?",
            (bid,),
        ).fetchone()
        if row is None:
            raise ValueError(f"bank_txn #{bid} not found.")
        if row["status"] != "posted" or row["posted_entry_id"] is None:
            raise ValueError(
                f"bank_txn #{bid} is not posted (status={row['status']!r}); nothing to reverse."
            )
        posted_entry_id = int(row["posted_entry_id"])

        entries_to_reverse: List[int] = [posted_entry_id]
        if row["paired_bank_txn_id"] is not None:
            cp = con.execute(
                "SELECT status, posted_entry_id FROM txn_review WHERE bank_txn_id = ?",
                (int(row["paired_bank_txn_id"]),),
            ).fetchone()
            if (
                cp is not None
                and cp["status"] == "posted"
                and cp["posted_entry_id"] is not None
                and int(cp["posted_entry_id"]) != posted_entry_id
            ):
                entries_to_reverse.append(int(cp["posted_entry_id"]))

        now = _utc_now_iso()
        reopened_ids: List[int] = []
        primary_rev_res: Optional[Dict[str, Any]] = None
        primary_rev_entry_id = 0

        for target_entry_id in entries_to_reverse:
            rev_res_i = _reverse_entry_tx(
                con,
                entry_id=target_entry_id,
                reversal_date=rdate,
                reason=reason_clean,
            )
            rev_entry_id_i = int(rev_res_i["entry_id"])
            if primary_rev_res is None:
                primary_rev_res = rev_res_i
                primary_rev_entry_id = rev_entry_id_i

            linked_rows = con.execute(
                """
                SELECT bt.id AS bank_txn_id, bt.batch_id, bt.bank_account_id, bt.txn_date,
                       bt.raw_description, bt.norm_payee, bt.signed_cents, bt.fingerprint,
                       ba.account_code AS bank_account_code, ba.kind AS bank_kind,
                       ib.source_document_id,
                       tr.status, tr.target_account_code, tr.vendor_id, tr.splits_json,
                       tr.paired_bank_txn_id, tr.suggestion_source, tr.confidence, tr.reason,
                       tr.guardrail_flags_json, tr.de_minimis_flag, tr.client_question,
                       tr.client_answer, tr.posted_entry_id, tr.updated_at
                FROM txn_review tr
                JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                JOIN bank_accounts ba ON ba.id = bt.bank_account_id
                JOIN import_batches ib ON ib.id = bt.batch_id
                WHERE tr.posted_entry_id = ?
                ORDER BY bt.id ASC
                """,
                (target_entry_id,),
            ).fetchall()

            for r in linked_rows:
                rid = int(r["bank_txn_id"])
                before = _review_snapshot(r)
                con.execute(
                    """
                    UPDATE txn_review
                    SET status = 'needs_review',
                        posted_entry_id = NULL,
                        reviewed_by = '',
                        reviewed_at = '',
                        reason = ?,
                        updated_at = ?
                    WHERE bank_txn_id = ?
                    """,
                    (f"Reopened after reversal #{rev_entry_id_i}: {reason_clean}", now, rid),
                )
                after = _review_snapshot(_fetch_txn_and_review(con, rid))
                after["reversal_entry_id"] = rev_entry_id_i
                after["reviewed_by"] = rev_clean
                _log_review_event(con, rid, actor_clean, "reverse_and_reopen", before, after, now)
                con.execute(
                    """
                    INSERT INTO entry_links(
                        entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
                    ) VALUES (?, ?, ?, ?, 'reversal', ?)
                    """,
                    (rev_entry_id_i, rid, r["source_document_id"], r["vendor_id"], now),
                )
                reopened_ids.append(rid)

        reopened_ids.sort()
        con.execute("COMMIT")
        in_tx = False
        return {
            "reversal_entry_id": primary_rev_entry_id,
            "reversed_entry_id": posted_entry_id,
            "reopened_bank_txn_ids": reopened_ids,
            "reversal_date": rdate,
            "reason": reason_clean,
            "reversal_entry": primary_rev_res,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()
