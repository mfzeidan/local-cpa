"""
Real-World US Bank & Payment Processor CSV Format Normalizer (`csv_formats.py`).

Supports zero-dependency auto-detection AND explicit preset selection for the Top 8 US
Small Business bank, credit card, fintech banking, and payment processor CSV exports:
  1. `chase`          — Chase Business Checking (`Details,Posting Date,...`) & Credit Card (`Transaction Date,Post Date,...,Type,Amount`)
  2. `bofa`           — Bank of America Checking (`stmt.csv` summary preamble + Beginning/Ending balance rows) & Credit Card
  3. `amex`           — American Express Business Card (`Date,Description,Card Member,Account #,Amount` + multiline descriptions)
  4. `wells_fargo`    — Wells Fargo Headerless 5-Column CSV (`"MM/DD/YYYY","±Amount","*","Check#","Description"`)
  5. `capital_one`    — Capital One Spark Card (`Debit`/`Credit`) & Checking (`Transaction Type` = Debit/Credit + unsigned `Transaction Amount`)
  6. `citi`           — Citibank Business Card & Checking (`Status,Date,Description,Debit,Credit` with Pending filtering & negative Credit cells)
  7. `mercury_relay`  — Mercury (`Date (UTC)`, `Status` Failed/Cancelled/Pending filtering, `Bank Description`) & Relay Financial
  8. `stripe_paypal`  — Stripe Balance History (`Created (UTC)`, `Amount`/`Fee`/`Net`) & PayPal Activity (`Date`,`Name`,`Type`,`Status`,`Gross`,`Fee`,`Net`)
"""
from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from .intake import _find_col, _parse_any_date, _parse_money_cell
from .primitives import fmt_money

BANK_CSV_PRESETS: List[Dict[str, str]] = [
    {
        "id": "auto",
        "label": "Auto-Detect (All Top 8 US Banks & Generic CSV)",
        "hint": "Automatically detects Chase, BofA, Amex, Wells Fargo, Capital One, Citi, Mercury/Relay, Stripe/PayPal, or generic CSV headers.",
    },
    {
        "id": "chase",
        "label": "Chase (Business Checking & Ink Credit Card)",
        "hint": "Handles trailing commas, Check/Slip # tagging, and Chase card negative-purchase sign convention.",
    },
    {
        "id": "bofa",
        "label": "Bank of America (Checking stmt.csv & Credit Card)",
        "hint": "Strips 6-line summary preamble and skips Beginning/Ending balance pseudo-rows.",
    },
    {
        "id": "amex",
        "label": "American Express (Business Card)",
        "hint": "Applies Amex positive-charge / negative-payment sign convention and flattens multi-line descriptions.",
    },
    {
        "id": "wells_fargo",
        "label": "Wells Fargo (Headerless 5-Column Checking & Card)",
        "hint": "Parses headerless 5-column exports (Date, Amount, *, Check#, Description).",
    },
    {
        "id": "capital_one",
        "label": "Capital One Spark (Checking & Credit Card)",
        "hint": "Handles Debit/Credit card columns and unsigned Checking Transaction Amount + Transaction Type.",
    },
    {
        "id": "citi",
        "label": "Citibank (Business Card & Checking)",
        "hint": "Filters Pending authorizations and normalizes negative signs in Citi Credit column.",
    },
    {
        "id": "mercury_relay",
        "label": "Mercury / Relay (Fintech Business Banking)",
        "hint": "Parses UTC/ISO timestamps, filters Failed/Cancelled/Pending rows, and preserves Bank Description.",
    },
    {
        "id": "stripe_paypal",
        "label": "Stripe / PayPal (Balance & Activity Exports)",
        "hint": "Uses Net cash impact for tie-outs, skips Pending/Denied/Failed rows, and annotates Gross & Fee for 1099-K.",
    },
]

VALID_BANK_PRESETS = frozenset(p["id"] for p in BANK_CSV_PRESETS)

_SKIP_STATUS_VALUES = frozenset({
    "pending",
    "failed",
    "cancelled",
    "canceled",
    "declined",
    "denied",
    "blocked",
    "in progress",
    "processing",
    "unclaimed",
    "voided",
    "void",
})

_SUMMARY_DESC_RE = re.compile(
    r"^\s*(?:beginning\s+balance|ending\s+balance|opening\s+balance|closing\s+balance)\b",
    re.IGNORECASE,
)

_DEBIT_TYPE_TOKENS = frozenset({"debit", "dr", "dbit", "withdrawal", "outflow", "check", "charge", "fee", "ach_debit"})
_CREDIT_TYPE_TOKENS = frozenset({"credit", "cr", "crdt", "deposit", "inflow", "payment", "refund", "ach_credit", "dslip"})


