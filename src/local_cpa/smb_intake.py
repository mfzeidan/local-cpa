"""
Stateful Bank & Credit-Card CSV Intake, Exact Integer-Cent Tie-Outs,
Statement Continuity Detection, Transfer Pairing, and Deterministic Waterfall Suggestions
for LocalCPA v0.3+.

Universal `bank_txns.signed_cents` cash-flow sign convention across all accounts:
  - signed_cents < 0 : Outflow / Spend / Card Purchase / Fee (CR bank GL account)
  - signed_cents > 0 : Inflow / Deposit / Refund / Credit-Card Payment (DR bank GL account)

Exact integer-cent tie-out math (zero floats):
  - checking / savings (ASSET) : computed_closing_cents = opening_cents + sum(signed_cents)
  - credit_card (LIABILITY)    : computed_closing_cents = opening_cents - sum(signed_cents)
  - variance_cents             : closing_cents - computed_closing_cents
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import re
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .csv_formats import (
    enrich_and_filter_row,
    list_bank_csv_presets,
    preprocess_bank_csv,
    resolve_type_indicator_sign,
)
from .guardrails import (
    detect_guardrails,
    evaluate_personal_card_batch,
    has_transfer_signal,
    lookup_merchant_pack,
    normalize_payee,
)
from .intake import _find_col, _parse_any_date, _parse_money_cell
from .ledger import _safe_rollback, _utc_now_iso, validate_iso_date
from .primitives import strict_int
from .schema_smb import ensure_smb_schema, has_smb_schema
from .workspaces import (
    _firm_db_for,
    open_firm_db,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    store_source_document,
)

PARSER_VERSION = "csv-v1"
JSON_FEED_PARSER_VERSION = "json-feed-v1"


def _dec_to_cents(val: Decimal) -> int:
    """Convert an already-2dp quantized Decimal dollar amount to exact integer cents."""
    return int((val * Decimal("100")).to_integral_exact())


def _normalize_raw_desc_for_fp(raw_description: str) -> str:
    return " ".join((raw_description or "").strip().upper().split())


def compute_txn_fingerprint(
    bank_account_id: int,
    iso_date: str,
    signed_cents: int,
    norm_desc: str,
    duplicate_ordinal: int,
) -> str:
    """
    Compute deterministic SHA-256 hex fingerprint for a raw bank/card statement line.
    Includes `duplicate_ordinal` (1, 2, ...) so legitimate same-day repeat charges within
    a single statement receive distinct fingerprints while cross-batch re-imports match.
    """
    acct_id = strict_int(bank_account_id, "bank_account_id")
    cents = strict_int(signed_cents, "signed_cents")
    ordinal = strict_int(duplicate_ordinal, "duplicate_ordinal")
    if ordinal < 1:
        raise ValueError("duplicate_ordinal must be >= 1")
    clean_date = str(iso_date).strip()
    if not clean_date:
        raise ValueError("iso_date is required for fingerprint")
    clean_desc = str(norm_desc)
    payload = f"{acct_id}|{clean_date}|{cents}|{clean_desc}|{ordinal}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _decode_csv_bytes(csv_bytes: bytes) -> str:
    if not isinstance(csv_bytes, (bytes, bytearray)):
        raise TypeError("csv_bytes must be bytes or bytearray")
    if not csv_bytes:
        raise ValueError("csv_bytes is empty")
    try:
        text = bytes(csv_bytes).decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = bytes(csv_bytes).decode("cp1252")
        except UnicodeDecodeError as exc:
            raise ValueError("Unable to decode CSV bytes as UTF-8 or CP1252.") from exc
    text = text.lstrip("\ufeff")
    if not text.strip():
        raise ValueError("CSV content is empty.")
    return text


def _extract_col_spec(mapping: Dict[str, Any], headers_set: set[str]) -> Optional[Dict[str, Optional[str]]]:
    """Validate and normalize a column mapping dict against CSV headers."""
    if not isinstance(mapping, dict) or not mapping:
        return None
    date_col = mapping.get("date")
    desc_col = mapping.get("description")
    amt_col = mapping.get("amount")
    dr_col = mapping.get("debit") or mapping.get("outflow")
    cr_col = mapping.get("credit") or mapping.get("inflow")

    if not date_col or date_col not in headers_set:
        return None
    if desc_col is not None and desc_col != "" and desc_col not in headers_set:
        return None
    if amt_col:
        if amt_col not in headers_set:
            return None
        return {
            "date": date_col,
            "description": desc_col or None,
            "amount": amt_col,
            "debit": None,
            "credit": None,
        }
    if dr_col and cr_col and dr_col != cr_col and dr_col in headers_set and cr_col in headers_set:
        return {
            "date": date_col,
            "description": desc_col or None,
            "amount": None,
            "debit": dr_col,
            "credit": cr_col,
        }
    return None


def _resolve_columns(
    headers: List[str],
    sign_convention: str,
    explicit_map: Optional[Dict[str, str]],
    saved_map_json: str,
    *,
    detected_format: str = "generic",
) -> Dict[str, Optional[str]]:
    headers_set = set(headers)
    h_low = {h.strip().lower() for h in headers if h}

    if explicit_map is not None:
        spec = _extract_col_spec(explicit_map, headers_set)
        if spec is None:
            raise ValueError(
                f"Provided column_map {explicit_map!r} does not match CSV headers {headers}."
            )
        if sign_convention == "split_dr_cr" and not (spec["debit"] and spec["credit"]):
            raise ValueError(
                "Account sign_convention is 'split_dr_cr' but column_map did not specify debit/outflow and credit/inflow columns."
            )
        return spec

    if saved_map_json and detected_format == "generic":
        try:
            saved_obj = json.loads(saved_map_json)
        except json.JSONDecodeError:
            saved_obj = None
        if isinstance(saved_obj, dict) and saved_obj:
            spec = _extract_col_spec(saved_obj, headers_set)
            if spec is not None:
                if sign_convention != "split_dr_cr" or (spec["debit"] and spec["credit"]):
                    return spec

    # Auto-detect headers
    date_col = _find_col(
        headers,
        (
            "date",
            "post date",
            "posted date",
            "posting date",
            "transaction date",
            "trans date",
            "created (utc)",
            "available on (utc)",
        ),
    )
    desc_col = _find_col(
        headers,
        (
            "description",
            "transaction description",
            "memo",
            "payee",
            "merchant",
            "name",
            "bank description",
            "details",
        ),
    )
    dr_col = _find_col(
        headers,
        ("debit amount", "debit", "withdrawal amount", "withdrawal", "outflow", "charges", "charge"),
    )
    cr_col = _find_col(
        headers,
        ("credit amount", "credit", "deposit amount", "deposit", "inflow", "payments", "payment"),
        exclude=(dr_col,) if dr_col else (),
    )
    has_split = bool(dr_col and cr_col and dr_col != cr_col)

    if sign_convention == "split_dr_cr":
        if not date_col or not has_split:
            raise ValueError(
                f"Could not detect required split_dr_cr columns (Date + Debit/Outflow + Credit/Inflow). "
                f"Found headers: {headers}"
            )
        return {
            "date": date_col,
            "description": desc_col,
            "amount": None,
            "debit": dr_col,
            "credit": cr_col,
        }

    prefer_net = detected_format in ("stripe", "paypal", "stripe_paypal") or ("net" in h_low and "fee" in h_low)
    amt_candidates = (
        ("net", "net amount", "amount", "transaction amount", "value")
        if prefer_net
        else ("amount", "transaction amount", "net amount", "net", "value")
    )

    amt_col = None
    if not has_split:
        amt_col = _find_col(
            headers,
            amt_candidates,
            exclude_substrings=(
                "debit",
                "credit",
                "withdrawal",
                "deposit",
                "outflow",
                "inflow",
                "charge",
                "payment",
            ),
        )
    else:
        # Check if there is an explicit single 'amount'/'net' column alongside unrelated columns
        amt_col = _find_col(
            headers,
            amt_candidates[:4],
            exclude_substrings=("debit", "credit", "withdrawal", "deposit", "outflow", "inflow"),
        )
        if amt_col:
            has_split = False

    if not date_col or (not amt_col and not has_split):
        raise ValueError(
            f"Could not detect required CSV columns (Date + Amount or Debit/Credit). Found headers: {headers}"
        )

    if has_split:
        return {
            "date": date_col,
            "description": desc_col,
            "amount": None,
            "debit": dr_col,
            "credit": cr_col,
        }
    return {
        "date": date_col,
        "description": desc_col,
        "amount": amt_col,
        "debit": None,
        "credit": None,
    }


def _parse_csv_rows(
    csv_text: str,
    sign_convention: str,
    explicit_map: Optional[Dict[str, str]],
    saved_map_json: str,
    *,
    csv_preset: str = "auto",
) -> Tuple[List[Dict[str, Any]], Dict[str, str], Dict[str, Any]]:
    prep = preprocess_bank_csv(
        csv_text,
        preset=csv_preset,
        account_sign_convention=sign_convention,
        has_custom_map=bool(explicit_map),
    )
    eff_csv_text = prep["csv_text"]
    detected_format = prep["detected_format"]
    eff_sign = prep["effective_sign_convention"]
    row_offset = int(prep.get("header_row_offset", 0))

    reader = csv.DictReader(io.StringIO(eff_csv_text))
    headers = [h for h in (reader.fieldnames or []) if h is not None]
    if not headers:
        raise ValueError("CSV has no header row.")
    headers_lower_map = {h.strip().lower(): h for h in headers if h is not None}

    col_spec = _resolve_columns(
        headers,
        eff_sign,
        explicit_map,
        saved_map_json,
        detected_format=detected_format,
    )
    date_col = col_spec["date"]
    desc_col = col_spec["description"]
    amt_col = col_spec["amount"]
    dr_col = col_spec["debit"]
    cr_col = col_spec["credit"]
    assert date_col is not None

    use_split = bool(dr_col and cr_col and not amt_col)
    parsed: List[Dict[str, Any]] = []
    errors: List[str] = []
    skipped_non_posted = 0

    for rel_row_num, row in enumerate(reader, start=2):
        row_num = rel_row_num + row_offset
        # Skip completely empty lines (ignoring trailing extra-comma `None` column)
        if not any((v or "").strip() for k, v in row.items() if k is not None):
            continue

        raw_desc_in = (row.get(desc_col) or "").strip() if desc_col else ""
        should_skip, raw_desc = enrich_and_filter_row(
            row,
            detected_format=detected_format,
            raw_desc=raw_desc_in,
            headers_lower_map=headers_lower_map,
        )
        if should_skip:
            skipped_non_posted += 1
            continue

        raw_date = (row.get(date_col) or "").strip()
        dt = _parse_any_date(raw_date)
        if dt is None:
            errors.append(f"Row {row_num}: invalid date {raw_date!r}")

        signed_cents: Optional[int] = None
        if use_split:
            assert dr_col is not None and cr_col is not None
            dr_raw = row.get(dr_col) or ""
            cr_raw = row.get(cr_col) or ""
            dr_val, dr_st = _parse_money_cell(dr_raw, allow_blank=True)
            cr_val, cr_st = _parse_money_cell(cr_raw, allow_blank=True)
            if dr_st == "error" or cr_st == "error":
                errors.append(
                    f"Row {row_num}: invalid debit/credit money cell (debit={dr_raw!r}, credit={cr_raw!r})"
                )
            elif dr_st == "blank" and cr_st == "blank":
                errors.append(f"Row {row_num}: both debit and credit cells are blank")
            else:
                assert dr_val is not None and cr_val is not None
                dr_cents = _dec_to_cents(dr_val)
                cr_cents = _dec_to_cents(cr_val)
                if dr_cents != 0 and cr_cents != 0:
                    errors.append(
                        f"Row {row_num}: both debit ({dr_raw!r}) and credit ({cr_raw!r}) are non-zero"
                    )
                else:
                    # Universal sign convention: inflow_cents - outflow_cents
                    signed_cents = abs(cr_cents) - abs(dr_cents)
        else:
            assert amt_col is not None
            raw_amt = row.get(amt_col) or ""
            amt_val, amt_st = _parse_money_cell(raw_amt, allow_blank=False)
            if amt_st == "blank":
                errors.append(f"Row {row_num}: blank amount in column {amt_col!r}")
            elif amt_val is None or amt_st == "error":
                errors.append(f"Row {row_num}: invalid amount {raw_amt!r}")
            else:
                raw_cents = _dec_to_cents(amt_val)
                type_signed = resolve_type_indicator_sign(raw_cents, row, headers_lower_map)
                if type_signed is not None:
                    signed_cents = type_signed
                elif eff_sign == "positive_outflow":
                    signed_cents = -raw_cents
                else:
                    signed_cents = raw_cents

        if dt is not None and signed_cents is not None:
            parsed.append(
                {
                    "row_num": row_num,
                    "source_row_index": row_num,
                    "iso_date": dt.isoformat(),
                    "raw_description": raw_desc,
                    "signed_cents": signed_cents,
                }
            )

    if errors:
        preview = "; ".join(errors[:10])
        suffix = f" (and {len(errors) - 10} more)" if len(errors) > 10 else ""
        raise ValueError(f"CSV parse failed with {len(errors)} error(s): {preview}{suffix}")

    if not parsed:
        raise ValueError("CSV contains zero valid transaction rows.")

    clean_map: Dict[str, str] = {"date": date_col}
    if desc_col:
        clean_map["description"] = desc_col
    if use_split:
        assert dr_col is not None and cr_col is not None
        clean_map["debit"] = dr_col
        clean_map["credit"] = cr_col
    else:
        assert amt_col is not None
        clean_map["amount"] = amt_col

    format_meta = {
        "detected_format": detected_format,
        "effective_sign_convention": eff_sign,
        "preamble_lines_stripped": int(prep.get("preamble_lines_stripped", 0)),
        "skipped_non_posted_rows": skipped_non_posted,
    }
    return parsed, clean_map, format_meta


_SCHED_C_TO_TEMPLATE_MAP: Dict[str, Dict[str, str]] = {
    "s-corp-1120s": {
        "1099": "1099", "3100": "3300", "3200": "3200", "3300": "3200",
        "4010": "4010", "5010": "5010", "5020": "5020",
        "6080": "6160", "6090": "6196", "6100": "6191", "6110": "6191",
        "6130": "6140", "6140": "6180", "6150": "6193", "6161": "6130",
        "6162": "6130", "6170": "6192", "6180": "6194", "6201": "6110",
        "6202": "6110", "6210": "6090", "6220": "6194", "6230": "6120",
        "6241": "6196", "6242": "6197", "6250": "6195", "6260": "6080",
        "6271": "6198", "6272": "6199", "6273": "6194", "6274": "6194",
        "6990": "6990",
    },
    "partnership-1065": {
        "1099": "1099", "3100": "3100", "3200": "3200", "3300": "3300",
        "4010": "4010", "5010": "5010", "5020": "5020",
        "6080": "6201", "6090": "6207", "6100": "6202", "6110": "6202",
        "6130": "6160", "6140": "6190", "6150": "6204", "6161": "6150",
        "6162": "6150", "6170": "6203", "6180": "6205", "6201": "6130",
        "6202": "6130", "6210": "6110", "6220": "6205", "6230": "6140",
        "6241": "6207", "6242": "6208", "6250": "6206", "6260": "6090",
        "6271": "6209", "6272": "6209", "6273": "6205", "6274": "6205",
        "6990": "6990",
    },
    "schedule-e-rental": {
        "1099": "1099", "3100": "3100", "3200": "3200", "3300": "3200",
        "4010": "4010", "6080": "6050", "6090": "6060", "6100": "6080",
        "6110": "6070", "6130": "6180", "6150": "6090", "6161": "6120",
        "6162": "6130", "6170": "6100", "6180": "6150", "6210": "6140",
        "6220": "6150", "6230": "6160", "6241": "6060", "6242": "6193",
        "6250": "6170", "6271": "6192", "6272": "6192", "6273": "6150",
        "6274": "6150", "6990": "6990",
    },
}


def _translate_sched_c_code(code: Optional[str], template: str, valid_accounts: set[str]) -> Optional[str]:
    """Translate a Schedule C guardrail/merchant-pack code to the workspace's canonical entity template."""
    from .tax_tables import canonical_template_name

    if not code:
        return None
    canon_tpl = canonical_template_name(template or "schedule-c-cash")
    if canon_tpl == "schedule-c-cash":
        return code if code in valid_accounts else None
    tmap = _SCHED_C_TO_TEMPLATE_MAP.get(canon_tpl)
    if tmap is not None:
        mapped = tmap.get(code)
        return mapped if (mapped and mapped in valid_accounts) else None
    # Non-SMB templates (commercial, gasb-municipal): never map Schedule C 4010/6xxx onto governmental/GAAP accounts
    if code == "1099" and "1099" in valid_accounts:
        return "1099"
    return None


