"""
LocalCPA Zero-Trust Bank Statement CSV Tie-Out & AU-C 240 Journal Entry Anomaly Testing (`intake.py`).
- Pure Python stdlib (zero external dependencies, exact Decimal math)
- Operates on in-memory CSV text or read-only LocalCPA ledgers (zero arbitrary file reads)
- Produces deterministic math tie-outs and human-review exception queues:
    1. audit_bank_csv     — Bank CSV parser + opening/closing tie-out + duplicate & anomaly flags
    2. audit_gl_anomalies — AU-C 240 Journal Entry Testing (unbalanced, weekend, round-dollar, duplicates, Benford's Law)
"""
from __future__ import annotations

import csv
import datetime
import io
import math
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional

from .calc import D, fmt_money, r2
from .ledger import from_cents, open_ledger_ro

# Benford's Law expected first-digit probabilities: P(d) = log10(1 + 1/d)
BENFORD_EXPECTED = {d: math.log10(1.0 + 1.0 / d) for d in range(1, 10)}


def _parse_any_date(raw: str) -> Optional[datetime.date]:
    s = (raw or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%m-%d-%Y"):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_money_cell(raw: str) -> Optional[Decimal]:
    s = (raw or "").strip()
    if not s:
        return Decimal("0.00")
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s = s.replace("$", "").replace(",", "").strip()
    try:
        val = r2(Decimal(s))
        return -val if neg else val
    except InvalidOperation:
        return None


def _find_col(headers: List[str], candidates: tuple[str, ...]) -> Optional[str]:
    norm = {h.strip().lower(): h for h in headers}
    for c in candidates:
        if c in norm:
            return norm[c]
    for h_low, h_orig in norm.items():
        for c in candidates:
            if c in h_low:
                return h_orig
    return None


def audit_bank_csv(
    csv_text: str,
    opening_balance: Optional[Any] = None,
    closing_balance: Optional[Any] = None,
    large_round_threshold: Any = 1000,
) -> Dict[str, Any]:
    """
    Parse a bank or credit-card CSV with zero-trust Decimal math tie-outs and build a human-review exception queue.
    Auto-detects Date, Description/Payee, and either signed Amount or separate Debit/Credit columns.
    """
    if not csv_text or not csv_text.strip():
        raise ValueError("csv_text is empty")

    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    headers = reader.fieldnames or []
    date_col = _find_col(headers, ("date", "post date", "posting date", "transaction date", "trans date"))
    desc_col = _find_col(headers, ("description", "memo", "payee", "merchant", "name", "details"))
    amt_col = _find_col(headers, ("amount", "net amount", "value"))
    dr_col = _find_col(headers, ("debit", "withdrawal", "outflow", "charge"))
    cr_col = _find_col(headers, ("credit", "deposit", "inflow"))

    if not date_col or (not amt_col and not (dr_col or cr_col)):
        raise ValueError(
            f"Could not detect required columns (need Date + Amount OR Debit/Credit). Found headers: {headers}"
        )

    round_thresh = r2(D(large_round_threshold))
    total_deposits = Decimal("0.00")
    total_withdrawals = Decimal("0.00")
    rows_parsed = 0
    exceptions: List[Dict[str, Any]] = []
    seen_sigs: Dict[tuple[str, str, str], int] = {}
    transactions: List[Dict[str, Any]] = []

    for row_num, row in enumerate(reader, start=2):
        raw_date = (row.get(date_col) or "").strip()
        parsed_dt = _parse_any_date(raw_date)
        desc = (row.get(desc_col) or "").strip() if desc_col else ""

        if amt_col:
            amt = _parse_money_cell(row.get(amt_col) or "")
            if amt is None:
                exceptions.append({"row": row_num, "type": "parse_error", "detail": f"Invalid amount: {row.get(amt_col)!r}"})
                continue
        else:
            dr = _parse_money_cell(row.get(dr_col) or "") if dr_col else Decimal("0.00")
            cr = _parse_money_cell(row.get(cr_col) or "") if cr_col else Decimal("0.00")
            if dr is None or cr is None:
                exceptions.append({"row": row_num, "type": "parse_error", "detail": "Invalid debit/credit cell"})
                continue
            amt = r2(abs(cr) - abs(dr))

        if parsed_dt is None:
            exceptions.append({"row": row_num, "type": "invalid_date", "detail": f"Unparseable date: {raw_date!r}", "amount": float(amt)})

        rows_parsed += 1
        if amt >= 0:
            total_deposits += amt
        else:
            total_withdrawals += abs(amt)

        iso_dt = parsed_dt.isoformat() if parsed_dt else raw_date
        sig = (iso_dt, str(amt), " ".join(desc.lower().split()))
        if sig in seen_sigs:
            exceptions.append({
                "row": row_num,
                "type": "possible_duplicate",
                "detail": f"Matches row {seen_sigs[sig]}: {iso_dt} {fmt_money(amt)} '{desc[:50]}'",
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
        })

    net_change = r2(total_deposits - total_withdrawals)
    tie_out: Dict[str, Any] = {"checked": False}
    if opening_balance is not None and closing_balance is not None:
        ob = r2(D(opening_balance))
        cb = r2(D(closing_balance))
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
                "detail": f"Statement does NOT tie out! Computed {fmt_money(computed_cb)} vs stated {fmt_money(cb)} (variance {fmt_money(variance)}).",
            })

    return {
        "standard": "AU-C 500 Zero-Trust Bank Statement Intake",
        "rows_parsed": rows_parsed,
        "total_deposits": float(r2(total_deposits)),
        "total_withdrawals": float(r2(total_withdrawals)),
        "net_cash_change": float(net_change),
        "tie_out": tie_out,
        "exception_count": len(exceptions),
        "exceptions": exceptions,
        "ready_for_draft_posting": (tie_out.get("reconciled", True) and not any(e["type"] == "parse_error" for e in exceptions)),
        "sample_transactions": transactions[:10],
    }


