"""
Receipt Drop, Content-Addressed Attachment & Deterministic Exact-Cent Matching
for LocalCPA v0.4.0+.

- Zero third-party dependencies (pure Python stdlib).
- Validates receipt file payloads strictly via magic bytes (PDF, PNG, JPEG) and a
  25 MiB size cap, storing files content-addressed under `books/<slug>/documents/`
  with `0600` permissions via `store_source_document()`.
- Links receipts to `bank_txns` (pre-post or posted) in `receipt_attachments`, and
  records append-only `entry_links` (`link_type='receipt'`) whenever the target
  journal entry exists (either immediately on attach or automatically during
  `post_ready_transactions()`).
- Suggests deterministic exact-cent (`abs(signed_cents) == abs(amount_cents)`)
  matches within `±7` calendar days (configurable `window_days`).
"""
from __future__ import annotations

import datetime
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import _safe_rollback, _utc_now_iso, validate_iso_date
from .primitives import strict_int
from .schema_smb import ensure_smb_schema, has_receipt_attachments_table, has_smb_schema
from .workspaces import (
    open_workspace_ledger,
    open_workspace_ledger_ro,
    store_source_document,
)

MAX_RECEIPT_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_MATCH_WINDOW_DAYS = 7

_PDF_MAGIC = b"%PDF-"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"

ALLOWED_RECEIPT_MIMES = frozenset({"application/pdf", "image/png", "image/jpeg"})


def detect_receipt_mime(raw_bytes: bytes) -> str:
    """
    Validate receipt payload size and magic bytes, returning canonical MIME type
    (`application/pdf`, `image/png`, or `image/jpeg`).
    """
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise TypeError("Receipt payload must be bytes or bytearray.")
    data = bytes(raw_bytes)
    if not data:
        raise ValueError("Receipt payload is empty.")
    if len(data) > MAX_RECEIPT_BYTES:
        raise ValueError(f"Receipt payload exceeds 25 MiB limit ({len(data)} bytes).")
    if data[:5] == _PDF_MAGIC:
        return "application/pdf"
    if data[:8] == _PNG_MAGIC:
        return "image/png"
    if data[:3] == _JPEG_MAGIC:
        return "image/jpeg"
    raise ValueError(
        "Unsupported receipt file format. Only PDF (%PDF-), PNG, and JPEG files are accepted."
    )


def _ensure_receipt_entry_link(
    con: sqlite3.Connection,
    entry_id: int,
    bank_txn_id: Optional[int],
    source_document_id: int,
    vendor_id: Optional[int],
    now: str,
) -> int:
    """Insert an append-only `entry_links` row (`link_type='receipt'`) if not already present."""
    existing = con.execute(
        """
        SELECT id FROM entry_links
        WHERE entry_id = ?
          AND source_document_id = ?
          AND link_type = 'receipt'
        LIMIT 1
        """,
        (entry_id, source_document_id),
    ).fetchone()
    if existing is not None:
        return int(existing["id"])
    cur = con.execute(
        """
        INSERT INTO entry_links(
            entry_id, bank_txn_id, source_document_id, vendor_id, link_type, created_at
        ) VALUES (?, ?, ?, ?, 'receipt', ?)
        """,
        (entry_id, bank_txn_id, source_document_id, vendor_id, now),
    )
    return int(cur.lastrowid)