def _detect_workspace_template(con: sqlite3.Connection) -> str:
    from .tax_tables import canonical_template_name

    row = con.execute("SELECT value FROM ext_meta WHERE key = 'template'").fetchone()
    if row and row[0]:
        return canonical_template_name(str(row[0]).strip())
    row2 = con.execute("SELECT value FROM ledger_meta WHERE key = 'template'").fetchone()
    if row2 and row2[0]:
        return canonical_template_name(str(row2[0]).strip())
    return "schedule-c-cash"


def _resolve_workspace_de_minimis_threshold_cents(con: sqlite3.Connection) -> int:
    from .tax_tables import DE_MINIMIS_SAFE_HARBOR_CENTS

    rows = con.execute(
        """
        SELECT key, value FROM ext_meta
        WHERE key IN (
            'de_minimis_threshold_cents',
            'de_minimis_safe_harbor_cents',
            'capitalization_threshold_cents'
        )
        """
    ).fetchall()
    meta = {str(r[0]): str(r[1]) for r in rows}
    for key in (
        "de_minimis_threshold_cents",
        "de_minimis_safe_harbor_cents",
        "capitalization_threshold_cents",
    ):
        raw = meta.get(key)
        if raw is not None and raw.strip() != "":
            try:
                val = strict_int(raw.strip(), key)
                if val > 0:
                    return val
            except ValueError:
                pass
    return DE_MINIMIS_SAFE_HARBOR_CENTS