def list_bank_csv_presets() -> List[Dict[str, str]]:
    return [dict(p) for p in BANK_CSV_PRESETS]


def _collapse_ws(s: str) -> str:
    return " ".join((s or "").replace("\r", " ").replace("\n", " ").split())


def _is_wells_fargo_headerless_row(row: List[str]) -> bool:
    """
    Detect Wells Fargo's headerless 5-column format (or 4-column variant):
      col[0] = Date (e.g. "01/05/2026")
      col[1] = Signed Amount (e.g. "-145.67" or "2500.00")
      col[2] = "*" or "" (cleared marker)
      col[3] = Check number or ""
      col[4] = Description
    """
    if len(row) < 4 or len(row) > 6:
        return False
    dt = _parse_any_date(row[0])
    if dt is None:
        return False
    amt, st = _parse_money_cell(row[1], allow_blank=False)
    if amt is None or st != "ok":
        return False
    # In Wells Fargo 5-col, col[-1] (or col[4]) is description text
    desc = (row[4] if len(row) >= 5 else row[3]).strip()
    return bool(desc)


def _looks_like_real_header_row(row: List[str]) -> bool:
    """Return True if `row` looks like a genuine transaction table header row."""
    non_empty = [c.strip() for c in row if c and c.strip()]
    if len(non_empty) < 2:
        return False
    # Reject BofA 2-cell summary header: `Description,,Summary Amt.`
    low_set = {c.lower() for c in non_empty}
    if "summary amt." in low_set or "summary amount" in low_set:
        return False

    has_date = _find_col(
        non_empty,
        ("date", "post date", "posted date", "posting date", "transaction date", "trans date", "created (utc)", "available on (utc)"),
    ) is not None
    if not has_date:
        return False

    has_money = (
        _find_col(non_empty, ("amount", "net", "net amount", "value", "debit", "credit", "withdrawal", "deposit", "outflow", "inflow", "charge", "gross"))
        is not None
    )
    return has_money


def _detect_format_from_headers(headers: List[str], preset: str) -> str:
    if preset != "auto":
        return preset

    h_low = {h.strip().lower() for h in headers if h}

    # Stripe Balance History: `Created (UTC)` + `Net` + `Fee`
    if "created (utc)" in h_low and "net" in h_low and "fee" in h_low:
        return "stripe"
    # PayPal Activity: `Gross` + `Fee` + `Net` + (`Name` or `TimeZone`)
    if "gross" in h_low and "fee" in h_low and "net" in h_low and ("name" in h_low or "timezone" in h_low):
        return "paypal"
    # Mercury: `Date (UTC)` + (`Bank Description` or `Source Account`)
    if "date (utc)" in h_low and ("bank description" in h_low or "source account" in h_low):
        return "mercury"
    # Relay: `Payee` + `Account` + `Amount` + `Reference`
    if {"date", "payee", "account", "amount"}.issubset(h_low):
        return "relay"
    # Amex: `Card Member` + `Account #` or `Appears On Your Statement As`
    if ("card member" in h_low and "amount" in h_low) or "appears on your statement as" in h_low:
        return "amex"
    # Chase Checking: `Details` + `Posting Date` + `Check or Slip #`
    if "details" in h_low and "posting date" in h_low and ("check or slip #" in h_low or "type" in h_low):
        return "chase_checking"
    # Chase Credit Card: `Transaction Date` + `Post Date` + `Category` + `Type` + `Amount`
    if {"transaction date", "post date", "description", "type", "amount"}.issubset(h_low):
        return "chase_card"
    # Bank of America Card: `Posted Date` + `Reference Number` + `Payee` + `Amount`
    if {"posted date", "reference number", "payee", "amount"}.issubset(h_low):
        return "bofa_card"
    # Bank of America Checking: `Date` + `Description` + `Amount` + `Running Bal.`
    if "running bal." in h_low and {"date", "description", "amount"}.issubset(h_low):
        return "bofa_checking"
    # Capital One Card: `Card No.` + `Debit` + `Credit`
    if "card no." in h_low and "debit" in h_low and "credit" in h_low:
        return "capital_one_card"
    # Capital One Checking: `Transaction Description` + `Transaction Type` + `Transaction Amount`
    if "transaction type" in h_low and "transaction amount" in h_low:
        return "capital_one_checking"
    # Citi: `Status` + `Date` + `Description` + `Debit` + `Credit`
    if {"status", "date", "description", "debit", "credit"}.issubset(h_low):
        return "citi"

    return "generic"


