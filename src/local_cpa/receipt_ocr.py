"""
Loopback-Only Local Vision OCR for Scanned Receipts (LocalCPA v0.5.0+).

Privacy & IRC § 7216 invariants:
  - Strictly connects to loopback hosts (`127.0.0.1` / `localhost` / `::1`) by default
    via `classifier.assert_allowed_llm_url` and `_build_strict_loopback_opener`
    (proxy-free, redirect-blocked).
  - Zero third-party dependencies (pure Python stdlib `base64`, `json`, `urllib`).
  - Never auto-posts or mutates `journal_entries` / `bank_txns`: ONLY populates
    `receipt_attachments` metadata (`receipt_date`, `amount_cents`, `vendor_hint`, `note`)
    and logs an append-only audit row in `llm_runs` (`task_type='receipt_ocr'`),
    then immediately runs `match_receipts()` to surface exact-cent `±7` day candidates.
  - Exact integer-cent arithmetic (`to_cents` / `Decimal`) for extracted totals.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .classifier import (
    MAX_RESPONSE_BYTES,
    _CODE_FENCE_RE,
    _THINK_BLOCK_RE,
    _build_strict_loopback_opener,
    assert_allowed_llm_url,
)
from .ledger import _safe_rollback, _utc_now_iso, from_cents, to_cents, validate_iso_date
from .net_guard import resolve_and_validate_ip
from .primitives import strict_int
from .receipts import detect_receipt_mime, match_receipts
from .schema_smb import ensure_smb_schema
from .workspaces import open_workspace_ledger, resolve_workspace_paths

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
PROMPT_VERSION_RECEIPT_OCR = "receipt-ocr-v1"
TASK_TYPE_RECEIPT_OCR = "receipt_ocr"

VISION_MODEL_PATTERNS: Tuple[str, ...] = (
    "qwen2.5vl",
    "qwen2.5-vl",
    "qwen3-vl",
    "qwen3vl",
    "llama3.2-vision",
    "minicpm-v",
    "llava",
    "moondream",
    "pixtral",
    "bakllava",
    "gemma3",
)

OCR_SYSTEM_PROMPT = (
    "You are a precise receipt OCR extractor for a CPA write-up workbench. "
    "Extract fields strictly from the receipt image and return ONLY valid JSON with keys: "
    '{"receipt_date":"YYYY-MM-DD or empty string",'
    '"total_amount":"exact decimal total like 42.19 or empty string",'
    '"vendor_name":"merchant name or empty string",'
    '"line_items":[{"description":"item text","amount":"decimal string or empty"}]}. '
    "Never invent values that are not visible on the receipt."
)


def _normalize_base_url(base_url: str) -> str:
    raw = str(base_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
    for suffix in ("/api/chat", "/api/tags", "/v1", "/api"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)].rstrip("/")
            break
    return raw


def _fmt_cents_plain(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    dollars, rem = divmod(abs(int(cents)), 100)
    return f"{sign}{dollars}.{rem:02d}"


def _is_vision_model_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    return any(pat in low for pat in VISION_MODEL_PATTERNS)


def discover_local_vision_model(
    base_url: str = DEFAULT_OLLAMA_URL,
    *,
    allow_private_lan: bool = False,
    timeout_s: float = 5.0,
) -> Optional[str]:
    """
    Query a loopback-only Ollama server (`/api/tags`) and return the best installed
    vision-capable model name, or None if unavailable / no vision model is installed.
    """
    clean_base = _normalize_base_url(base_url)
    tags_url = f"{clean_base}/api/tags"
    validated_ip, orig_host, _port = resolve_and_validate_ip(tags_url, allow_private_lan=allow_private_lan)

    opener = _build_strict_loopback_opener(validated_ip, orig_host)
    req = urllib.request.Request(tags_url, method="GET", headers={"Accept": "application/json"})
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES)
    except (urllib.error.URLError, OSError, TimeoutError):
        return None

    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None

    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return None

    names = [str(m.get("name", "")).strip() for m in models if isinstance(m, dict) and m.get("name")]
    # Prefer VISION_MODEL_PATTERNS order (e.g. qwen2.5vl / llama3.2-vision first)
    for pat in VISION_MODEL_PATTERNS:
        for nm in names:
            if pat in nm.lower():
                return nm
    return None


def _coerce_iso_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        return validate_iso_date(s, "receipt_date")
    except ValueError:
        pass
    # Handle common US receipt formats MM/DD/YYYY or MM-DD-YYYY
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})", s)
    if m:
        mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yy < 100:
            yy += 2000
        try:
            return datetime.date(yy, mm, dd).isoformat()
        except ValueError:
            return ""
    return ""


def _parse_optional_cents(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return abs(to_cents(s))
    except Exception:
        return None


def _parse_ocr_json(raw_text: str) -> Dict[str, Any]:
    cleaned = _THINK_BLOCK_RE.sub("", str(raw_text or "")).strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    # Extract first JSON object if wrapped in prose
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Vision model response was not a JSON object.")

    receipt_date = _coerce_iso_date(data.get("receipt_date"))
    total_cents = _parse_optional_cents(data.get("total_amount"))
    vendor_name = str(data.get("vendor_name") or "").strip()[:120]

    raw_items = data.get("line_items")
    line_items: List[Dict[str, Any]] = []
    if isinstance(raw_items, list):
        for item in raw_items[:50]:
            if not isinstance(item, dict):
                continue
            desc = str(item.get("description") or "").strip()[:120]
            amt_c = _parse_optional_cents(item.get("amount"))
            if desc or amt_c is not None:
                line_items.append(
                    {
                        "description": desc,
                        "amount_cents": amt_c,
                        "amount": from_cents(amt_c) if amt_c is not None else None,
                    }
                )

    return {
        "receipt_date": receipt_date,
        "total_amount": _fmt_cents_plain(total_cents) if total_cents is not None else "",
        "amount_cents": total_cents,
        "vendor_name": vendor_name,
        "line_items": line_items,
    }


def _call_ollama_vision(
    *,
    base_url: str,
    model: str,
    image_bytes: bytes,
    allow_private_lan: bool = False,
    timeout_s: float = 90.0,
) -> Tuple[Dict[str, Any], int]:
    """Call Ollama native `/api/chat` with base64 image payload strictly over loopback."""
    clean_base = _normalize_base_url(base_url)
    chat_url = f"{clean_base}/api/chat"
    validated_ip, orig_host, _port = resolve_and_validate_ip(chat_url, allow_private_lan=allow_private_lan)

    b64_img = base64.b64encode(image_bytes).decode("ascii")
    req_body = {
        "model": model,
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"temperature": 0},
        "messages": [
            {"role": "system", "content": OCR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "Extract receipt_date, total_amount, vendor_name, and line_items as JSON.",
                "images": [b64_img],
            },
        ],
    }

    opener = _build_strict_loopback_opener(validated_ip, orig_host)
    req = urllib.request.Request(
        chat_url,
        data=json.dumps(req_body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(512).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        raise RuntimeError(
            f"Local vision server HTTP {exc.code} at {chat_url} (model={model!r}): {detail or exc.reason}"
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise RuntimeError(
            f"Could not connect to local Ollama vision server at {clean_base}: {exc}. "
            "Start Ollama locally and ensure a vision model (e.g. qwen2.5vl:7b or llama3.2-vision) is installed."
        ) from exc

    latency_ms = max(0, int((time.monotonic() - t0) * 1000))
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Local vision server returned invalid JSON: {exc}") from exc
    msg = payload.get("message") if isinstance(payload, dict) else None
    content = msg.get("content", "") if isinstance(msg, dict) else ""
    if not content:
        raise RuntimeError("Local vision model returned an empty response.")
    try:
        parsed = _parse_ocr_json(str(content))
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Local vision model returned unparseable OCR JSON: {exc}") from exc
    return parsed, latency_ms


def ocr_receipt(
    slug: str,
    receipt_id: int,
    *,
    model: Optional[str] = None,
    base_url: str = DEFAULT_OLLAMA_URL,
    allow_private_lan: bool = False,
    window_days: int = 7,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Run loopback-only local Vision OCR on an uploaded PNG/JPEG receipt attachment.

    - Reads the content-addressed image strictly under `books/<slug>/documents/`.
    - Extracts `{receipt_date, total_amount, amount_cents, vendor_name, line_items}` via Ollama `/api/chat`.
    - Populates `receipt_attachments` metadata (never auto-posting or altering `journal_entries`).
    - Records an append-only audit row in `llm_runs` (`task_type='receipt_ocr'`).
    - Immediately runs `match_receipts()` so exact-cent `±window_days` candidates surface right away.
    """
    rid = strict_int(receipt_id, "receipt_id")
    clean_base = _normalize_base_url(base_url)
    assert_allowed_llm_url(f"{clean_base}/api/chat", allow_private_lan=allow_private_lan)

    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    con = open_workspace_ledger(slug, data_dir=data_dir)
    try:
        con.execute("BEGIN IMMEDIATE")
        ensure_smb_schema(con)
        rec = con.execute(
            """
            SELECT ra.id, ra.source_document_id, ra.bank_txn_id, ra.entry_id,
                   ra.receipt_date, ra.amount_cents, ra.vendor_hint, ra.note,
                   sd.sha256, sd.filename, sd.mime_type, sd.rel_path
            FROM receipt_attachments ra
            JOIN source_documents sd ON sd.id = ra.source_document_id
            WHERE ra.id = ?
            """,
            (rid,),
        ).fetchone()
        con.execute("COMMIT")
    except Exception:
        _safe_rollback(con, True)
        con.close()
        raise
    finally:
        con.close()

    if rec is None:
        raise ValueError(f"Receipt attachment #{rid} not found in workspace '{slug}'.")
    if rec["entry_id"] is not None:
        con_chk = open_workspace_ledger(slug, data_dir=data_dir)
        try:
            rev = con_chk.execute(
                "SELECT 1 FROM journal_entries WHERE reverses_entry_id = ? LIMIT 1",
                (int(rec["entry_id"]),),
            ).fetchone()
        finally:
            con_chk.close()
        if rev is None:
            raise ValueError(
                f"NoCRUD violation: receipt #{rid} is already linked to posted journal entry "
                f"#{int(rec['entry_id'])} and cannot be overwritten by OCR unless that entry is reversed."
            )

    # Confine file read strictly inside workspace documents/
    docs_root = paths.documents_dir.resolve()
    img_path = (docs_root / str(rec["rel_path"])).resolve()
    try:
        img_path.relative_to(docs_root)
    except ValueError as exc:
        raise ValueError("Receipt file path failed workspace confinement check.") from exc
    if not img_path.is_file():
        raise FileNotFoundError(f"Receipt file missing on disk: {rec['rel_path']}")

    image_bytes = img_path.read_bytes()
    mime = detect_receipt_mime(image_bytes)
    if mime not in ("image/png", "image/jpeg"):
        raise ValueError(
            f"Local Vision OCR supports PNG and JPEG receipt images (got {mime!r} for receipt #{rid})."
        )

    chosen_model = str(model or "").strip()
    if not chosen_model:
        discovered = discover_local_vision_model(
            clean_base, allow_private_lan=allow_private_lan
        )
        if not discovered:
            raise RuntimeError(
                f"No local vision model found on {clean_base}. "
                "Install a local vision model (e.g. 'ollama pull qwen2.5vl:7b' or 'ollama pull llama3.2-vision') "
                "or pass --model explicitly."
            )
        chosen_model = discovered

    extracted, latency_ms = _call_ollama_vision(
        base_url=clean_base,
        model=chosen_model,
        image_bytes=image_bytes,
        allow_private_lan=allow_private_lan,
    )

    now = _utc_now_iso()
    input_hash = hashlib.sha256(image_bytes).hexdigest()

    new_date = extracted["receipt_date"] or str(rec["receipt_date"] or "")
    new_amt = (
        extracted["amount_cents"]
        if extracted["amount_cents"] is not None
        else rec["amount_cents"]
    )
    new_vendor = extracted["vendor_name"] or str(rec["vendor_hint"] or "")
    item_summary = ""
    if extracted["line_items"]:
        parts = []
        for it in extracted["line_items"][:5]:
            if it["description"] and it["amount"] is not None:
                parts.append(f"{it['description']} (${it['amount']:.2f})")
            elif it["description"]:
                parts.append(it["description"])
        if parts:
            item_summary = "OCR items: " + "; ".join(parts)
    existing_note = str(rec["note"] or "").strip()
    if item_summary and item_summary not in existing_note:
        new_note = f"{existing_note} | {item_summary}".strip(" |") if existing_note else item_summary
    else:
        new_note = existing_note

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        con.execute(
            """
            UPDATE receipt_attachments
            SET receipt_date = ?,
                amount_cents = ?,
                vendor_hint = ?,
                note = ?
            WHERE id = ?
            """,
            (new_date, new_amt, new_vendor, new_note, rid),
        )
        con.execute(
            """
            INSERT INTO llm_runs(
                input_hash, model_id, prompt_version, task_type, output_json, latency_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                input_hash,
                chosen_model,
                PROMPT_VERSION_RECEIPT_OCR,
                TASK_TYPE_RECEIPT_OCR,
                json.dumps(extracted, sort_keys=True),
                latency_ms,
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

    matches = match_receipts(
        slug, receipt_id=rid, window_days=window_days, data_dir=data_dir
    )
    return {
        "receipt_id": rid,
        "model": chosen_model,
        "base_url": clean_base,
        "latency_ms": latency_ms,
        "extracted": extracted,
        "updated_receipt": {
            "receipt_id": rid,
            "receipt_date": new_date,
            "amount_cents": new_amt,
            "vendor_hint": new_vendor,
            "note": new_note,
        },
        "candidates": matches.get("candidates", []),
        "candidate_count": int(matches.get("candidate_count", 0)),
        "matches": [matches] if matches.get("candidates") is not None else [],
        "note": "OCR populated receipt metadata only; review and attach manually (never auto-posted).",
    }