def _rule_matches(rule: Dict[str, Any], norm_payee: str, raw_description: str) -> bool:
    pattern = str(rule.get("pattern") or "")
    if not pattern.strip():
        return False
    match_type = str(rule.get("match_type") or "contains").strip().lower()
    norm_u = (norm_payee or "").strip().upper()
    raw_u = (raw_description or "").strip().upper()
    pat_u = pattern.strip().upper()

    if match_type == "exact":
        return norm_u == pat_u or raw_u == pat_u
    if match_type == "startswith":
        return norm_u.startswith(pat_u) or raw_u.startswith(pat_u)
    if match_type == "contains":
        return pat_u in norm_u or pat_u in raw_u
    if match_type == "regex":
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error:
            return False
        return bool(rx.search(norm_payee or "") or rx.search(raw_description or ""))
    return False


def apply_waterfall_suggestions(
    con: sqlite3.Connection,
    *,
    firm_rules: List[Dict[str, Any]],
    batch_id: Optional[int] = None,
) -> Dict[str, int]:
    """
    Run deterministic categorization & guardrail waterfall on `txn_review` rows where
    `status = 'needs_review'` and `paired_bank_txn_id IS NULL`.

    Resolution order:
      1. Guardrail detectors (`detect_guardrails`) — always recorded on every row.
      2. Client `rules` (`active=1`, priority ASC, id ASC), then `firm_rules`.
         Only tier eligible for `status='ready'`, and ONLY IF `rule.auto_approve == 1`
         AND `not guard['auto_approve_blocked']` AND `not guard['de_minimis_flag']`.
      3. Client History (`>= 2` prior `ready`/`posted` rows for `norm_payee` with 100%
         account agreement and not `auto_approve_blocked`) -> `history`, confidence 0.95.
      4. Guardrail `suggested_account_code` (`guardrail`, confidence 0.90) OR
         `lookup_merchant_pack(norm_payee)` (`merchant_pack`, confidence 0.85).
    """
    own_tx = not con.in_transaction
    if own_tx:
        con.execute("BEGIN IMMEDIATE")
    try:
        ensure_smb_schema(con)

        valid_accounts = {
            r[0] for r in con.execute("SELECT code FROM accounts").fetchall()
        }
        valid_vendors = {
            r[0] for r in con.execute("SELECT id FROM vendors").fetchall()
        }

        client_rules = [
            dict(r)
            for r in con.execute(
                """
                SELECT id, pattern, match_type, target_account_code, vendor_id,
                       auto_approve, priority, active, hit_count
                FROM rules
                WHERE active = 1
                ORDER BY priority ASC, id ASC
                """
            ).fetchall()
        ]

        active_firm_rules = sorted(
            [dict(r) for r in (firm_rules or []) if int(r.get("active", 1)) == 1],
            key=lambda r: (int(r.get("priority", 100)), int(r.get("id", 0))),
        )

        # Build client approval history snapshot: >= 2 prior ready/posted rows with 100% agreement
        history_map: Dict[str, Tuple[str, int]] = {}
        hist_rows = con.execute(
            """
            SELECT bt.norm_payee,
                   COUNT(*) AS cnt,
                   COUNT(DISTINCT tr.target_account_code) AS distinct_accts,
                   MIN(tr.target_account_code) AS acct_code
            FROM bank_txns bt
            JOIN txn_review tr ON tr.bank_txn_id = bt.id
            WHERE tr.status IN ('ready', 'posted')
              AND tr.target_account_code IS NOT NULL
              AND bt.norm_payee != ''
            GROUP BY bt.norm_payee
            HAVING COUNT(*) >= 2 AND COUNT(DISTINCT tr.target_account_code) = 1
            """
        ).fetchall()
        for hr in hist_rows:
            if hr["acct_code"] in valid_accounts:
                history_map[hr["norm_payee"]] = (hr["acct_code"], int(hr["cnt"]))

        params: List[Any] = []
        where_extra = ""
        if batch_id is not None:
            where_extra = " AND bt.batch_id = ?"
            params.append(strict_int(batch_id, "batch_id"))

        rows = con.execute(
            f"""
            SELECT bt.id AS bank_txn_id,
                   bt.raw_description,
                   bt.norm_payee,
                   bt.signed_cents,
                   ba.kind AS bank_kind
            FROM bank_txns bt
            JOIN txn_review tr ON tr.bank_txn_id = bt.id
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            WHERE tr.status = 'needs_review'
              AND tr.paired_bank_txn_id IS NULL
              {where_extra}
            ORDER BY bt.id ASC
            """,
            params,
        ).fetchall()

        now = _utc_now_iso()
        ws_template = _detect_workspace_template(con)
        de_minimis_threshold_cents = _resolve_workspace_de_minimis_threshold_cents(con)
        counts: Dict[str, int] = {
            "processed": 0,
            "auto_approved": 0,
            "client_rule": 0,
            "firm_rule": 0,
            "history": 0,
            "guardrail": 0,
            "merchant_pack": 0,
            "unmatched": 0,
            "de_minimis_flagged": 0,
            "guardrail_flagged": 0,
        }

        for row in rows:
            counts["processed"] += 1
            txn_id = row["bank_txn_id"]
            raw_desc = row["raw_description"]
            norm_payee = row["norm_payee"]
            signed_cents = int(row["signed_cents"])
            bank_kind = row["bank_kind"]

            guard = detect_guardrails(
                raw_desc,
                norm_payee,
                signed_cents,
                bank_kind=bank_kind,
                threshold_cents=de_minimis_threshold_cents,
            )
            flags_json = json.dumps(guard["flags"])
            de_minimis_int = 1 if guard["de_minimis_flag"] else 0
            if de_minimis_int:
                counts["de_minimis_flagged"] += 1
            if guard["flags"]:
                counts["guardrail_flagged"] += 1

            new_status = "needs_review"
            target_acct: Optional[str] = None
            vendor_id: Optional[int] = None
            source = "none"
            confidence: Optional[float] = None
            reason = guard["explanation"] or ""

            # Tier 2a: Client Rules
            matched_client_rule: Optional[Dict[str, Any]] = None
            for rule in client_rules:
                if (
                    rule["target_account_code"] in valid_accounts
                    and _rule_matches(rule, norm_payee, raw_desc)
                ):
                    matched_client_rule = rule
                    break

            if matched_client_rule is not None:
                target_acct = matched_client_rule["target_account_code"]
                rv = matched_client_rule.get("vendor_id")
                vendor_id = int(rv) if (rv is not None and int(rv) in valid_vendors) else None
                source = "client_rule"
                confidence = 1.0
                counts["client_rule"] += 1

                if (
                    int(matched_client_rule.get("auto_approve", 0)) == 1
                    and not guard["auto_approve_blocked"]
                    and not de_minimis_int
                ):
                    new_status = "ready"
                    counts["auto_approved"] += 1
                    reason = f"Client rule auto-approved (pattern: {matched_client_rule['pattern']})"
                elif int(matched_client_rule.get("auto_approve", 0)) == 1 and guard["auto_approve_blocked"]:
                    reason = (
                        f"Client rule matched (pattern: {matched_client_rule['pattern']}), "
                        f"but auto-approve blocked: {guard['block_reason']}"
                    )
                elif int(matched_client_rule.get("auto_approve", 0)) == 1 and de_minimis_int:
                    reason = (
                        f"Client rule matched (pattern: {matched_client_rule['pattern']}), "
                        f"but auto-approve blocked by de minimis capitalization review (Treas. Reg. § 1.263(a)-1(f))."
                    )
                else:
                    reason = f"Client rule suggestion (pattern: {matched_client_rule['pattern']})"
                    if guard["explanation"]:
                        reason = f"{reason} | {guard['explanation']}"

                con.execute(
                    "UPDATE rules SET hit_count = hit_count + 1 WHERE id = ?",
                    (matched_client_rule["id"],),
                )
            else:
                # Tier 2b: Firm Rules (scoped by canonical entity template; Schedule C rules translate cleanly)
                from .tax_tables import canonical_template_name as _canon_tpl

                matched_firm_rule: Optional[Dict[str, Any]] = None
                matched_firm_acct: Optional[str] = None
                for frule in active_firm_rules:
                    raw_acct = str(frule.get("target_account_code") or "").strip()
                    rule_tpl = _canon_tpl(str(frule.get("template") or "schedule-c-cash"))
                    if rule_tpl == ws_template:
                        eff_acct = raw_acct if raw_acct in valid_accounts else None
                    elif rule_tpl == "schedule-c-cash":
                        eff_acct = _translate_sched_c_code(raw_acct, ws_template, valid_accounts)
                    else:
                        eff_acct = None
                    if eff_acct and _rule_matches(frule, norm_payee, raw_desc):
                        matched_firm_rule = frule
                        matched_firm_acct = eff_acct
                        break

                if matched_firm_rule is not None and matched_firm_acct is not None:
                    target_acct = matched_firm_acct
                    source = "firm_rule"
                    confidence = 1.0
                    counts["firm_rule"] += 1

                    if (
                        int(matched_firm_rule.get("auto_approve", 0)) == 1
                        and not guard["auto_approve_blocked"]
                        and not de_minimis_int
                    ):
                        new_status = "ready"
                        counts["auto_approved"] += 1
                        reason = f"Firm rule auto-approved (pattern: {matched_firm_rule['pattern']})"
                    elif int(matched_firm_rule.get("auto_approve", 0)) == 1 and guard["auto_approve_blocked"]:
                        reason = (
                            f"Firm rule matched (pattern: {matched_firm_rule['pattern']}), "
                            f"but auto-approve blocked: {guard['block_reason']}"
                        )
                    elif int(matched_firm_rule.get("auto_approve", 0)) == 1 and de_minimis_int:
                        reason = (
                            f"Firm rule matched (pattern: {matched_firm_rule['pattern']}), "
                            f"but auto-approve blocked by de minimis capitalization review (Treas. Reg. § 1.263(a)-1(f))."
                        )
                    else:
                        reason = f"Firm rule suggestion (pattern: {matched_firm_rule['pattern']})"
                        if guard["explanation"]:
                            reason = f"{reason} | {guard['explanation']}"
                elif norm_payee in history_map and not guard["auto_approve_blocked"]:
                    # Tier 3: Client History (>= 2 prior ready/posted approvals with 100% agreement)
                    hist_acct, hist_cnt = history_map[norm_payee]
                    target_acct = hist_acct
                    source = "history"
                    confidence = 0.95
                    counts["history"] += 1
                    reason = f"Client history: {hist_cnt} consistent prior approvals for {norm_payee}"
                    if guard["explanation"]:
                        reason = f"{reason} | {guard['explanation']}"
                elif _translate_sched_c_code(guard["suggested_account_code"], ws_template, valid_accounts) is not None:
                    # Tier 4a: Guardrail suggested account translated to active entity template
                    target_acct = _translate_sched_c_code(guard["suggested_account_code"], ws_template, valid_accounts)
                    source = "guardrail"
                    confidence = 0.90
                    counts["guardrail"] += 1
                    reason = guard["explanation"]
                else:
                    # Tier 4b: Open US Merchant Pack resolved for active entity template
                    mp = lookup_merchant_pack(
                        norm_payee,
                        template=ws_template,
                        valid_accounts=valid_accounts,
                    )
                    mp_code = mp["account_code"] if mp is not None else None
                    if mp is not None and mp_code is not None:
                        target_acct = mp_code
                        source = "merchant_pack"
                        confidence = 0.85
                        counts["merchant_pack"] += 1
                        note_part = f" — {mp['note']}" if mp.get("note") else ""
                        reason = f"Merchant pack: {mp['merchant_name']}{note_part}"
                        if guard["explanation"]:
                            reason = f"{reason} | {guard['explanation']}"
                    else:
                        counts["unmatched"] += 1

            auto_prep_by = "auto_rule" if new_status == "ready" else ""
            auto_prep_at = now if new_status == "ready" else ""
            con.execute(
                """
                UPDATE txn_review
                SET status = ?,
                    target_account_code = ?,
                    vendor_id = COALESCE(?, vendor_id),
                    suggestion_source = ?,
                    confidence = ?,
                    reason = ?,
                    guardrail_flags_json = ?,
                    de_minimis_flag = ?,
                    prepared_by = CASE WHEN ? != '' THEN ? ELSE prepared_by END,
                    prepared_at = CASE WHEN ? != '' THEN ? ELSE prepared_at END,
                    reviewed_by = '',
                    reviewed_at = '',
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (
                    new_status,
                    target_acct,
                    vendor_id,
                    source,
                    confidence,
                    reason,
                    flags_json,
                    de_minimis_int,
                    auto_prep_by,
                    auto_prep_by,
                    auto_prep_at,
                    auto_prep_at,
                    now,
                    txn_id,
                ),
            )

        if own_tx:
            con.execute("COMMIT")
        return counts
    except Exception:
        if own_tx:
            _safe_rollback(con, True)
        raise


def pair_transfers(
    slug: str,
    *,
    window_days: int = 4,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Find unposted, unpaired `bank_txns` across distinct `bank_accounts` with equal-and-opposite
    `signed_cents` (`a.signed_cents == -b.signed_cents`, non-zero) within `±window_days`
    calendar days. Greedily pairs closest-date matches deterministically inside `BEGIN IMMEDIATE`,
    updating both `txn_review` rows and appending `review_events`.
    """
    win = strict_int(window_days, "window_days")
    if win < 0:
        raise ValueError("window_days must be >= 0")

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        rows = con.execute(
            """
            SELECT bt.id,
                   bt.bank_account_id,
                   ba.kind AS bank_kind,
                   bt.txn_date,
                   bt.signed_cents,
                   bt.raw_description,
                   bt.norm_payee,
                   tr.status,
                   tr.target_account_code,
                   tr.paired_bank_txn_id,
                   tr.suggestion_source,
                   tr.reason,
                   tr.splits_json
            FROM bank_txns bt
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            JOIN txn_review tr ON tr.bank_txn_id = bt.id
            WHERE tr.status NOT IN ('posted', 'excluded_dup', 'ready')
              AND tr.paired_bank_txn_id IS NULL
              AND (tr.splits_json IS NULL OR TRIM(tr.splits_json) IN ('', '[]'))
              AND bt.signed_cents != 0
            ORDER BY bt.txn_date ASC, bt.id ASC
            """
        ).fetchall()

        outflows: List[Dict[str, Any]] = []
        inflows: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            # Never overwrite transactions that are already ready or have non-empty splits_json
            if item.get("status") == "ready":
                continue
            raw_splits = str(item.get("splits_json") or "").strip()
            if raw_splits and raw_splits != "[]":
                continue
            item["_dt"] = datetime.date.fromisoformat(item["txn_date"])
            sig = has_transfer_signal(
                str(item.get("raw_description") or ""),
                str(item.get("norm_payee") or ""),
                int(item["signed_cents"]),
                bank_kind=str(item.get("bank_kind") or "checking"),
            ) or (str(item.get("target_account_code") or "") == "1099")
            item["_transfer_signal"] = sig
            if int(item["signed_cents"]) < 0:
                outflows.append(item)
            else:
                inflows.append(item)

        # Collect valid opposite-sign cross-account candidate pairs within window_days.
        # Require at least one leg to carry an explicit transfer/card-payment signal so
        # unrelated same-amount vendor purchases and customer deposits are never paired.
        candidates: List[Tuple[int, int, str, int, int, Dict[str, Any], Dict[str, Any]]] = []
        for out_row in outflows:
            for in_row in inflows:
                if out_row["bank_account_id"] == in_row["bank_account_id"]:
                    continue
                if int(out_row["signed_cents"]) != -int(in_row["signed_cents"]):
                    continue
                if not (out_row["_transfer_signal"] or in_row["_transfer_signal"]):
                    continue
                day_diff = abs((out_row["_dt"] - in_row["_dt"]).days)
                if day_diff <= win:
                    both_rank = 0 if (out_row["_transfer_signal"] and in_row["_transfer_signal"]) else 1
                    candidates.append(
                        (
                            both_rank,
                            day_diff,
                            min(out_row["txn_date"], in_row["txn_date"]),
                            int(out_row["id"]),
                            int(in_row["id"]),
                            out_row,
                            in_row,
                        )
                    )

        # Deterministic greedy matching: prefer dual-signal pairs, then closest date
        candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3], c[4]))

        used_ids: set[int] = set()
        paired: List[Dict[str, Any]] = []
        now = _utc_now_iso()

        for _, day_diff, _, out_id, in_id, out_row, in_row in candidates:
            if out_id in used_ids or in_id in used_ids:
                continue
            used_ids.add(out_id)
            used_ids.add(in_id)

            out_reason = f"Paired transfer (±{day_diff}d) with bank_txn #{in_id}"
            in_reason = f"Paired transfer (±{day_diff}d) with bank_txn #{out_id}"

            out_before = {
                "status": out_row["status"],
                "target_account_code": out_row["target_account_code"],
                "paired_bank_txn_id": out_row["paired_bank_txn_id"],
                "suggestion_source": out_row["suggestion_source"],
                "reason": out_row["reason"],
            }
            out_after = {
                "status": "needs_review",
                "target_account_code": None,
                "paired_bank_txn_id": in_id,
                "suggestion_source": "guardrail",
                "reason": out_reason,
            }

            in_before = {
                "status": in_row["status"],
                "target_account_code": in_row["target_account_code"],
                "paired_bank_txn_id": in_row["paired_bank_txn_id"],
                "suggestion_source": in_row["suggestion_source"],
                "reason": in_row["reason"],
            }
            in_after = {
                "status": "needs_review",
                "target_account_code": None,
                "paired_bank_txn_id": out_id,
                "suggestion_source": "guardrail",
                "reason": in_reason,
            }

            con.execute(
                """
                UPDATE txn_review
                SET status = 'needs_review',
                    target_account_code = NULL,
                    paired_bank_txn_id = ?,
                    suggestion_source = 'guardrail',
                    confidence = 0.95,
                    reason = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (in_id, out_reason, now, out_id),
            )
            con.execute(
                """
                UPDATE txn_review
                SET status = 'needs_review',
                    target_account_code = NULL,
                    paired_bank_txn_id = ?,
                    suggestion_source = 'guardrail',
                    confidence = 0.95,
                    reason = ?,
                    updated_at = ?
                WHERE bank_txn_id = ?
                """,
                (out_id, in_reason, now, in_id),
            )

            con.execute(
                """
                INSERT INTO review_events(bank_txn_id, actor, action, before_json, after_json, created_at)
                VALUES (?, 'system', 'pair_transfer', ?, ?, ?)
                """,
                (out_id, json.dumps(out_before, sort_keys=True), json.dumps(out_after, sort_keys=True), now),
            )
            con.execute(
                """
                INSERT INTO review_events(bank_txn_id, actor, action, before_json, after_json, created_at)
                VALUES (?, 'system', 'pair_transfer', ?, ?, ?)
                """,
                (in_id, json.dumps(in_before, sort_keys=True), json.dumps(in_after, sort_keys=True), now),
            )

            paired.append(
                {
                    "outflow_txn_id": out_id,
                    "inflow_txn_id": in_id,
                    "outflow_bank_account_id": int(out_row["bank_account_id"]),
                    "inflow_bank_account_id": int(in_row["bank_account_id"]),
                    "amount_cents": abs(int(out_row["signed_cents"])),
                    "days_apart": day_diff,
                    "outflow_date": out_row["txn_date"],
                    "inflow_date": in_row["txn_date"],
                }
            )

        con.execute("COMMIT")
        in_tx = False
        return {
            "paired_count": len(paired),
            "window_days": win,
            "pairs": paired,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def _check_continuity(
    prior: Optional[sqlite3.Row],
    eff_period_start: str,
    eff_period_end: str,
    opening_balance_cents: Optional[int],
) -> Tuple[str, str]:
    if prior is None:
        return ("first_statement", "First imported statement for this account.")

    prior_id = prior["id"]
    prior_end = str(prior["period_end"] or "").strip()
    prior_closing = prior["closing_cents"]

    delta_days: Optional[int] = None
    if prior_end and eff_period_start:
        try:
            d_prior = datetime.date.fromisoformat(prior_end)
            d_start = datetime.date.fromisoformat(eff_period_start)
            delta_days = (d_start - d_prior).days
        except ValueError:
            delta_days = None

    # Overlapping or re-imported date range takes precedence over opening-vs-closing balance diff
    if delta_days is not None and delta_days < 1:
        return (
            "date_overlap",
            f"Statement period ({eff_period_start}..{eff_period_end}) overlaps prior batch #{prior_id} ending {prior_end}.",
        )

    # Sequential statement: check opening balance == prior closing balance first
    if (
        prior_closing is not None
        and opening_balance_cents is not None
        and int(prior_closing) != int(opening_balance_cents)
    ):
        gap_note = ""
        if delta_days is not None and delta_days > 1:
            gap_note = f" Also detected {delta_days - 1}-day date gap after {prior_end}."
        return (
            "balance_mismatch",
            f"Opening balance ({opening_balance_cents} cents) does not match prior batch #{prior_id} closing balance ({prior_closing} cents).{gap_note}",
        )

    if delta_days is not None and delta_days > 1:
        return (
            "date_gap",
            f"Gap of {delta_days - 1} day(s) between prior batch #{prior_id} end ({prior_end}) and statement start ({eff_period_start}).",
        )

    return (
        "continuous",
        f"Continuous with prior batch #{prior_id} ending {prior_end}.",
    )


def _fetch_existing_fingerprints(con: sqlite3.Connection, fps: List[str]) -> set[str]:
    existing: set[str] = set()
    chunk_size = 400
    for i in range(0, len(fps), chunk_size):
        chunk = fps[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        rows = con.execute(
            f"SELECT fingerprint FROM bank_txns WHERE fingerprint IN ({placeholders})",
            chunk,
        ).fetchall()
        for r in rows:
            existing.add(r["fingerprint"])
    return existing


def _ingest_parsed_statement_rows(
    slug: str,
    bank_acct: Dict[str, Any],
    parsed_rows: List[Dict[str, Any]],
    raw_bytes: bytes,
    filename: str,
    *,
    mime_type: str,
    parser_version: str,
    opening_balance_cents: Optional[int] = None,
    closing_balance_cents: Optional[int] = None,
    period_start: Optional[str] = None,
    period_end: Optional[str] = None,
    effective_col_map: Optional[Dict[str, str]] = None,
    save_column_map: bool = False,
    format_meta: Optional[Dict[str, Any]] = None,
    run_transfer_pairing: bool = True,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Shared deterministic ingestion pipeline for both CSV (`import_bank_csv`) and
    digital PDF (`import_bank_pdf`) statements.

    Computes `duplicate_ordinal`, SHA-256 fingerprints, exact integer-cent tie-outs
    (`Opening + Σ == Closing` for checking/savings, `Opening - Σ == Closing` for credit cards),
    prior-statement continuity, content-addressed `source_documents`, `import_batches`,
    `bank_txns` (preserving `source_page`), waterfall suggestions, and transfer pairing.
    """
    if not parsed_rows:
        raise ValueError("Statement contains no parsed transaction rows.")

    acct_id = int(bank_acct["id"])
    kind = bank_acct["kind"]
    sign_conv = bank_acct["sign_convention"]
    fmeta = format_meta or {
        "effective_sign_convention": sign_conv,
        "detected_format": "generic",
        "preamble_lines_stripped": 0,
        "skipped_non_posted_rows": 0,
    }

    # Compute duplicate_ordinal within this statement, fingerprints, and normalized payees
    seen_in_batch: Dict[Tuple[str, int, str], int] = {}
    within_batch_repeats = 0
    enriched_rows: List[Dict[str, Any]] = []

    for r in parsed_rows:
        iso_date = r["iso_date"]
        signed_cents = strict_int(r["signed_cents"], "signed_cents")
        raw_desc = r["raw_description"]
        norm_raw = _normalize_raw_desc_for_fp(raw_desc)
        key = (iso_date, signed_cents, norm_raw)
        ordinal = seen_in_batch.get(key, 0) + 1
        seen_in_batch[key] = ordinal
        is_repeat = 1 if ordinal > 1 else 0
        if is_repeat:
            within_batch_repeats += 1
        fp = compute_txn_fingerprint(acct_id, iso_date, signed_cents, norm_raw, ordinal)
        norm_payee = normalize_payee(raw_desc)
        row_num_val = strict_int(r["row_num"], "row_num")
        src_page = r.get("source_page")
        if src_page is not None:
            src_page = strict_int(src_page, "source_page")
            if src_page < 1:
                raise ValueError(f"source_page must be >= 1, got {src_page}")
        src_row_index = r.get("source_row_index")
        if src_row_index is not None:
            src_row_index = strict_int(src_row_index, "source_row_index")
            if src_row_index < 1:
                raise ValueError(f"source_row_index must be >= 1, got {src_row_index}")
        else:
            src_row_index = row_num_val
        enriched_rows.append(
            {
                "row_num": row_num_val,
                "iso_date": iso_date,
                "raw_description": raw_desc,
                "norm_payee": norm_payee,
                "signed_cents": signed_cents,
                "duplicate_ordinal": ordinal,
                "within_batch_repeat": is_repeat,
                "fingerprint": fp,
                "source_page": src_page,
                "source_row_index": src_row_index,
            }
        )

    eff_period_start = period_start if period_start is not None else min(r["iso_date"] for r in enriched_rows)
    eff_period_end = period_end if period_end is not None else max(r["iso_date"] for r in enriched_rows)

    # Exact integer-cent tie-out computed over ALL rows in the statement
    total_signed_cents = sum(r["signed_cents"] for r in enriched_rows)
    computed_closing_cents: Optional[int] = None
    variance_cents = 0
    reconciled_tie_out = 0
    if opening_balance_cents is not None and closing_balance_cents is not None:
        if kind == "credit_card":
            computed_closing_cents = opening_balance_cents - total_signed_cents
        else:
            computed_closing_cents = opening_balance_cents + total_signed_cents
        variance_cents = closing_balance_cents - computed_closing_cents
        reconciled_tie_out = 1 if variance_cents == 0 else 0

    # Store source file content-addressed on disk & in source_documents
    doc = store_source_document(
        slug,
        bytes(raw_bytes),
        filename,
        mime_type=mime_type,
        data_dir=data_dir,
    )

    # Load firm-wide active rules from firm.sqlite
    fcon = open_firm_db(_firm_db_for(data_dir))
    try:
        firm_rules = [
            dict(r)
            for r in fcon.execute(
                """
                SELECT id, pattern, match_type, target_account_code,
                       COALESCE(template, 'schedule-c-cash') AS template,
                       vendor_name, auto_approve, priority, active, hit_count
                FROM firm_rules
                WHERE active = 1
                ORDER BY priority ASC, id ASC
                """
            ).fetchall()
        ]
    finally:
        fcon.close()

    now = _utc_now_iso()
    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        if save_column_map and effective_col_map and fmeta.get("detected_format") != "wells_fargo":
            con.execute(
                "UPDATE bank_accounts SET column_map_json = ? WHERE id = ?",
                (json.dumps(effective_col_map, sort_keys=True), acct_id),
            )

        prior_batch = con.execute(
            """
            SELECT id, period_start, period_end, opening_cents, closing_cents
            FROM import_batches
            WHERE bank_account_id = ?
            ORDER BY period_end DESC, id DESC
            LIMIT 1
            """,
            (acct_id,),
        ).fetchone()
        continuity_status, continuity_note = _check_continuity(
            prior_batch,
            eff_period_start,
            eff_period_end,
            opening_balance_cents,
        )

        existing_fps = _fetch_existing_fingerprints(
            con, [r["fingerprint"] for r in enriched_rows]
        )

        cur = con.execute(
            """
            INSERT INTO import_batches(
                bank_account_id, source_document_id, period_start, period_end,
                opening_cents, closing_cents, computed_closing_cents, variance_cents,
                reconciled_tie_out, continuity_status, continuity_note,
                parser_version, row_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                acct_id,
                doc["id"],
                eff_period_start,
                eff_period_end,
                opening_balance_cents,
                closing_balance_cents,
                computed_closing_cents,
                variance_cents,
                reconciled_tie_out,
                continuity_status,
                continuity_note,
                parser_version,
                len(enriched_rows),
                now,
            ),
        )
        batch_id = int(cur.lastrowid)

        rows_inserted = 0
        cross_batch_duplicates_skipped = 0

        for r in enriched_rows:
            if r["fingerprint"] in existing_fps:
                cross_batch_duplicates_skipped += 1
                continue
            tx_cur = con.execute(
                """
                INSERT INTO bank_txns(
                    batch_id, bank_account_id, row_num, txn_date, raw_description,
                    norm_payee, signed_cents, duplicate_ordinal, within_batch_repeat,
                    fingerprint, source_page, source_row_index, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    acct_id,
                    r["row_num"],
                    r["iso_date"],
                    r["raw_description"],
                    r["norm_payee"],
                    r["signed_cents"],
                    r["duplicate_ordinal"],
                    r["within_batch_repeat"],
                    r["fingerprint"],
                    r["source_page"],
                    r["source_row_index"],
                    now,
                ),
            )
            bank_txn_id = int(tx_cur.lastrowid)
            con.execute(
                """
                INSERT INTO txn_review(
                    bank_txn_id, status, suggestion_source, updated_at
                ) VALUES (?, 'needs_review', 'none', ?)
                """,
                (bank_txn_id, now),
            )
            existing_fps.add(r["fingerprint"])
            rows_inserted += 1

        waterfall_counts = apply_waterfall_suggestions(
            con,
            firm_rules=firm_rules,
            batch_id=batch_id,
        )

        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    pairing_result: Optional[Dict[str, Any]] = None
    if run_transfer_pairing:
        pairing_result = pair_transfers(slug, data_dir=data_dir)

    personal_card_warning: Optional[Dict[str, Any]] = (
        evaluate_personal_card_batch(enriched_rows) if kind == "credit_card" else None
    )

    return {
        "batch_id": batch_id,
        "bank_account_id": acct_id,
        "account_code": bank_acct["account_code"],
        "bank_kind": kind,
        "sign_convention": sign_conv,
        "effective_sign_convention": fmeta["effective_sign_convention"],
        "detected_format": fmeta["detected_format"],
        "preamble_lines_stripped": fmeta["preamble_lines_stripped"],
        "skipped_non_posted_rows": fmeta["skipped_non_posted_rows"],
        "source_document": doc,
        "period_start": eff_period_start,
        "period_end": eff_period_end,
        "column_map": effective_col_map or {},
        "rows_in_csv": len(enriched_rows),
        "rows_in_statement": len(enriched_rows),
        "rows_inserted": rows_inserted,
        "within_batch_repeats": within_batch_repeats,
        "cross_batch_duplicates_skipped": cross_batch_duplicates_skipped,
        "total_signed_cents": total_signed_cents,
        "opening_balance_cents": opening_balance_cents,
        "closing_balance_cents": closing_balance_cents,
        "computed_closing_cents": computed_closing_cents,
        "variance_cents": variance_cents,
        "reconciled_tie_out": bool(reconciled_tie_out),
        "continuity_status": continuity_status,
        "continuity_note": continuity_note,
        "parser_version": parser_version,
        "waterfall": waterfall_counts,
        "transfer_pairing": pairing_result,
        "personal_card_warning": personal_card_warning,
        "created_at": now,
    }


def import_bank_csv(
    slug: str,
    bank_account_id: int,
    csv_bytes: bytes,
    filename: str = "statement.csv",
    *,
    opening_balance_cents: Optional[int] = None,
    closing_balance_cents: Optional[int] = None,
    period_start: Optional[str] = None,
    period_end: Optional[str] = None,
    column_map: Optional[Dict[str, str]] = None,
    csv_preset: str = "auto",
    save_column_map: bool = True,
    run_transfer_pairing: bool = True,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Import a bank or credit-card statement CSV into a client workspace with:
      - Strict zero-float parsing before any DB mutation
      - Content-addressed source file storage (`source_documents`)
      - Exact integer-cent tie-out over ALL CSV rows (asset vs. credit-card liability)
      - Prior-statement date & balance continuity detection
      - Within-batch repeat tracking (`duplicate_ordinal`, `within_batch_repeat`) vs.
        cross-batch duplicate fingerprint skipping
      - Deterministic guardrail / rule / history / merchant-pack waterfall
      - Optional cross-account transfer pairing (`±4` days)
    """
    acct_id = strict_int(bank_account_id, "bank_account_id")
    if (opening_balance_cents is None) != (closing_balance_cents is None):
        raise ValueError("Provide both opening_balance_cents and closing_balance_cents together.")
    if opening_balance_cents is not None:
        if isinstance(opening_balance_cents, bool) or not isinstance(opening_balance_cents, int):
            raise ValueError("opening_balance_cents must be an integer (exact cents).")
        if isinstance(closing_balance_cents, bool) or not isinstance(closing_balance_cents, int):
            raise ValueError("closing_balance_cents must be an integer (exact cents).")

    p_start = validate_iso_date(period_start, "period_start") if period_start is not None else None
    p_end = validate_iso_date(period_end, "period_end") if period_end is not None else None
    if p_start is not None and p_end is not None and p_start > p_end:
        raise ValueError(f"period_start ({p_start}) cannot be after period_end ({p_end}).")

    csv_text = _decode_csv_bytes(csv_bytes)

    # Read bank account metadata first (strictly before any DB mutation or file storage)
    ro_con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(ro_con):
            raise ValueError(f"Workspace '{slug}' does not have SMB sidecar schema initialized.")
        bank_row = ro_con.execute(
            """
            SELECT id, account_code, institution, last4, kind, sign_convention, column_map_json
            FROM bank_accounts
            WHERE id = ?
            """,
            (acct_id,),
        ).fetchone()
        if bank_row is None:
            raise ValueError(f"Bank account #{acct_id} not found in workspace '{slug}'.")
        bank_acct = dict(bank_row)
    finally:
        ro_con.close()

    sign_conv = bank_acct["sign_convention"]

    # Strict parse & validation BEFORE storing source file or mutating DB
    parsed_rows, effective_col_map, format_meta = _parse_csv_rows(
        csv_text,
        sign_conv,
        column_map,
        bank_acct["column_map_json"] or "",
        csv_preset=csv_preset,
    )

    return _ingest_parsed_statement_rows(
        slug,
        bank_acct,
        parsed_rows,
        csv_bytes,
        filename,
        mime_type="text/csv",
        parser_version=PARSER_VERSION,
        opening_balance_cents=opening_balance_cents,
        closing_balance_cents=closing_balance_cents,
        period_start=p_start,
        period_end=p_end,
        effective_col_map=effective_col_map,
        save_column_map=save_column_map,
        format_meta=format_meta,
        run_transfer_pairing=run_transfer_pairing,
        data_dir=data_dir,
    )


def import_bank_feed_json(
    slug: str,
    bank_account_id: int,
    transactions: Sequence[Dict[str, Any]],
    *,
    source_name: str = "agent_feed.json",
    opening_balance_cents: Optional[int] = None,
    closing_balance_cents: Optional[int] = None,
    period_start: Optional[str] = None,
    period_end: Optional[str] = None,
    run_transfer_pairing: bool = True,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Import a structured JSON bank/credit-card transaction feed into a client workspace with:
      - Strict zero-float, zero-bool monetary validation before any DB mutation
      - Canonical UTF-8 JSON content-addressed source storage (`source_documents`)
      - Exact integer-cent tie-out over ALL feed rows (asset vs. credit-card liability)
      - Prior-statement date & balance continuity detection
      - Within-batch repeat tracking (`duplicate_ordinal`, `within_batch_repeat`) vs.
        cross-batch duplicate fingerprint skipping
      - Deterministic guardrail / rule / history / merchant-pack waterfall
      - Optional cross-account transfer pairing (`±4` days)
    """
    acct_id = strict_int(bank_account_id, "bank_account_id")
    if not isinstance(source_name, str) or not source_name.strip():
        raise ValueError("source_name must be a non-empty string.")
    clean_source_name = source_name.strip()

    if opening_balance_cents is not None and (
        isinstance(opening_balance_cents, bool) or not isinstance(opening_balance_cents, int)
    ):
        raise ValueError("opening_balance_cents must be an integer (exact cents).")
    if closing_balance_cents is not None and (
        isinstance(closing_balance_cents, bool) or not isinstance(closing_balance_cents, int)
    ):
        raise ValueError("closing_balance_cents must be an integer (exact cents).")
    if (opening_balance_cents is None) != (closing_balance_cents is None):
        raise ValueError("Provide both opening_balance_cents and closing_balance_cents together.")

    p_start = validate_iso_date(period_start, "period_start") if period_start is not None else None
    p_end = validate_iso_date(period_end, "period_end") if period_end is not None else None
    if p_start is not None and p_end is not None and p_start > p_end:
        raise ValueError(f"period_start ({p_start}) cannot be after period_end ({p_end}).")

    if isinstance(transactions, (str, bytes, bytearray)) or not isinstance(transactions, Sequence):
        raise ValueError("transactions must be a non-empty sequence of dicts.")
    if len(transactions) == 0:
        raise ValueError("transactions must be a non-empty sequence of dicts.")
    for idx, item in enumerate(transactions, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Row {idx}: transaction must be a dict (got {type(item).__name__}).")

    # Read bank account metadata first (strictly before any DB mutation or file storage)
    ro_con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(ro_con):
            raise ValueError(f"Workspace '{slug}' does not have SMB sidecar schema initialized.")
        bank_row = ro_con.execute(
            """
            SELECT id, account_code, institution, last4, kind, sign_convention, column_map_json
            FROM bank_accounts
            WHERE id = ?
            """,
            (acct_id,),
        ).fetchone()
        if bank_row is None:
            raise ValueError(f"Bank account #{acct_id} not found in workspace '{slug}'.")
        bank_acct = dict(bank_row)
    finally:
        ro_con.close()

    sign_conv = bank_acct["sign_convention"]
    parsed_rows: List[Dict[str, Any]] = []
    normalized_payload: List[Dict[str, Any]] = []

    for row_num, row in enumerate(transactions, start=1):
        raw_date = row.get("iso_date") or row.get("date") or row.get("txn_date")
        iso_date = validate_iso_date(raw_date, f"row {row_num} date")

        raw_desc = row.get("raw_description") or row.get("description")
        if not isinstance(raw_desc, str) or not raw_desc.strip():
            raise ValueError(
                f"Row {row_num}: raw_description/description must be a non-empty string."
            )
        clean_desc = raw_desc.strip()

        if "signed_cents" in row and row["signed_cents"] is not None:
            raw_sc = row["signed_cents"]
            if isinstance(raw_sc, bool) or not isinstance(raw_sc, int):
                raise ValueError(
                    f"Row {row_num}: signed_cents must be an exact integer (got {type(raw_sc).__name__})."
                )
            signed_cents = raw_sc
        elif "amount_cents" in row and row["amount_cents"] is not None:
            raw_ac = row["amount_cents"]
            if isinstance(raw_ac, bool) or not isinstance(raw_ac, int):
                raise ValueError(
                    f"Row {row_num}: amount_cents must be an exact integer (got {type(raw_ac).__name__})."
                )
            signed_cents = -raw_ac if sign_conv == "positive_outflow" else raw_ac
        elif "amount" in row and row["amount"] is not None:
            raw_amt = row["amount"]
            if isinstance(raw_amt, (bool, float)):
                raise ValueError(
                    f"Row {row_num}: amount must be a decimal string or Decimal, not "
                    f"{type(raw_amt).__name__} (exact math required)."
                )
            if isinstance(raw_amt, Decimal):
                dec_amt = raw_amt
            elif isinstance(raw_amt, str):
                cleaned = raw_amt.replace("$", "").replace(",", "").strip()
                if not cleaned:
                    raise ValueError(f"Row {row_num}: amount string is empty.")
                try:
                    dec_amt = Decimal(cleaned)
                except InvalidOperation as exc:
                    raise ValueError(f"Row {row_num}: invalid decimal amount {raw_amt!r}.") from exc
            else:
                raise ValueError(
                    f"Row {row_num}: amount must be a decimal string or Decimal "
                    f"(got {type(raw_amt).__name__})."
                )
            if not dec_amt.is_finite():
                raise ValueError(f"Row {row_num}: non-finite decimal amount {raw_amt!r}.")
            amt_cents = int((dec_amt * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            signed_cents = -amt_cents if sign_conv == "positive_outflow" else amt_cents
        else:
            raise ValueError(
                f"Row {row_num}: missing monetary amount (provide 'signed_cents', 'amount_cents', or 'amount')."
            )

        feed_row_dict: Dict[str, Any] = {
            "row_num": row_num,
            "source_row_index": row.get("source_row_index", row_num),
            "iso_date": iso_date,
            "raw_description": clean_desc,
            "signed_cents": signed_cents,
        }
        if row.get("source_page") is not None:
            feed_row_dict["source_page"] = row["source_page"]
        parsed_rows.append(feed_row_dict)
        normalized_payload.append(
            {
                "row_num": row_num,
                "iso_date": iso_date,
                "raw_description": clean_desc,
                "signed_cents": signed_cents,
            }
        )

    raw_bytes = json.dumps(
        {"source_name": clean_source_name, "transactions": normalized_payload},
        sort_keys=True,
        indent=2,
    ).encode("utf-8")

    return _ingest_parsed_statement_rows(
        slug,
        bank_acct,
        parsed_rows,
        raw_bytes,
        clean_source_name,
        mime_type="application/json",
        parser_version=JSON_FEED_PARSER_VERSION,
        opening_balance_cents=opening_balance_cents,
        closing_balance_cents=closing_balance_cents,
        period_start=p_start,
        period_end=p_end,
        effective_col_map=None,
        save_column_map=False,
        format_meta={
            "effective_sign_convention": sign_conv,
            "detected_format": "json_feed",
            "preamble_lines_stripped": 0,
            "skipped_non_posted_rows": 0,
        },
        run_transfer_pairing=run_transfer_pairing,
        data_dir=data_dir,
    )


def list_import_batches(
    slug: str,
    bank_account_id: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List imported statement batches for a workspace (strictly read-only)."""
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return []
        params: List[Any] = []
        where_sql = ""
        if bank_account_id is not None:
            where_sql = "WHERE ib.bank_account_id = ?"
            params.append(strict_int(bank_account_id, "bank_account_id"))

        rows = con.execute(
            f"""
            SELECT ib.id,
                   ib.bank_account_id,
                   ba.account_code,
                   ba.institution,
                   ba.last4,
                   ba.kind AS bank_kind,
                   ba.sign_convention,
                   ib.source_document_id,
                   sd.filename,
                   sd.sha256,
                   ib.period_start,
                   ib.period_end,
                   ib.opening_cents,
                   ib.closing_cents,
                   ib.computed_closing_cents,
                   ib.variance_cents,
                   ib.reconciled_tie_out,
                   ib.continuity_status,
                   ib.continuity_note,
                   ib.parser_version,
                   ib.row_count,
                   (SELECT COUNT(*) FROM bank_txns bt WHERE bt.batch_id = ib.id) AS inserted_txn_count,
                   ib.created_at
            FROM import_batches ib
            JOIN bank_accounts ba ON ba.id = ib.bank_account_id
            JOIN source_documents sd ON sd.id = ib.source_document_id
            {where_sql}
            ORDER BY ib.period_start ASC, ib.id ASC
            """,
            params,
        ).fetchall()

        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["reconciled_tie_out"] = bool(item["reconciled_tie_out"])
            out.append(item)
        return out
    finally:
        con.close()