def preprocess_bank_csv(
    csv_text: str,
    *,
    preset: str = "auto",
    account_sign_convention: str = "positive_inflow",
    has_custom_map: bool = False,
) -> Dict[str, Any]:
    """
    Preprocess raw CSV text for both `smb_intake.import_bank_csv` and `intake.audit_bank_csv`:
      - Validates `preset`
      - Detects & synthesizes headers for Wells Fargo headerless 5-column CSVs
      - Strips leading non-tabular summary preamble lines (Bank of America `stmt.csv`, Amex metadata, etc.)
      - Resolves format-specific sign conventions (e.g., Amex `positive_outflow` vs. Chase/BofA card `positive_inflow`)
      - Returns normalized `csv_text`, `detected_format`, `effective_sign_convention`, `preamble_lines_stripped`,
        and format hints (`status_col`, `type_indicator_col`, `check_col`, `gross_col`, `fee_col`, `net_col`, `fallback_desc_col`).
    """
    clean_preset = (preset or "auto").strip().lower()
    if clean_preset not in VALID_BANK_PRESETS:
        raise ValueError(
            f"Unknown csv_preset {preset!r}. Valid presets: {sorted(VALID_BANK_PRESETS)}"
        )

    raw_rows = list(csv.reader(io.StringIO(csv_text)))
    non_blank_indices = [idx for idx, r in enumerate(raw_rows) if any((c or "").strip() for c in r)]
    if not non_blank_indices:
        raise ValueError("CSV content is empty.")

    first_row = raw_rows[non_blank_indices[0]]

    # 1. Check Wells Fargo headerless 5-column format (only when not using a custom user column_map)
    if not has_custom_map and (
        clean_preset == "wells_fargo"
        or (clean_preset == "auto" and _is_wells_fargo_headerless_row(first_row))
    ):
        if _is_wells_fargo_headerless_row(first_row):
            out_buf = io.StringIO()
            writer = csv.writer(out_buf, lineterminator="\n")
            writer.writerow(["Date", "Amount", "Cleared", "Check Number", "Description"])
            for idx in non_blank_indices:
                r = raw_rows[idx]
                padded = list(r) + [""] * max(0, 5 - len(r))
                if len(r) == 4:
                    # 4-col headerless variant: Date, Amount, Check#, Description
                    padded = [r[0], r[1], "*", r[2], r[3]]
                writer.writerow(padded[:5])
            return {
                "csv_text": out_buf.getvalue(),
                "detected_format": "wells_fargo",
                "effective_sign_convention": "positive_inflow",
                "preamble_lines_stripped": non_blank_indices[0],
                "header_row_offset": 0,
            }

    # 2. Strip leading bank summary preamble lines (up to first 30 rows) when Row 1 is NOT a transaction header
    header_idx = non_blank_indices[0]
    if not has_custom_map and not _looks_like_real_header_row(first_row):
        for cand_idx in non_blank_indices[:30]:
            if _looks_like_real_header_row(raw_rows[cand_idx]):
                header_idx = cand_idx
                break

    preamble_stripped = header_idx
    if header_idx > 0:
        out_buf = io.StringIO()
        writer = csv.writer(out_buf, lineterminator="\n")
        for r in raw_rows[header_idx:]:
            writer.writerow(r)
        normalized_text = out_buf.getvalue()
    else:
        normalized_text = csv_text

    headers = [c.strip() for c in raw_rows[header_idx] if c is not None]
    detected = _detect_format_from_headers(headers, clean_preset)
    if preamble_stripped > 0 and detected == "generic" and clean_preset in ("auto", "bofa"):
        detected = "bofa_checking"

    # Determine effective sign convention for known card/bank formats so Chase/BofA vs. Amex cards never flip signs!
    eff_sign = account_sign_convention
    if not has_custom_map:
        if detected in ("amex",):
            eff_sign = "positive_outflow"
        elif detected in (
            "chase_checking",
            "chase_card",
            "bofa_checking",
            "bofa_card",
            "wells_fargo",
            "mercury",
            "mercury_relay",
            "relay",
            "stripe",
            "paypal",
            "stripe_paypal",
        ):
            eff_sign = "positive_inflow"
        elif detected in ("capital_one_card", "citi"):
            eff_sign = "split_dr_cr"

    return {
        "csv_text": normalized_text,
        "detected_format": detected,
        "effective_sign_convention": eff_sign,
        "preamble_lines_stripped": preamble_stripped,
        "header_row_offset": preamble_stripped,
    }