def attach_receipt(
    slug: str,
    *,
    file_bytes: Optional[bytes] = None,
    filename: Optional[str] = None,
    receipt_id: Optional[int] = None,
    bank_txn_id: Optional[int] = None,
    entry_id: Optional[int] = None,
    amount_cents: Optional[int] = None,
    receipt_date: Optional[str] = None,
    vendor_hint: str = "",
    note: str = "",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Upload a new receipt file (PDF/PNG/JPG) and/or attach it to a `bank_txn_id`
    and/or `entry_id`.

    - If `file_bytes` is provided: validates magic bytes & 25 MiB cap, stores
      content-addressed with `0600` permissions in `source_documents`, and creates
      a `receipt_attachments` row.
    - If `receipt_id` is provided (without `file_bytes`): links an existing uploaded
      receipt to `bank_txn_id` / `entry_id`.
    - Whenever the target `entry_id` is known (either passed directly or looked up
      from `txn_review.posted_entry_id`), writes an append-only `entry_links` row
      with `link_type='receipt'`.
    """
    if file_bytes is None and receipt_id is None:
        raise ValueError("Provide either file_bytes (new upload) or receipt_id (existing receipt).")
    if file_bytes is not None and receipt_id is not None:
        raise ValueError("Provide either file_bytes or receipt_id, not both.")

    clean_date = validate_iso_date(receipt_date, "receipt_date") if receipt_date else ""
    clean_amt: Optional[int] = None
    if amount_cents is not None:
        clean_amt = abs(strict_int(amount_cents, "amount_cents"))

    clean_txn_id = strict_int(bank_txn_id, "bank_txn_id") if bank_txn_id is not None else None
    clean_entry_id = strict_int(entry_id, "entry_id") if entry_id is not None else None
    clean_receipt_id = strict_int(receipt_id, "receipt_id") if receipt_id is not None else None
    clean_vendor = str(vendor_hint or "").strip()
    clean_note = str(note or "").strip()

    doc: Optional[Dict[str, Any]] = None
    if file_bytes is not None:
        mime = detect_receipt_mime(file_bytes)
        ext = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg"}[mime]
        fname = (filename or f"receipt{ext}").strip() or f"receipt{ext}"
        doc = store_source_document(
            slug,
            bytes(file_bytes),
            fname,
            mime_type=mime,
            data_dir=data_dir,
        )

    now = _utc_now_iso()
    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        # Resolve bank_txn -> posted_entry_id / vendor_id if provided
        resolved_entry_id = clean_entry_id
        resolved_vendor_id: Optional[int] = None
        if clean_txn_id is not None:
            txn_row = con.execute(
                """
                SELECT bt.id, bt.txn_date, bt.signed_cents, tr.posted_entry_id, tr.vendor_id
                FROM bank_txns bt
                LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
                WHERE bt.id = ?
                """,
                (clean_txn_id,),
            ).fetchone()
            if txn_row is None:
                raise ValueError(f"Bank transaction #{clean_txn_id} not found in workspace '{slug}'.")
            if resolved_entry_id is None and txn_row["posted_entry_id"] is not None:
                resolved_entry_id = int(txn_row["posted_entry_id"])
            if txn_row["vendor_id"] is not None:
                resolved_vendor_id = int(txn_row["vendor_id"])
            if clean_amt is None:
                clean_amt = abs(int(txn_row["signed_cents"]))
            if not clean_date:
                clean_date = str(txn_row["txn_date"])

        if resolved_entry_id is not None:
            je_row = con.execute(
                "SELECT id FROM journal_entries WHERE id = ?",
                (resolved_entry_id,),
            ).fetchone()
            if je_row is None:
                raise ValueError(f"Journal entry #{resolved_entry_id} not found in workspace '{slug}'.")

        if clean_receipt_id is not None:
            rec_row = con.execute(
                """
                SELECT ra.id, ra.source_document_id, ra.bank_txn_id, ra.entry_id,
                       ra.receipt_date, ra.amount_cents, ra.vendor_hint, ra.note,
                       sd.sha256, sd.filename, sd.mime_type, sd.byte_size, sd.rel_path, sd.uploaded_at
                FROM receipt_attachments ra
                JOIN source_documents sd ON sd.id = ra.source_document_id
                WHERE ra.id = ?
                """,
                (clean_receipt_id,),
            ).fetchone()
            if rec_row is None:
                raise ValueError(f"Receipt attachment #{clean_receipt_id} not found in workspace '{slug}'.")
            existing_entry_id = rec_row["entry_id"]
            if existing_entry_id is not None:
                changing_entry = resolved_entry_id is not None and int(resolved_entry_id) != int(existing_entry_id)
                changing_txn = (
                    clean_txn_id is not None
                    and rec_row["bank_txn_id"] is not None
                    and int(clean_txn_id) != int(rec_row["bank_txn_id"])
                )
                if changing_entry or changing_txn:
                    reversed_row = con.execute(
                        "SELECT 1 FROM journal_entries WHERE reverses_entry_id = ? LIMIT 1",
                        (int(existing_entry_id),),
                    ).fetchone()
                    if reversed_row is None:
                        raise ValueError(
                            f"NoCRUD violation: receipt #{clean_receipt_id} is already linked to posted "
                            f"journal entry #{existing_entry_id} and cannot be reassigned unless that entry is reversed."
                        )
            source_doc_id = int(rec_row["source_document_id"])
            doc = {
                "id": source_doc_id,
                "sha256": rec_row["sha256"],
                "filename": rec_row["filename"],
                "mime_type": rec_row["mime_type"],
                "byte_size": rec_row["byte_size"],
                "rel_path": rec_row["rel_path"],
                "uploaded_at": rec_row["uploaded_at"],
            }
            new_txn_id = clean_txn_id if clean_txn_id is not None else rec_row["bank_txn_id"]
            new_entry_id = resolved_entry_id if resolved_entry_id is not None else rec_row["entry_id"]
            new_date = clean_date or rec_row["receipt_date"]
            new_amt = clean_amt if clean_amt is not None else rec_row["amount_cents"]
            new_vendor = clean_vendor or rec_row["vendor_hint"]
            new_note = clean_note or rec_row["note"]
            matched_at = now if (new_txn_id is not None or new_entry_id is not None) else ""
            con.execute(
                """
                UPDATE receipt_attachments
                SET bank_txn_id = ?,
                    entry_id = ?,
                    receipt_date = ?,
                    amount_cents = ?,
                    vendor_hint = ?,
                    note = ?,
                    matched_at = CASE WHEN ? != '' THEN ? ELSE matched_at END
                WHERE id = ?
                """,
                (
                    new_txn_id,
                    new_entry_id,
                    new_date,
                    new_amt,
                    new_vendor,
                    new_note,
                    matched_at,
                    matched_at,
                    clean_receipt_id,
                ),
            )
            att_id = clean_receipt_id
            eff_txn_id = new_txn_id
            eff_entry_id = new_entry_id
            eff_date = new_date
            eff_amt = new_amt
            eff_vendor = new_vendor
            eff_note = new_note
        else:
            assert doc is not None
            source_doc_id = int(doc["id"])
            matched_at = now if (clean_txn_id is not None or resolved_entry_id is not None) else ""
            cur = con.execute(
                """
                INSERT INTO receipt_attachments(
                    source_document_id, bank_txn_id, entry_id, receipt_date,
                    amount_cents, vendor_hint, note, matched_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_doc_id,
                    clean_txn_id,
                    resolved_entry_id,
                    clean_date,
                    clean_amt,
                    clean_vendor,
                    clean_note,
                    matched_at,
                    now,
                ),
            )
            att_id = int(cur.lastrowid)
            eff_txn_id = clean_txn_id
            eff_entry_id = resolved_entry_id
            eff_date = clean_date
            eff_amt = clean_amt
            eff_vendor = clean_vendor
            eff_note = clean_note

        entry_link_id: Optional[int] = None
        if eff_entry_id is not None:
            entry_link_id = _ensure_receipt_entry_link(
                con,
                int(eff_entry_id),
                int(eff_txn_id) if eff_txn_id is not None else None,
                source_doc_id,
                resolved_vendor_id,
                now,
            )

        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    return {
        "receipt_id": att_id,
        "source_document": doc,
        "bank_txn_id": eff_txn_id,
        "entry_id": eff_entry_id,
        "entry_link_id": entry_link_id,
        "link_type": "receipt" if entry_link_id is not None else None,
        "receipt_date": eff_date,
        "amount_cents": eff_amt,
        "vendor_hint": eff_vendor,
        "note": eff_note,
        "created_at": now,
    }


