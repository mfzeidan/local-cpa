"""
LocalCPA Zero-Trust Bank Statement CSV Tie-Out & AU-C 240 Journal Entry Anomaly Testing (`intake.py`).
- Pure Python stdlib (zero external dependencies, exact Decimal math)
- Imports leaf primitives from `local_cpa.primitives` (zero circular imports)
- Operates on in-memory CSV text or read-only LocalCPA ledgers (zero arbitrary file reads)
- Produces deterministic math tie-outs and human-review exception queues:
    1. audit_bank_csv     — Bank CSV parser + opening/closing tie-out + duplicate & anomaly flags
    2. audit_gl_anomalies — AU-C 240 Journal Entry Testing (unbalanced, weekend entry/posting dates,
                            round-dollar, duplicates, parse errors, and per-entry Benford's Law)
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import io
import math
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .ledger import open_ledger_ro
from .primitives import D, fmt_money, r2, strict_int

# Benford's Law expected first-digit probabilities: P(d) = log10(1 + 1/d)
BENFORD_EXPECTED = {d: math.log10(1.0 + 1.0 / d) for d in range(1, 10)}

# Strict US/ISO monetary number pattern (rejects European decimals like "1.234,56" and malformed grouping like "1,2000")
_STRICT_MONEY_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$|^[+-]?\.\d+$")


_TIME_SUFFIX_RE = re.compile(
    r"^(?P<date>\S+?)[T\s]+(?:\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s*(?:AM|PM|am|pm|UTC|EST|CST|MST|PST|EDT|CDT|MDT|PDT))?(?:Z|[+-]\d{2}:?\d{2})?)$"
)


def _parse_any_date(raw: str) -> Optional[datetime.date]:
    s = (raw or "").strip()
    if not s:
        return None
    candidates = [s]
    m_ts = _TIME_SUFFIX_RE.match(s)
    if m_ts:
        candidates.append(m_ts.group("date").rstrip(","))
    for cand in candidates:
        for fmt in (
            "%Y-%m-%d",
            "%m/%d/%Y",
            "%m/%d/%y",
            "%Y/%m/%d",
            "%m-%d-%Y",
            "%m-%d-%y",
            "%b %d, %Y",
            "%B %d, %Y",
            "%d-%b-%Y",
        ):
            try:
                return datetime.datetime.strptime(cand, fmt).date()
            except ValueError:
                continue
    return None


def _parse_timestamp_date(raw: str) -> Optional[datetime.date]:
    """Extract calendar date from an ISO-8601 / SQLite timestamp string (e.g., '2026-07-04 14:22:01')."""
    s = (raw or "").strip()
    if not s:
        return None
    if len(s) >= 10:
        d = _parse_any_date(s[:10])
        if d is not None:
            return d
    return _parse_any_date(s)


def _parse_money_cell(raw: str, *, allow_blank: bool = False) -> Tuple[Optional[Decimal], str]:
    """
    Parse a single CSV currency cell strictly.
    Returns (Decimal | None, status) where status is 'ok', 'blank', or 'error'.
    Rejects European decimals ('1.234,56'), bad comma grouping ('1,2000'), and NaN/Infinity.
    """
    s = (raw or "").strip()
    if not s:
        return (Decimal("0.00"), "blank") if allow_blank else (None, "blank")

    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()

    # Strip a single currency symbol prefix (handling -$100 or $-100)
    if s.startswith("-$") or s.startswith("$-"):
        neg = not neg
        s = s[2:].strip()
    elif s.startswith("+$") or s.startswith("$+"):
        s = s[2:].strip()
    elif s.startswith("$"):
        s = s[1:].strip()

    if not _STRICT_MONEY_RE.fullmatch(s):
        return (None, "error")

    cleaned = s.replace(",", "")
    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        return (None, "error")
    if not d.is_finite():
        return (None, "error")
    val = r2(d)
    return (-val if neg else val), "ok"


def _find_col(
    headers: List[str],
    candidates: Tuple[str, ...],
    *,
    exclude: Tuple[str, ...] = (),
    exclude_substrings: Tuple[str, ...] = (),
) -> Optional[str]:
    excl = {e.strip().lower() for e in exclude if e}
    norm: List[Tuple[str, str]] = []
    for h in headers:
        if h is None:
            continue
        hl = h.strip().lower()
        if hl in excl:
            continue
        if any(sub in hl for sub in exclude_substrings):
            continue
        norm.append((hl, h))

    # Pass 1: exact normalized header match
    norm_map = {hl: orig for hl, orig in norm}
    for c in candidates:
        if c in norm_map:
            return norm_map[c]
    # Pass 2: substring match
    for c in candidates:
        for hl, orig in norm:
            if c in hl:
                return orig
    return None


def audit_bank_csv(
    csv_text: str,
    opening_balance: Optional[Any] = None,
    closing_balance: Optional[Any] = None,
    large_round_threshold: Any = 1000,
    max_exceptions: int = 200,
    known_fingerprints: Optional[Iterable[str]] = None,
    csv_preset: str = "auto",
    kind: str = "checking",
) -> Dict[str, Any]:
    """
    Parse a bank or credit-card CSV with zero-trust Decimal math tie-outs and build a human-review exception queue.
    Auto-detects Date, Description/Payee, and either separate Debit/Credit columns (checked first so
    'Debit Amount'/'Credit Amount' are never misread as a single signed Amount) or a single signed Amount column.
    Separates within-statement repeat charges (`duplicate_ordinal` > 1, advisory when `opening + Σ == closing`
    or `opening - Σ == closing` for `kind='credit_card'` ties out to $0.00) from cross-batch duplicates
    (`cross_batch_duplicate` against `known_fingerprints`, blocking).
    """
    if not csv_text or not csv_text.strip():
        raise ValueError("csv_text is empty")
    if (opening_balance is None) != (closing_balance is None):
        raise ValueError("Provide both opening_balance and closing_balance together to perform a balance tie-out.")
    max_exc = strict_int(max_exceptions, "max_exceptions")
    if max_exc < 1:
        raise ValueError("max_exceptions must be >= 1")
    kind_clean = str(kind or "checking").strip().lower()
    if kind_clean not in ("checking", "savings", "credit_card"):
        raise ValueError(f"Invalid kind {kind!r}. Choose from: 'checking', 'savings', 'credit_card'.")

    from .csv_formats import enrich_and_filter_row, preprocess_bank_csv, resolve_type_indicator_sign

    clean_csv = csv_text.lstrip("\ufeff").strip()
    prep = preprocess_bank_csv(clean_csv, preset=csv_preset, account_sign_convention="positive_inflow")
    detected_format = prep["detected_format"]
    eff_sign = prep["effective_sign_convention"]
    row_offset = int(prep.get("header_row_offset", 0))

    reader = csv.DictReader(io.StringIO(prep["csv_text"]))
    headers = [h for h in (reader.fieldnames or []) if h is not None]
    headers_lower_map = {h.strip().lower(): h for h in headers if h is not None}

    date_col = _find_col(
        headers,
        ("date", "post date", "posted date", "posting date", "transaction date", "trans date", "created (utc)", "available on (utc)"),
    )
    desc_col = _find_col(
        headers,
        ("description", "transaction description", "memo", "payee", "merchant", "name", "bank description", "details"),
    )
    # Detect separate debit/credit columns FIRST so "Debit Amount" / "Credit Amount" never collide with "Amount"
    dr_col = _find_col(headers, ("debit amount", "debit", "withdrawal amount", "withdrawal", "outflow", "charge"))
    cr_col = _find_col(
        headers,
        ("credit amount", "credit", "deposit amount", "deposit", "inflow"),
        exclude=(dr_col,) if dr_col else (),
    )
    use_split_cols = bool(dr_col and cr_col and dr_col != cr_col)
    prefer_net = detected_format in ("stripe", "paypal", "stripe_paypal") or ("net" in headers_lower_map and "fee" in headers_lower_map)
    amt_candidates = (
        ("net", "net amount", "amount", "transaction amount", "value")
        if prefer_net
        else ("amount", "transaction amount", "net amount", "net", "value")
    )
    amt_col = None
    if not use_split_cols:
        amt_col = _find_col(
            headers,
            amt_candidates,
            exclude_substrings=("debit", "credit", "withdrawal", "deposit", "outflow", "inflow", "charge"),
        )

    if not date_col or (not use_split_cols and not amt_col and not (dr_col or cr_col)):
        raise ValueError(
            f"Could not detect required columns (need Date + Amount OR Debit/Credit). Found headers: {headers}"
        )

    known_fp_set = {str(fp).strip() for fp in (known_fingerprints or ()) if str(fp).strip()}
    round_thresh = r2(D(large_round_threshold))
    total_deposits = Decimal("0.00")
    total_withdrawals = Decimal("0.00")
    rows_parsed = 0
    exceptions: List[Dict[str, Any]] = []
    seen_sigs: Dict[Tuple[str, str, str], int] = {}
    sig_counts: Dict[Tuple[str, str, str], int] = {}
    transactions: List[Dict[str, Any]] = []

    for rel_row_num, row in enumerate(reader, start=2):
        row_num = rel_row_num + row_offset
        # Skip completely empty trailing rows
        if not any((v or "").strip() for k, v in row.items() if k is not None):
            continue

        raw_desc_in = (row.get(desc_col) or "").strip() if desc_col else ""
        should_skip, desc = enrich_and_filter_row(
            row,
            detected_format=detected_format,
            raw_desc=raw_desc_in,
            headers_lower_map=headers_lower_map,
        )
        if should_skip:
            continue

        raw_date = (row.get(date_col) or "").strip()
        parsed_dt = _parse_any_date(raw_date)

        if use_split_cols or not amt_col:
            dr_raw = row.get(dr_col) or "" if dr_col else ""
            cr_raw = row.get(cr_col) or "" if cr_col else ""
            dr_val, dr_st = _parse_money_cell(dr_raw, allow_blank=True)
            cr_val, cr_st = _parse_money_cell(cr_raw, allow_blank=True)
            if dr_st == "error" or cr_st == "error":
                exceptions.append({
                    "row": row_num,
                    "type": "parse_error",
                    "detail": f"Invalid debit/credit cell: debit={dr_raw!r}, credit={cr_raw!r}",
                })
                continue
            if dr_st == "blank" and cr_st == "blank":
                exceptions.append({
                    "row": row_num,
                    "type": "blank_amount",
                    "detail": "Both debit and credit cells are blank.",
                })
                continue
            assert dr_val is not None and cr_val is not None
            if dr_val != Decimal("0.00") and cr_val != Decimal("0.00"):
                exceptions.append({
                    "row": row_num,
                    "type": "both_debit_and_credit",
                    "detail": f"Row has non-zero values in both debit ({fmt_money(dr_val)}) and credit ({fmt_money(cr_val)}).",
                })
            amt = r2(abs(cr_val) - abs(dr_val))
        else:
            raw_amt = row.get(amt_col) or ""
            amt, amt_st = _parse_money_cell(raw_amt, allow_blank=False)
            if amt_st == "blank":
                exceptions.append({
                    "row": row_num,
                    "type": "blank_amount",
                    "detail": f"Blank amount cell in column '{amt_col}'.",
                })
                continue
            if amt is None or amt_st == "error":
                exceptions.append({
                    "row": row_num,
                    "type": "parse_error",
                    "detail": f"Invalid amount: {raw_amt!r}",
                })
                continue
            raw_cents = int((amt * Decimal("100")).to_integral_exact())
            type_signed = resolve_type_indicator_sign(raw_cents, row, headers_lower_map)
            if type_signed is not None:
                amt = r2(Decimal(type_signed) / Decimal("100"))
            elif eff_sign == "positive_outflow":
                amt = -amt

        if parsed_dt is None:
            exceptions.append({
                "row": row_num,
                "type": "invalid_date",
                "detail": f"Unparseable date: {raw_date!r}",
                "amount": float(amt),
            })

        rows_parsed += 1
        if amt >= 0:
            total_deposits += amt
        else:
            total_withdrawals += abs(amt)

        iso_dt = parsed_dt.isoformat() if parsed_dt else raw_date
        norm_desc = " ".join(desc.lower().split())
        sig = (iso_dt, str(amt), norm_desc)
        dup_ordinal = sig_counts.get(sig, 0) + 1
        sig_counts[sig] = dup_ordinal
        amt_cents = int((amt * Decimal("100")).to_integral_exact())
        fp = hashlib.sha256(f"{iso_dt}|{amt_cents}|{norm_desc}|{dup_ordinal}".encode("utf-8")).hexdigest()

        if fp in known_fp_set:
            exceptions.append({
                "row": row_num,
                "type": "cross_batch_duplicate",
                "duplicate_ordinal": dup_ordinal,
                "fingerprint": fp,
                "detail": f"Matches previously imported transaction fingerprint: {iso_dt} {fmt_money(amt)} '{desc[:50]}'",
            })
        elif sig in seen_sigs:
            exceptions.append({
                "row": row_num,
                "type": "possible_duplicate",
                "duplicate_ordinal": dup_ordinal,
                "within_statement_repeat": True,
                "fingerprint": fp,
                "detail": f"Matches row {seen_sigs[sig]} (ordinal #{dup_ordinal}): {iso_dt} {fmt_money(amt)} '{desc[:50]}'",
            })
        else:
            seen_sigs[sig] = row_num

        abs_amt = abs(amt)
        if abs_amt >= round_thresh and (abs_amt % Decimal("1000.00") == Decimal("0.00")):
            exceptions.append({
                "row": row_num,
                "type": "large_round_dollar",
                "detail": f"Round-thousand transaction {fmt_money(amt)} on {iso_dt}: '{desc[:50]}'",
            })

        transactions.append({
            "row": row_num,
            "date": iso_dt,
            "description": desc,
            "amount": float(amt),
            "duplicate_ordinal": dup_ordinal,
            "fingerprint": fp,
        })

    net_change = r2(total_deposits - total_withdrawals)
    tie_out: Dict[str, Any] = {"checked": False, "reconciled": False}
    if opening_balance is not None and closing_balance is not None:
        ob = r2(D(opening_balance))
        cb = r2(D(closing_balance))
        if kind_clean == "credit_card":
            computed_cb = r2(ob - net_change)
        else:
            computed_cb = r2(ob + net_change)
        variance = r2(cb - computed_cb)
        reconciled = variance == Decimal("0.00")
        tie_out = {
            "checked": True,
            "opening_balance": float(ob),
            "computed_closing_balance": float(computed_cb),
            "stated_closing_balance": float(cb),
            "variance": float(variance),
            "reconciled": reconciled,
        }
        if not reconciled:
            exceptions.insert(0, {
                "row": 0,
                "type": "balance_tie_out_mismatch",
                "detail": (
                    f"Statement does NOT tie out! Computed {fmt_money(computed_cb)} vs "
                    f"stated {fmt_money(cb)} (variance {fmt_money(variance)})."
                ),
            })

    blocking_types = {
        "parse_error",
        "blank_amount",
        "invalid_date",
        "cross_batch_duplicate",
        "both_debit_and_credit",
        "balance_tie_out_mismatch",
    }
    if not (tie_out["checked"] and tie_out["reconciled"]):
        blocking_types.add("possible_duplicate")
    blockers: List[str] = []
    if rows_parsed == 0:
        blockers.append("No valid transaction rows parsed.")
    if not tie_out["checked"]:
        blockers.append("Opening and closing balances were not supplied; statement tie-out has not been verified.")
    elif not tie_out["reconciled"]:
        blockers.append(
            "Opening - net cash change does not equal closing balance."
            if kind_clean == "credit_card"
            else "Opening + net cash change does not equal closing balance."
        )
    found_blocking = sorted({e["type"] for e in exceptions if e["type"] in blocking_types})
    if found_blocking:
        blockers.append(f"Blocking exceptions require review: {', '.join(found_blocking)}.")

    ready = (rows_parsed > 0) and tie_out["checked"] and tie_out["reconciled"] and not found_blocking

    return {
        "standard": "AU-C 500 Zero-Trust Bank Statement Intake",
        "kind": kind_clean,
        "amount_mode": "split_debit_credit" if (use_split_cols or not amt_col) else "single_signed_amount",
        "detected_columns": {
            "date": date_col,
            "description": desc_col,
            "amount": amt_col,
            "debit": dr_col if (use_split_cols or not amt_col) else None,
            "credit": cr_col if (use_split_cols or not amt_col) else None,
        },
        "rows_parsed": rows_parsed,
        "total_deposits": float(r2(total_deposits)),
        "total_withdrawals": float(r2(total_withdrawals)),
        "net_cash_change": float(net_change),
        "tie_out": tie_out,
        "exception_count": len(exceptions),
        "exceptions_truncated": len(exceptions) > max_exc,
        "exceptions": exceptions[:max_exc],
        "ready_for_draft_posting": ready,
        "readiness_blockers": blockers,
        "sample_transactions": transactions[:10],
    }


def _benford_check(amounts: List[Decimal], *, basis: str = "one_entry_total_per_entry_id") -> Dict[str, Any]:
    digits: List[int] = []
    for a in amounts:
        s = str(abs(a)).lstrip("0").lstrip(".").lstrip("0")
        if s and s[0] in "123456789":
            digits.append(int(s[0]))
    n = len(digits)
    if n < 30:
        return {
            "tested": False,
            "basis": basis,
            "n": n,
            "note": "Need at least 30 non-zero journal entry totals for Benford's Law chi-square test.",
        }
    counts = Counter(digits)
    chi2 = 0.0
    dist = {}
    for d in range(1, 10):
        obs = counts.get(d, 0)
        exp = BENFORD_EXPECTED[d] * n
        chi2 += ((obs - exp) ** 2) / exp
        dist[str(d)] = {"observed_pct": round(100.0 * obs / n, 2), "expected_pct": round(100.0 * BENFORD_EXPECTED[d], 2)}
    return {
        "tested": True,
        "basis": basis,
        "n": n,
        "chi_square": round(chi2, 2),
        "critical_value_p05_df8": 15.51,
        "significant_deviation": chi2 > 15.51,
        "distribution": dist,
    }


def audit_gl_anomalies(
    db_path: Optional[Path] = None,
    csv_text: Optional[str] = None,
    round_dollar_threshold: Any = 1000,
    max_exceptions: int = 200,
) -> Dict[str, Any]:
    """
    AICPA AU-C 240 Journal Entry Testing (JET): scans either a read-only LocalCPA SQLite ledger
    or raw GL CSV text for:
      - Unbalanced journal entries
      - Weekend effective dates AND weekend posting timestamps (created_at / posted_at)
      - Round-thousand lines
      - Duplicate postings
      - Malformed currency cells / invalid dates (never silently coerced to $0.00)
      - Benford's Law first-digit test computed on ONE total per entry_id (total debits per JE),
        never double-counting balanced debit+credit line pairs.
    """
    round_thresh = r2(D(round_dollar_threshold))
    max_exc = strict_int(max_exceptions, "max_exceptions")
    if max_exc < 1:
        raise ValueError("max_exceptions must be >= 1")

    rows: List[Dict[str, Any]] = []
    parse_errors: List[Dict[str, Any]] = []
    invalid_dates: List[Dict[str, Any]] = []

    if csv_text is not None:
        clean_csv = csv_text.lstrip("\ufeff").strip()
        if not clean_csv:
            raise ValueError("csv_text is empty")
        reader = csv.DictReader(io.StringIO(clean_csv))
        headers = [h for h in (reader.fieldnames or []) if h is not None]
        if len(headers) < 3:
            raise ValueError(
                f"Invalid GL CSV: expected at least Date, Debit, and Credit columns. Found headers: {headers}"
            )
        eid_col = _find_col(headers, ("entry_id", "entry id", "je_id", "je id", "journal_id", "transaction_id", "trans_id", "id"))
        date_col = _find_col(headers, ("entry_date", "entry date", "date", "post_date", "post date", "posting_date", "posting date", "transaction_date"))
        posted_col = _find_col(headers, ("created_at", "posted_at", "post_timestamp", "timestamp", "entered_at"))
        acct_col = _find_col(headers, ("account_code", "account code", "account_number", "account_no", "account", "acct"))
        desc_col = _find_col(headers, ("description", "memo", "narration", "details"))
        dr_col = _find_col(headers, ("debit", "debit_amount", "debit amount", "dr"))
        cr_col = _find_col(
            headers,
            ("credit", "credit_amount", "credit amount", "cr"),
            exclude=(dr_col,) if dr_col else (),
        )
        if not date_col or not dr_col or not cr_col or dr_col == cr_col:
            raise ValueError(
                f"Invalid GL CSV: could not detect required columns (Date, Debit, Credit). Found headers: {headers}"
            )

        for idx, r in enumerate(reader, start=2):
            if not any((v or "").strip() for k, v in r.items() if k is not None):
                continue
            eid = (r.get(eid_col) or "").strip() if eid_col else str(idx)
            if not eid:
                eid = f"row-{idx}"
            raw_dt = (r.get(date_col) or "").strip()
            raw_posted = (r.get(posted_col) or "").strip() if posted_col else ""
            raw_dr = r.get(dr_col) or ""
            raw_cr = r.get(cr_col) or ""
            dr_val, dr_st = _parse_money_cell(raw_dr, allow_blank=True)
            cr_val, cr_st = _parse_money_cell(raw_cr, allow_blank=True)

            if dr_st == "error" or (dr_val is not None and dr_val < 0):
                parse_errors.append({"row": idx, "entry_id": eid, "field": "debit", "raw": raw_dr})
                dr_val = Decimal("0.00")
            if cr_st == "error" or (cr_val is not None and cr_val < 0):
                parse_errors.append({"row": idx, "entry_id": eid, "field": "credit", "raw": raw_cr})
                cr_val = Decimal("0.00")
            if dr_st == "blank" and cr_st == "blank":
                parse_errors.append({"row": idx, "entry_id": eid, "field": "debit/credit", "raw": "both blank"})
            assert dr_val is not None and cr_val is not None

            rows.append({
                "row": idx,
                "entry_id": eid,
                "entry_date": raw_dt,
                "created_at": raw_posted,
                "account_code": (r.get(acct_col) or "").strip() if acct_col else "",
                "description": (r.get(desc_col) or "").strip() if desc_col else "",
                "debit": dr_val,
                "credit": cr_val,
            })

        if not rows:
            raise ValueError("Invalid GL CSV: header found, but zero journal lines were present.")
    else:
        con = open_ledger_ro(db_path)
        try:
            q = con.execute(
                """
                SELECT je.id AS entry_id, je.entry_date, je.created_at, jl.account_code, je.description,
                       jl.debit_cents, jl.credit_cents
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                ORDER BY je.id ASC, jl.id ASC
                """
            ).fetchall()
            for r in q:
                rows.append({
                    "row": r["entry_id"],
                    "entry_id": str(r["entry_id"]),
                    "entry_date": r["entry_date"],
                    "created_at": r["created_at"] or "",
                    "account_code": r["account_code"],
                    "description": r["description"],
                    "debit": r2(Decimal(r["debit_cents"]) / Decimal("100")),
                    "credit": r2(Decimal(r["credit_cents"]) / Decimal("100")),
                })
        finally:
            con.close()

    by_entry_dr: Dict[str, Decimal] = {}
    by_entry_cr: Dict[str, Decimal] = {}
    weekend_entry_dates: set[str] = set()
    weekend_posting_timestamps: set[str] = set()
    weekend_entry_ids: Dict[str, str] = {}
    round_lines: List[Dict[str, Any]] = []
    dup_lines: List[Dict[str, Any]] = []
    seen_line: Dict[Tuple[str, str, str, str], str] = {}

    for r in rows:
        eid = r["entry_id"]
        by_entry_dr[eid] = by_entry_dr.get(eid, Decimal("0.00")) + r["debit"]
        by_entry_cr[eid] = by_entry_cr.get(eid, Decimal("0.00")) + r["credit"]

        dt = _parse_any_date(r["entry_date"])
        if dt is None:
            invalid_dates.append({"row": r["row"], "entry_id": eid, "raw_date": r["entry_date"]})
        elif dt.weekday() >= 5:
            label = f"{eid} ({r['entry_date']} {dt.strftime('%a')} [entry_date])"
            weekend_entry_dates.add(label)
            weekend_entry_ids.setdefault(eid, label)

        created_raw = r.get("created_at") or ""
        if created_raw:
            pdt = _parse_timestamp_date(created_raw)
            if pdt is not None and pdt.weekday() >= 5:
                plabel = f"{eid} ({pdt.isoformat()} {pdt.strftime('%a')} [posted_at: {created_raw}])"
                weekend_posting_timestamps.add(plabel)
                if eid not in weekend_entry_ids:
                    weekend_entry_ids[eid] = plabel

        amt = r["debit"] if r["debit"] > 0 else r["credit"]
        if amt > 0 and amt >= round_thresh and (amt % Decimal("1000.00") == Decimal("0.00")):
            round_lines.append({
                "entry_id": eid,
                "entry_date": r["entry_date"],
                "account_code": r["account_code"],
                "amount": float(amt),
                "description": r["description"][:60],
            })

        sig = (r["entry_date"], r["account_code"], str(r["debit"]), str(r["credit"]))
        if amt > 0:
            if sig in seen_line and seen_line[sig] != eid:
                dup_lines.append({
                    "entry_id": eid,
                    "matches_entry_id": seen_line[sig],
                    "entry_date": r["entry_date"],
                    "account_code": r["account_code"],
                    "amount": float(amt),
                })
            else:
                seen_line[sig] = eid

    unbalanced = [
        {"entry_id": eid, "debit": float(r2(by_entry_dr[eid])), "credit": float(r2(by_entry_cr[eid]))}
        for eid in by_entry_dr
        if r2(by_entry_dr[eid] - by_entry_cr[eid]) != Decimal("0.00")
    ]

    # Benford's Law: ONE amount per entry_id (total debits of the JE, falling back to credits if debits == 0)
    entry_totals: List[Decimal] = []
    for eid in by_entry_dr:
        tot = by_entry_dr[eid] if by_entry_dr[eid] > 0 else by_entry_cr[eid]
        if tot > 0:
            entry_totals.append(tot)

    all_weekend = sorted(weekend_entry_ids.values())
    any_truncated = any(
        len(lst) > max_exc
        for lst in (unbalanced, all_weekend, round_lines, dup_lines, parse_errors, invalid_dates)
    )

    return {
        "standard": "AICPA AU-C 240 (Journal Entry Testing / Fraud Anomaly Scan)",
        "lines_scanned": len(rows),
        "entries_scanned": len(by_entry_dr),
        "parse_error_count": len(parse_errors),
        "parse_errors": parse_errors[:max_exc],
        "invalid_date_count": len(invalid_dates),
        "invalid_dates": invalid_dates[:max_exc],
        "unbalanced_count": len(unbalanced),
        "unbalanced_entries": unbalanced[:max_exc],
        "weekend_postings": all_weekend[:max_exc],
        "weekend_entry_dates": sorted(weekend_entry_dates)[:max_exc],
        "weekend_posting_timestamps": sorted(weekend_posting_timestamps)[:max_exc],
        "round_dollar_lines": round_lines[:max_exc],
        "round_dollar_count": len(round_lines),
        "duplicate_postings": dup_lines[:max_exc],
        "duplicate_count": len(dup_lines),
        "exceptions_truncated": any_truncated,
        "benford_law": _benford_check(entry_totals, basis="one_entry_total_per_entry_id"),
    }


INTAKE_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "audit_bank_csv",
        "description": "Zero-trust AU-C 500 bank/credit-card CSV parser: auto-detects split Debit/Credit or signed Amount columns, ties out opening + deposits - withdrawals == closing balance in exact Decimal, and flags duplicates, blank amounts, round-dollar anomalies, and parse errors.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_text": {"type": "string", "description": "Raw CSV text of bank statement transactions"},
                "opening_balance": {"type": "number"},
                "closing_balance": {"type": "number"},
                "large_round_threshold": {"type": "number", "default": 1000},
                "max_exceptions": {"type": "integer", "default": 200},
            },
            "required": ["csv_text"],
        },
    },
    {
        "name": "audit_gl_anomalies",
        "description": "AICPA AU-C 240 Journal Entry Testing (JET): scans a LocalCPA ledger (read-only) or raw GL CSV text (case-insensitive headers) for unbalanced entries, weekend entry dates & posting timestamps, round-thousand lines, duplicate postings, parse errors, and per-entry Benford's Law deviations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_text": {"type": "string", "description": "Optional raw GL CSV text (if omitted, scans the configured LocalCPA ledger read-only)"},
                "round_dollar_threshold": {"type": "number", "default": 1000},
                "max_exceptions": {"type": "integer", "default": 200},
                "db_path": {"type": "string"},
            },
        },
    },
]