def enrich_and_filter_row(
    row: Dict[str, Any],
    *,
    detected_format: str,
    raw_desc: str,
    headers_lower_map: Dict[str, str],
) -> Tuple[bool, str]:
    """
    Apply format-aware row filtering (Pending / Failed / Cancelled / Beginning Balance rows)
    and description enrichment (Check numbers, PayPal Name+Type, Mercury Bank Description,
    Stripe/PayPal Gross & Fee annotation).

    Returns `(should_skip_row, enriched_description)`.
    """
    desc = _collapse_ws(raw_desc)

    # 1. Skip Bank of America / statement summary pseudo-rows when amount cell is blank
    if _SUMMARY_DESC_RE.match(desc):
        amt_h = headers_lower_map.get("amount") or headers_lower_map.get("net")
        if amt_h and not (row.get(amt_h) or "").strip():
            return (True, desc)

    # 2. Filter unsettled / failed / cancelled status rows (Citi, Mercury, PayPal, Stripe, etc.)
    status_h = headers_lower_map.get("status")
    if status_h:
        st_val = (row.get(status_h) or "").strip().lower()
        if st_val in _SKIP_STATUS_VALUES:
            return (True, desc)

    # 3. Mercury / Relay fallback description (`Bank Description` or `Note`)
    if not desc:
        for fb_key in ("bank description", "payee", "name", "memo", "reference", "note", "type"):
            fb_h = headers_lower_map.get(fb_key)
            if fb_h and (row.get(fb_h) or "").strip():
                desc = _collapse_ws(row.get(fb_h) or "")
                break

    # 4. PayPal: combine `Name` + `Type` and prefix `PAYPAL` if needed
    if detected_format in ("paypal", "stripe_paypal") and "gross" in headers_lower_map and "net" in headers_lower_map:
        name_h = headers_lower_map.get("name")
        type_h = headers_lower_map.get("type")
        name_val = _collapse_ws(row.get(name_h) or "") if name_h else ""
        type_val = _collapse_ws(row.get(type_h) or "") if type_h else ""
        if name_val and type_val and type_val.lower() not in name_val.lower():
            desc = f"{name_val} ({type_val})"
        elif name_val:
            desc = name_val
        elif type_val:
            desc = f"PAYPAL {type_val}"

    # 5. Stripe: prefix `STRIPE` on payout/charge rows if description doesn't mention Stripe
    if detected_format in ("stripe", "stripe_paypal") and "created (utc)" in headers_lower_map:
        type_h = headers_lower_map.get("type")
        type_val = _collapse_ws(row.get(type_h) or "") if type_h else ""
        if type_val and "stripe" not in desc.lower():
            desc = f"STRIPE {type_val.upper()}" + (f" - {desc}" if desc else "")

    # 6. Annotate Stripe / PayPal Gross & Fee when Fee != 0 so CPA sees exact 1099-K gross-up split figures
    if detected_format in ("stripe", "paypal", "stripe_paypal"):
        gross_h = headers_lower_map.get("gross") or headers_lower_map.get("amount")
        fee_h = headers_lower_map.get("fee")
        if gross_h and fee_h and headers_lower_map.get("net"):
            g_val, g_st = _parse_money_cell(row.get(gross_h) or "", allow_blank=True)
            f_val, f_st = _parse_money_cell(row.get(fee_h) or "", allow_blank=True)
            if g_st == "ok" and f_st == "ok" and g_val is not None and f_val is not None and f_val != Decimal("0.00"):
                desc = f"{desc} [Gross {fmt_money(g_val)}, Fee {fmt_money(f_val)}]".strip()

    # 7. Append Check Number (`Check or Slip #`, `Check Number`, `Check #`) if populated and not in description
    for chk_key in ("check or slip #", "check number", "check #", "check no."):
        chk_h = headers_lower_map.get(chk_key)
        if chk_h:
            chk_val = _collapse_ws(row.get(chk_h) or "")
            if chk_val and chk_val not in desc and "check" not in desc.lower():
                desc = f"CHECK #{chk_val} {desc}".strip()
            elif chk_val and chk_val not in desc:
                desc = f"{desc} #{chk_val}".strip()
            break

    return (False, desc)


def resolve_type_indicator_sign(
    raw_cents: int,
    row: Dict[str, Any],
    headers_lower_map: Dict[str, str],
) -> Optional[int]:
    """
    Handle unsigned `Transaction Amount` CSVs (e.g. Capital One Checking, PNC, US Bank)
    that store direction in a separate `Transaction Type` / `Credit Debit Indicator` column.
    Returns adjusted signed_cents if an explicit Debit/Credit indicator applies, else None.
    """
    for type_key in ("transaction type", "credit debit indicator", "debit/credit", "dr/cr"):
        th = headers_lower_map.get(type_key)
        if not th:
            continue
        tval = (row.get(th) or "").strip().lower()
        if not tval:
            continue
        if tval in _DEBIT_TYPE_TOKENS:
            return -abs(raw_cents)
        if tval in _CREDIT_TYPE_TOKENS:
            return abs(raw_cents)
    return None