def list_receipts(
    slug: str,
    *,
    bank_txn_id: Optional[int] = None,
    unmatched_only: bool = False,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List uploaded receipts for a workspace (strictly read-only)."""
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con) or not has_receipt_attachments_table(con):
            return []
        where_parts: List[str] = []
        params: List[Any] = []
        if bank_txn_id is not None:
            where_parts.append("ra.bank_txn_id = ?")
            params.append(strict_int(bank_txn_id, "bank_txn_id"))
        if unmatched_only:
            where_parts.append("ra.bank_txn_id IS NULL AND ra.entry_id IS NULL")
        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        rows = con.execute(
            f"""
            SELECT ra.id AS receipt_id,
                   ra.source_document_id,
                   sd.sha256,
                   sd.filename,
                   sd.mime_type,
                   sd.byte_size,
                   sd.rel_path,
                   ra.bank_txn_id,
                   ra.entry_id,
                   ra.receipt_date,
                   ra.amount_cents,
                   ra.vendor_hint,
                   ra.note,
                   ra.matched_at,
                   ra.created_at,
                   bt.txn_date AS matched_txn_date,
                   bt.raw_description AS matched_txn_description,
                   bt.signed_cents AS matched_txn_signed_cents
            FROM receipt_attachments ra
            JOIN source_documents sd ON sd.id = ra.source_document_id
            LEFT JOIN bank_txns bt ON bt.id = ra.bank_txn_id
            {where_sql}
            ORDER BY ra.id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _vendor_token_overlap(vendor_hint: str, description: str, norm_payee: str) -> int:
    hint_tokens = {t for t in re.findall(r"[a-z0-9]{3,}", (vendor_hint or "").lower())}
    if not hint_tokens:
        return 0
    haystack = {
        t
        for t in re.findall(r"[a-z0-9]{3,}", f"{description or ''} {norm_payee or ''}".lower())
    }
    return len(hint_tokens & haystack)


def _find_candidates_for_criteria(
    con: sqlite3.Connection,
    amount_cents: int,
    receipt_date: Optional[str],
    vendor_hint: str,
    window_days: int,
) -> List[Dict[str, Any]]:
    target_abs = abs(strict_int(amount_cents, "amount_cents"))
    ref_date = datetime.date.fromisoformat(receipt_date) if receipt_date else None

    rows = con.execute(
        """
        SELECT bt.id AS bank_txn_id,
               bt.bank_account_id,
               ba.account_code,
               ba.institution,
               ba.last4,
               bt.txn_date,
               bt.raw_description,
               bt.norm_payee,
               bt.signed_cents,
               tr.status AS review_status,
               tr.posted_entry_id,
               tr.target_account_code
        FROM bank_txns bt
        JOIN bank_accounts ba ON ba.id = bt.bank_account_id
        LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
        WHERE ABS(bt.signed_cents) = ?
          AND COALESCE(tr.status, 'needs_review') != 'excluded_dup'
        ORDER BY bt.txn_date ASC, bt.id ASC
        """,
        (target_abs,),
    ).fetchall()

    candidates: List[Tuple[int, int, int, Dict[str, Any]]] = []
    for r in rows:
        days_apart: Optional[int] = None
        if ref_date is not None:
            try:
                tx_dt = datetime.date.fromisoformat(str(r["txn_date"]))
                diff = abs((tx_dt - ref_date).days)
            except ValueError:
                continue
            if diff > window_days:
                continue
            days_apart = diff

        overlap = _vendor_token_overlap(vendor_hint, r["raw_description"], r["norm_payee"])
        item = {
            "bank_txn_id": int(r["bank_txn_id"]),
            "bank_account_id": int(r["bank_account_id"]),
            "account_code": r["account_code"],
            "institution": r["institution"],
            "last4": r["last4"],
            "txn_date": r["txn_date"],
            "raw_description": r["raw_description"],
            "norm_payee": r["norm_payee"],
            "signed_cents": int(r["signed_cents"]),
            "amount_cents": abs(int(r["signed_cents"])),
            "review_status": r["review_status"] or "needs_review",
            "posted_entry_id": r["posted_entry_id"],
            "target_account_code": r["target_account_code"],
            "days_apart": days_apart,
            "vendor_token_matches": overlap,
            "exact_cent_match": True,
        }
        sort_days = days_apart if days_apart is not None else 0
        candidates.append((sort_days, -overlap, int(r["bank_txn_id"]), item))

    candidates.sort(key=lambda tup: (tup[0], tup[1], tup[2]))
    return [c[3] for c in candidates]


def match_receipts(
    slug: str,
    *,
    receipt_id: Optional[int] = None,
    amount_cents: Optional[int] = None,
    receipt_date: Optional[str] = None,
    vendor_hint: str = "",
    window_days: int = DEFAULT_MATCH_WINDOW_DAYS,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Deterministic exact-cent + `±window_days` (default `±7`) receipt match suggestions.

    Modes:
      1. `receipt_id` provided: return ranked exact-cent candidates for that receipt.
      2. `amount_cents` provided: return ranked exact-cent candidates for ad-hoc criteria.
      3. Neither provided: scan all unmatched receipts in `receipt_attachments` and
         return match suggestions for each.
    """
    win = strict_int(window_days, "window_days")
    if win < 0 or win > 90:
        raise ValueError("window_days must be between 0 and 90.")
    clean_date = validate_iso_date(receipt_date, "receipt_date") if receipt_date else None

    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            raise ValueError(f"Workspace '{slug}' does not have SMB sidecar schema initialized.")

        if receipt_id is not None:
            if not has_receipt_attachments_table(con):
                raise ValueError(f"Receipt attachment #{receipt_id} not found in workspace '{slug}'.")
            rid = strict_int(receipt_id, "receipt_id")
            rec = con.execute(
                """
                SELECT ra.id, ra.source_document_id, sd.filename, ra.receipt_date,
                       ra.amount_cents, ra.vendor_hint, ra.bank_txn_id, ra.entry_id
                FROM receipt_attachments ra
                JOIN source_documents sd ON sd.id = ra.source_document_id
                WHERE ra.id = ?
                """,
                (rid,),
            ).fetchone()
            if rec is None:
                raise ValueError(f"Receipt attachment #{rid} not found in workspace '{slug}'.")
            eff_amt = amount_cents if amount_cents is not None else rec["amount_cents"]
            eff_date = clean_date or (rec["receipt_date"] or None)
            eff_vendor = vendor_hint or rec["vendor_hint"] or ""
            cands = (
                _find_candidates_for_criteria(con, int(eff_amt), eff_date, eff_vendor, win)
                if eff_amt is not None
                else []
            )
            return {
                "slug": slug,
                "mode": "single_receipt",
                "receipt_id": rid,
                "filename": rec["filename"],
                "amount_cents": eff_amt,
                "receipt_date": eff_date or "",
                "vendor_hint": eff_vendor,
                "window_days": win,
                "candidate_count": len(cands),
                "candidates": cands,
            }

        if amount_cents is not None:
            amt = abs(strict_int(amount_cents, "amount_cents"))
            cands = _find_candidates_for_criteria(con, amt, clean_date, vendor_hint, win)
            return {
                "slug": slug,
                "mode": "criteria",
                "amount_cents": amt,
                "receipt_date": clean_date or "",
                "vendor_hint": vendor_hint,
                "window_days": win,
                "candidate_count": len(cands),
                "candidates": cands,
            }

        # Scan all unmatched receipts
        if not has_receipt_attachments_table(con):
            return {
                "slug": slug,
                "mode": "unmatched_batch",
                "window_days": win,
                "unmatched_receipt_count": 0,
                "matches": [],
            }

        unmatched = con.execute(
            """
            SELECT ra.id AS receipt_id, ra.source_document_id, sd.filename,
                   ra.receipt_date, ra.amount_cents, ra.vendor_hint
            FROM receipt_attachments ra
            JOIN source_documents sd ON sd.id = ra.source_document_id
            WHERE ra.bank_txn_id IS NULL AND ra.entry_id IS NULL
            ORDER BY ra.id ASC
            """
        ).fetchall()

        results: List[Dict[str, Any]] = []
        for rec in unmatched:
            eff_amt = rec["amount_cents"]
            eff_date = rec["receipt_date"] or None
            cands = (
                _find_candidates_for_criteria(
                    con, int(eff_amt), eff_date, rec["vendor_hint"] or "", win
                )
                if eff_amt is not None
                else []
            )
            results.append(
                {
                    "receipt_id": int(rec["receipt_id"]),
                    "source_document_id": int(rec["source_document_id"]),
                    "filename": rec["filename"],
                    "amount_cents": eff_amt,
                    "receipt_date": eff_date or "",
                    "vendor_hint": rec["vendor_hint"] or "",
                    "candidate_count": len(cands),
                    "candidates": cands,
                }
            )
        return {
            "slug": slug,
            "mode": "unmatched_batch",
            "window_days": win,
            "unmatched_receipt_count": len(results),
            "matches": results,
        }
    finally:
        con.close()