def _benford_check(amounts: List[Decimal]) -> Dict[str, Any]:
    digits: List[int] = []
    for a in amounts:
        s = str(abs(a)).lstrip("0").lstrip(".").lstrip("0")
        if s and s[0] in "123456789":
            digits.append(int(s[0]))
    n = len(digits)
    if n < 30:
        return {"tested": False, "n": n, "note": "Need at least 30 non-zero amounts for Benford's Law chi-square test."}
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
) -> Dict[str, Any]:
    """
    AICPA AU-C 240 Journal Entry Testing (JET): scans either a read-only LocalCPA SQLite ledger
    or raw GL CSV text for unbalanced entries, weekend postings, round-thousand entries,
    exact duplicate postings, and Benford's Law first-digit anomalies.
    """
    round_thresh = r2(D(round_dollar_threshold))
    rows: List[Dict[str, Any]] = []

    if csv_text is not None:
        reader = csv.DictReader(io.StringIO(csv_text.strip()))
        for idx, r in enumerate(reader, start=2):
            rows.append({
                "entry_id": (r.get("entry_id") or r.get("id") or str(idx)).strip(),
                "entry_date": (r.get("entry_date") or r.get("date") or "").strip(),
                "account_code": (r.get("account_code") or r.get("account") or "").strip(),
                "description": (r.get("description") or r.get("memo") or "").strip(),
                "debit": _parse_money_cell(r.get("debit") or "0") or Decimal("0.00"),
                "credit": _parse_money_cell(r.get("credit") or "0") or Decimal("0.00"),
            })
    else:
        con = open_ledger_ro(db_path)
        try:
            q = con.execute(
                """
                SELECT je.id AS entry_id, je.entry_date, jl.account_code, je.description,
                       jl.debit_cents, jl.credit_cents
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                ORDER BY je.id ASC, jl.id ASC
                """
            ).fetchall()
            for r in q:
                rows.append({
                    "entry_id": str(r["entry_id"]),
                    "entry_date": r["entry_date"],
                    "account_code": r["account_code"],
                    "description": r["description"],
                    "debit": r2(Decimal(r["debit_cents"]) / Decimal("100")),
                    "credit": r2(Decimal(r["credit_cents"]) / Decimal("100")),
                })
        finally:
            con.close()

    by_entry_dr: Dict[str, Decimal] = {}
    by_entry_cr: Dict[str, Decimal] = {}
    weekend_entries: set[str] = set()
    round_lines: List[Dict[str, Any]] = []
    dup_lines: List[Dict[str, Any]] = []
    seen_line: Dict[tuple[str, str, str, str], str] = {}
    all_amounts: List[Decimal] = []

    for r in rows:
        eid = r["entry_id"]
        by_entry_dr[eid] = by_entry_dr.get(eid, Decimal("0.00")) + r["debit"]
        by_entry_cr[eid] = by_entry_cr.get(eid, Decimal("0.00")) + r["credit"]

        dt = _parse_any_date(r["entry_date"])
        if dt and dt.weekday() >= 5:
            weekend_entries.add(f"{eid} ({r['entry_date']} {dt.strftime('%a')})")

        amt = r["debit"] if r["debit"] > 0 else r["credit"]
        if amt > 0:
            all_amounts.append(amt)
            if amt >= round_thresh and (amt % Decimal("1000.00") == Decimal("0.00")):
                round_lines.append({
                    "entry_id": eid,
                    "entry_date": r["entry_date"],
                    "account_code": r["account_code"],
                    "amount": float(amt),
                    "description": r["description"][:60],
                })

        sig = (r["entry_date"], r["account_code"], str(r["debit"]), str(r["credit"]))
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
        {"entry_id": eid, "debit": float(by_entry_dr[eid]), "credit": float(by_entry_cr[eid])}
        for eid in by_entry_dr
        if r2(by_entry_dr[eid] - by_entry_cr[eid]) != Decimal("0.00")
    ]

    return {
        "standard": "AICPA AU-C 240 (Journal Entry Testing / Fraud Anomaly Scan)",
        "lines_scanned": len(rows),
        "entries_scanned": len(by_entry_dr),
        "unbalanced_entries": unbalanced,
        "weekend_postings": sorted(weekend_entries),
        "round_dollar_lines": round_lines[:50],
        "round_dollar_count": len(round_lines),
        "duplicate_postings": dup_lines[:50],
        "duplicate_count": len(dup_lines),
        "benford_law": _benford_check(all_amounts),
    }


INTAKE_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "audit_bank_csv",
        "description": "Zero-trust AU-C 500 bank/credit-card CSV parser: ties out opening + deposits - withdrawals == closing balance in exact Decimal and flags duplicates, round-dollar anomalies, and parse errors.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_text": {"type": "string", "description": "Raw CSV text of bank statement transactions"},
                "opening_balance": {"type": "number"},
                "closing_balance": {"type": "number"},
                "large_round_threshold": {"type": "number", "default": 1000},
            },
            "required": ["csv_text"],
        },
    },
    {
        "name": "audit_gl_anomalies",
        "description": "AICPA AU-C 240 Journal Entry Testing (JET): scans a LocalCPA ledger (read-only) or raw GL CSV text for unbalanced entries, weekend postings, round-thousand lines, duplicate postings, and Benford's Law deviations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_text": {"type": "string", "description": "Optional raw GL CSV text (if omitted, scans the configured LocalCPA ledger read-only)"},
                "round_dollar_threshold": {"type": "number", "default": 1000},
                "db_path": {"type": "string"},
            },
        },
    },
]
