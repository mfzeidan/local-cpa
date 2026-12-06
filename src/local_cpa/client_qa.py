"""
Round-Trip Client Q&A Import, Durable Q&A History, and Rule Promotion for LocalCPA.

Workflow:
  1. CPA exports open `ask_client` questions via `export_ask_client_sheet(..., fmt="csv")`.
  2. Client fills in `client_answer` (or `your_answer`) and optional `suggested_account_hint`.
  3. CPA imports the returned CSV via `import_client_answers(...)`:
     - Matches by `staged_id` (`bank_txn_id`) first, falling back to `payee_key` (normalized payee)
       on open/unposted `txn_review` rows.
     - Attaches the client's answer to `txn_review.review_note` (preserving existing notes),
       updates `txn_review.client_answer`, records an append-only `review_events` audit entry,
       and persists a durable row in `client_qa`.
     - If `suggested_account_hint` is a valid account code in the workspace COA, updates
       `txn_review.target_account_code` while keeping the transaction in review.
     - NEVER auto-posts client answers to `journal_entries`.
  4. CPA can promote a persisted Q&A row into a reusable client rule in `rules` via
     `promote_client_answer_to_rule(...)` and inspect cross-period Q&A history via
     `list_client_qa_history(...)`.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .guardrails import normalize_payee
from .ledger import _safe_rollback, _utc_now_iso
from .schema_smb import ensure_smb_schema, has_client_qa_table
from .workspaces import open_workspace_ledger, open_workspace_ledger_ro

_OPEN_REVIEW_STATUSES = ("ask_client", "needs_review", "ready")


def _clean_actor(actor: str) -> str:
    return str(actor or "").strip() or "cpa"


def _strip_csv_quote(val: Any) -> str:
    s = str(val if val is not None else "").strip()
    if len(s) >= 2 and s[0] == "'" and s[1] in ("=", "+", "-", "@", "\t", "\r"):
        return s[1:].strip()
    return s


def _decode_csv_content(csv_content: Union[str, bytes, bytearray]) -> str:
    if isinstance(csv_content, (bytes, bytearray)):
        if not csv_content:
            raise ValueError("csv_content is empty.")
        raw_bytes = bytes(csv_content)
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = raw_bytes.decode("cp1252")
            except UnicodeDecodeError as exc:
                raise ValueError("Unable to decode csv_content as UTF-8 or CP1252.") from exc
    elif isinstance(csv_content, str):
        text = csv_content.lstrip("\ufeff")
    else:
        raise TypeError("csv_content must be str or bytes.")
    if not text.strip():
        raise ValueError("csv_content is empty.")
    return text


def _review_snapshot(row: sqlite3.Row) -> Dict[str, Any]:
    keys = set(row.keys())
    snap: Dict[str, Any] = {
        "status": row["status"],
        "target_account_code": row["target_account_code"],
        "vendor_id": row["vendor_id"],
        "suggestion_source": row["suggestion_source"],
        "reason": row["reason"],
        "client_question": row["client_question"],
        "client_answer": row["client_answer"],
        "review_note": row["review_note"] if "review_note" in keys else "",
        "posted_entry_id": row["posted_entry_id"],
    }
    if "reviewed_by" in keys:
        snap["reviewed_by"] = row["reviewed_by"]
    if "reviewed_at" in keys:
        snap["reviewed_at"] = row["reviewed_at"]
    return snap


def _append_note_clean(existing: str, addition: str, *, sep: str = "\n") -> str:
    cur = (existing or "").strip()
    add = (addition or "").strip()
    if not add:
        return cur
    if not cur:
        return add
    if add in cur:
        return cur
    return f"{cur}{sep}{add}"


def _fetch_txn_row_by_id(con: sqlite3.Connection, bank_txn_id: int) -> Optional[sqlite3.Row]:
    return con.execute(
        """
        SELECT bt.id AS bank_txn_id,
               bt.txn_date,
               bt.norm_payee,
               bt.raw_description,
               ba.account_code AS bank_account_code,
               tr.status,
               tr.target_account_code,
               tr.vendor_id,
               tr.splits_json,
               tr.paired_bank_txn_id,
               tr.suggestion_source,
               tr.reason,
               tr.client_question,
               tr.client_answer,
               tr.review_note,
               tr.posted_entry_id,
               tr.reviewed_by,
               tr.reviewed_at
        FROM bank_txns bt
        JOIN bank_accounts ba ON ba.id = bt.bank_account_id
        JOIN txn_review tr ON tr.bank_txn_id = bt.id
        WHERE bt.id = ?
        """,
        (bank_txn_id,),
    ).fetchone()


def _fetch_open_txn_rows_by_payee(con: sqlite3.Connection, payee_key: str) -> List[sqlite3.Row]:
    raw_upper = payee_key.strip().upper()
    norm_upper = normalize_payee(payee_key).strip().upper()
    candidates = {c for c in (raw_upper, norm_upper) if c}
    if not candidates:
        return []
    ph = ",".join("?" for _ in candidates)
    return list(
        con.execute(
            f"""
            SELECT bt.id AS bank_txn_id,
                   bt.txn_date,
                   bt.norm_payee,
                   bt.raw_description,
                   ba.account_code AS bank_account_code,
                   tr.status,
                   tr.target_account_code,
                   tr.vendor_id,
                   tr.splits_json,
                   tr.paired_bank_txn_id,
                   tr.suggestion_source,
                   tr.reason,
                   tr.client_question,
                   tr.client_answer,
                   tr.review_note,
                   tr.posted_entry_id,
                   tr.reviewed_by,
                   tr.reviewed_at
            FROM bank_txns bt
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            JOIN txn_review tr ON tr.bank_txn_id = bt.id
            WHERE tr.status IN ('ask_client', 'needs_review', 'ready')
              AND UPPER(TRIM(bt.norm_payee)) IN ({ph})
            ORDER BY CASE tr.status WHEN 'ask_client' THEN 0 WHEN 'needs_review' THEN 1 ELSE 2 END,
                     bt.txn_date ASC,
                     bt.id ASC
            """,
            sorted(candidates),
        ).fetchall()
    )


def _extract_tax_year(txn_date: Optional[str], fallback_year: Optional[int]) -> Optional[int]:
    if txn_date and len(txn_date) >= 4 and txn_date[:4].isdigit():
        return int(txn_date[:4])
    return fallback_year


def import_client_answers(
    slug: str,
    csv_content: Union[str, bytes, bytearray],
    *,
    actor: str = "cpa",
    source_filename: str = "client_answers.csv",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Deterministically import answered client Q&A CSV rows into staging review notes
    and durable `client_qa` history.

    - Never auto-posts to `journal_entries`.
    - Matches by `staged_id` (`bank_txn_id`) first, then falls back to `payee_key`
      (`norm_payee`) on open/unposted `txn_review` rows.
    - Invalid `suggested_account_hint` values produce warnings without failing the import.
    """
    text = _decode_csv_content(csv_content)
    actor_clean = _clean_actor(actor)
    src_name = Path(str(source_filename or "client_answers.csv")).name or "client_answers.csv"

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("Client answers CSV is missing a header row.")

    norm_headers = {h.strip().lower(): h for h in reader.fieldnames if h and h.strip()}
    id_col = (
        norm_headers.get("staged_id")
        or norm_headers.get("bank_txn_id")
        or norm_headers.get("txn_id")
    )
    payee_col = (
        norm_headers.get("payee_key")
        or norm_headers.get("norm_payee")
        or norm_headers.get("payee")
        or norm_headers.get("payee_or_description")
    )
    ans_cols = [
        norm_headers[k]
        for k in ("client_answer", "your_answer", "answer")
        if k in norm_headers
    ]
    question_col = (
        norm_headers.get("cpa_question")
        or norm_headers.get("question")
        or norm_headers.get("client_question")
    )
    hint_col = (
        norm_headers.get("suggested_account_hint")
        or norm_headers.get("suggested_account_code")
        or norm_headers.get("target_account_code")
        or norm_headers.get("account_code")
    )

    if not ans_cols:
        raise ValueError(
            "Client answers CSV must include a 'client_answer' (or 'your_answer' / 'answer') column."
        )
    if not id_col and not payee_col:
        raise ValueError(
            "Client answers CSV must include 'staged_id' (or 'bank_txn_id') or 'payee_key' column."
        )

    parsed_rows = list(enumerate(reader, start=2))

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        valid_accounts = {
            str(r["code"]).strip()
            for r in con.execute("SELECT code FROM accounts").fetchall()
        }
        tp_row = con.execute(
            "SELECT tax_year FROM tax_profile ORDER BY tax_year DESC LIMIT 1"
        ).fetchone()
        default_tax_year: Optional[int] = int(tp_row["tax_year"]) if tp_row else None

        now = _utc_now_iso()
        imported_count = 0
        matched_txn_ids: List[int] = []
        matched_txn_set: set[int] = set()
        skipped_blank = 0
        unmatched_rows: List[Dict[str, Any]] = []
        warnings: List[str] = []
        qa_ids: List[int] = []

        for row_num, raw_row in parsed_rows:
            answer = ""
            for col in ans_cols:
                candidate = _strip_csv_quote(raw_row.get(col))
                if candidate:
                    answer = candidate
                    break
            if not answer:
                skipped_blank += 1
                continue

            raw_id = _strip_csv_quote(raw_row.get(id_col)) if id_col else ""
            staged_id: Optional[int] = None
            if raw_id:
                try:
                    staged_id = int(raw_id)
                except ValueError:
                    warnings.append(
                        f"Row {row_num}: invalid staged_id {raw_id!r}; falling back to payee_key matching."
                    )

            raw_payee = _strip_csv_quote(raw_row.get(payee_col)) if payee_col else ""
            csv_question = _strip_csv_quote(raw_row.get(question_col)) if question_col else ""
            raw_hint = _strip_csv_quote(raw_row.get(hint_col)) if hint_col else ""

            valid_hint: Optional[str] = None
            if raw_hint:
                if raw_hint in valid_accounts:
                    valid_hint = raw_hint
                else:
                    warnings.append(
                        f"Row {row_num}: suggested_account_hint {raw_hint!r} is not a valid account in the workspace COA; ignored."
                    )

            # Match by staged_id first, then fall back to payee_key on open txn_review rows
            matched_rows: List[sqlite3.Row] = []
            skip_row = False
            if staged_id is not None:
                found = _fetch_txn_row_by_id(con, staged_id)
                if found is not None:
                    if found["status"] == "posted":
                        skip_row = True
                        warnings.append(
                            f"Row {row_num}: bank_txn #{staged_id} is already posted; "
                            "recorded answer in client_qa history without modifying posted review row."
                        )
                        p_key = (found["norm_payee"] or raw_payee or "").strip() or f"TXN-{staged_id}"
                        cur = con.execute(
                            """
                            INSERT INTO client_qa(
                                bank_txn_id, payee_key, question, client_answer,
                                suggested_account_code, promoted_rule_id, source_filename,
                                tax_year, imported_by, created_at
                            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                            """,
                            (
                                int(found["bank_txn_id"]),
                                p_key,
                                csv_question or found["client_question"] or "",
                                answer,
                                valid_hint,
                                src_name,
                                _extract_tax_year(found["txn_date"], default_tax_year),
                                actor_clean,
                                now,
                            ),
                        )
                        qa_ids.append(int(cur.lastrowid))
                    elif found["status"] in _OPEN_REVIEW_STATUSES:
                        matched_rows = [found]
                    else:
                        skip_row = True
                        warnings.append(
                            f"Row {row_num}: bank_txn #{staged_id} has status={found['status']!r} (not open for review); skipped."
                        )

            if skip_row:
                continue

            if not matched_rows and raw_payee:
                matched_rows = _fetch_open_txn_rows_by_payee(con, raw_payee)

            if not matched_rows:
                unmatched_rows.append(
                    {
                        "row_num": row_num,
                        "staged_id": staged_id,
                        "payee_key": raw_payee,
                        "client_answer": answer,
                        "reason": "No matching open/unposted txn_review row found by staged_id or payee_key.",
                    }
                )
                warnings.append(
                    f"Row {row_num}: no open transaction matched staged_id={staged_id!r}, payee_key={raw_payee!r}."
                )
                continue

            for trow in matched_rows:
                bid = int(trow["bank_txn_id"])
                before = _review_snapshot(trow)

                row_hint = valid_hint
                if row_hint is not None:
                    bank_acct_code = str(trow["bank_account_code"] or "").strip()
                    has_splits = False
                    splits_raw = trow["splits_json"]
                    if splits_raw:
                        try:
                            parsed_splits = json.loads(splits_raw)
                            has_splits = isinstance(parsed_splits, list) and len(parsed_splits) > 0
                        except (TypeError, json.JSONDecodeError):
                            has_splits = False
                    is_paired = trow["paired_bank_txn_id"] is not None

                    if bank_acct_code and row_hint == bank_acct_code:
                        warnings.append(
                            f"Row {row_num}: suggested_account_hint {row_hint!r} matches bank_txn #{bid}'s own bank account ({bank_acct_code}); ignored."
                        )
                        row_hint = None
                    elif has_splits:
                        warnings.append(
                            f"Row {row_num}: bank_txn #{bid} has existing split lines; suggested_account_hint {row_hint!r} ignored."
                        )
                        row_hint = None
                    elif is_paired:
                        warnings.append(
                            f"Row {row_num}: bank_txn #{bid} is transfer-paired with bank_txn #{trow['paired_bank_txn_id']}; suggested_account_hint {row_hint!r} ignored."
                        )
                        row_hint = None

                new_review_note = _append_note_clean(
                    trow["review_note"], f"[Client Q&A] {answer}", sep="\n"
                )
                new_client_answer = _append_note_clean(
                    trow["client_answer"], answer, sep=" | "
                )
                new_reason = _append_note_clean(
                    trow["reason"], f"Client answer: {answer}", sep=" | "
                )
                old_target = trow["target_account_code"]
                new_target_acct = row_hint if row_hint is not None else old_target
                target_changed = (row_hint is not None) and (row_hint != old_target)
                demoted_ready = (trow["status"] == "ready") and target_changed

                # Keep status in review — NEVER auto-post to journal_entries.
                # Demote signed-off 'ready' rows when a changed account hint is applied.
                if trow["status"] == "ask_client" or demoted_ready:
                    new_status = "needs_review"
                else:
                    new_status = trow["status"]
                new_source = (
                    "manual"
                    if (row_hint is not None and trow["suggestion_source"] == "none")
                    else trow["suggestion_source"]
                )
                new_reviewed_by = "" if demoted_ready else (trow["reviewed_by"] or "")
                new_reviewed_at = "" if demoted_ready else (trow["reviewed_at"] or "")

                con.execute(
                    """
                    UPDATE txn_review
                    SET status = ?,
                        target_account_code = ?,
                        suggestion_source = ?,
                        reason = ?,
                        client_answer = ?,
                        review_note = ?,
                        reviewed_by = ?,
                        reviewed_at = ?,
                        updated_at = ?
                    WHERE bank_txn_id = ?
                    """,
                    (
                        new_status,
                        new_target_acct,
                        new_source,
                        new_reason,
                        new_client_answer,
                        new_review_note,
                        new_reviewed_by,
                        new_reviewed_at,
                        now,
                        bid,
                    ),
                )

                updated_row = _fetch_txn_row_by_id(con, bid)
                assert updated_row is not None
                after = _review_snapshot(updated_row)

                con.execute(
                    """
                    INSERT INTO review_events(
                        bank_txn_id, actor, action, before_json, after_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bid,
                        actor_clean,
                        "import_client_answer",
                        json.dumps(before, sort_keys=True, separators=(",", ":")),
                        json.dumps(after, sort_keys=True, separators=(",", ":")),
                        now,
                    ),
                )

                p_key = (
                    str(trow["norm_payee"] or "").strip()
                    or normalize_payee(raw_payee)
                    or raw_payee
                    or f"TXN-{bid}"
                )
                cur = con.execute(
                    """
                    INSERT INTO client_qa(
                        bank_txn_id, payee_key, question, client_answer,
                        suggested_account_code, promoted_rule_id, source_filename,
                        tax_year, imported_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (
                        bid,
                        p_key,
                        csv_question or trow["client_question"] or "",
                        answer,
                        row_hint,
                        src_name,
                        _extract_tax_year(trow["txn_date"], default_tax_year),
                        actor_clean,
                        now,
                    ),
                )
                qa_ids.append(int(cur.lastrowid))
                if bid not in matched_txn_set:
                    matched_txn_set.add(bid)
                    matched_txn_ids.append(bid)
                imported_count += 1

        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    return {
        "slug": slug,
        "imported_count": imported_count,
        "matched_txn_ids": matched_txn_ids,
        "skipped_blank": skipped_blank,
        "unmatched_rows": unmatched_rows,
        "warnings": warnings,
        "qa_ids": qa_ids,
        "source_filename": src_name,
        "actor": actor_clean,
    }


def promote_client_answer_to_rule(
    slug: str,
    qa_id: int,
    account_code: str,
    *,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Promote a persisted `client_qa` record into a reusable client-specific rule in `rules`
    (`match_type='exact'`, `auto_approve=0`) and link `client_qa.promoted_rule_id`.
    """
    if isinstance(qa_id, bool) or not isinstance(qa_id, int) or qa_id <= 0:
        raise ValueError(f"qa_id must be a positive integer, got {qa_id!r}")
    acct_code = str(account_code or "").strip()
    if not acct_code:
        raise ValueError("account_code is required.")
    actor_clean = _clean_actor(actor)

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        acct_row = con.execute(
            "SELECT code, name FROM accounts WHERE code = ?", (acct_code,)
        ).fetchone()
        if acct_row is None:
            raise ValueError(f"Unknown GL account_code: {acct_code!r}")

        qa_row = con.execute(
            """
            SELECT id, bank_txn_id, payee_key, question, client_answer,
                   suggested_account_code, promoted_rule_id, source_filename,
                   tax_year, imported_by, created_at
            FROM client_qa
            WHERE id = ?
            """,
            (qa_id,),
        ).fetchone()
        if qa_row is None:
            raise ValueError(f"client_qa #{qa_id} not found.")

        payee_key = str(qa_row["payee_key"] or "").strip()
        if not payee_key:
            raise ValueError(f"client_qa #{qa_id} has an empty payee_key and cannot be promoted to a rule.")

        now = _utc_now_iso()
        existing = con.execute(
            "SELECT id, version, hit_count, priority, created_at FROM rules WHERE UPPER(TRIM(pattern)) = UPPER(?) AND match_type = 'exact'",
            (payee_key,),
        ).fetchone()

        if existing is not None:
            rule_id = int(existing["id"])
            new_version = int(existing["version"]) + 1
            hit_count = int(existing["hit_count"])
            priority = int(existing["priority"])
            created_at = existing["created_at"]
            con.execute(
                """
                UPDATE rules
                SET target_account_code = ?,
                    auto_approve = 0,
                    active = 1,
                    version = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (acct_code, new_version, now, rule_id),
            )
        else:
            new_version = 1
            hit_count = 0
            priority = 100
            created_at = now
            cur = con.execute(
                """
                INSERT INTO rules(
                    pattern, match_type, target_account_code, vendor_id,
                    auto_approve, priority, active, hit_count, version, created_at, updated_at
                ) VALUES (?, 'exact', ?, NULL, 0, 100, 1, 0, 1, ?, ?)
                """,
                (payee_key, acct_code, now, now),
            )
            rule_id = int(cur.lastrowid)

        con.execute(
            "UPDATE client_qa SET promoted_rule_id = ?, suggested_account_code = ? WHERE id = ?",
            (rule_id, acct_code, qa_id),
        )

        if qa_row["bank_txn_id"] is not None:
            bid = int(qa_row["bank_txn_id"])
            con.execute(
                """
                INSERT INTO review_events(
                    bank_txn_id, actor, action, before_json, after_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    actor_clean,
                    "promote_qa_rule",
                    json.dumps(
                        {"qa_id": qa_id, "promoted_rule_id": qa_row["promoted_rule_id"]},
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    json.dumps(
                        {
                            "qa_id": qa_id,
                            "promoted_rule_id": rule_id,
                            "pattern": payee_key,
                            "target_account_code": acct_code,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )

        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    return {
        "slug": slug,
        "qa_id": qa_id,
        "payee_key": payee_key,
        "account_code": acct_code,
        "promoted_rule_id": rule_id,
        "rule": {
            "id": rule_id,
            "scope": "client",
            "pattern": payee_key,
            "match_type": "exact",
            "target_account_code": acct_code,
            "auto_approve": False,
            "priority": priority,
            "active": True,
            "hit_count": hit_count,
            "version": new_version,
            "created_at": created_at,
            "updated_at": now,
        },
        "actor": actor_clean,
    }


def list_client_qa_history(
    slug: str,
    *,
    payee_key: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Return persisted client Q&A history (strictly read-only), newest first.
    Optionally filter by `payee_key` (case-insensitive / normalized).
    """
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_client_qa_table(con):
            return []
        if payee_key is not None and str(payee_key).strip():
            raw_upper = str(payee_key).strip().upper()
            norm_upper = normalize_payee(str(payee_key)).strip().upper()
            candidates = sorted({c for c in (raw_upper, norm_upper) if c})
            ph = ",".join("?" for _ in candidates)
            rows = con.execute(
                f"""
                SELECT id, bank_txn_id, payee_key, question, client_answer,
                       suggested_account_code, promoted_rule_id, source_filename,
                       tax_year, imported_by, created_at
                FROM client_qa
                WHERE UPPER(TRIM(payee_key)) IN ({ph})
                ORDER BY created_at DESC, id DESC
                """,
                candidates,
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT id, bank_txn_id, payee_key, question, client_answer,
                       suggested_account_code, promoted_rule_id, source_filename,
                       tax_year, imported_by, created_at
                FROM client_qa
                ORDER BY created_at DESC, id DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()
