"""
Optional Digital PDF Bank & Credit-Card Statement Intake for LocalCPA v0.4.0+.

Zero third-party core dependencies: `pdfplumber` (MIT-licensed) is imported lazily
only when digital PDF parsing is invoked (`pip install 'local-cpa[pdf-intake]'`).

Extracts statement period, opening/closing balances, and transaction rows from
digital text PDFs (Chase, Bank of America, American Express, Wells Fargo, and
generic tabular statements) and feeds them into the exact same integer-cent
tie-out, continuity, duplicate-ordinal, waterfall, and transfer-pairing pipeline
as `import_bank_csv()`, recording `source_page` provenance on every `bank_txns` row.
"""
from __future__ import annotations

import datetime
import io
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .intake import _parse_any_date, _parse_money_cell
from .ledger import validate_iso_date
from .primitives import strict_int
from .schema_smb import has_smb_schema
from .smb_intake import _dec_to_cents, _ingest_parsed_statement_rows
from .workspaces import open_workspace_ledger_ro

PDF_PARSER_VERSION = "pdf-v1"
MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MiB
PDF_MAGIC = b"%PDF-"

SUPPORTED_PDF_BANKS = frozenset({"auto", "chase", "bofa", "amex", "wells_fargo", "generic"})


class PdfIntakeDependencyError(RuntimeError):
    """Raised when optional `pdfplumber` extra is not installed."""


def _require_pdfplumber() -> Any:
    try:
        import pdfplumber  # type: ignore[import-not-found]
    except ImportError as exc:
        raise PdfIntakeDependencyError(
            "Digital PDF statement intake requires the optional MIT-licensed 'pdfplumber' extra. "
            "Install it with: pip install 'local-cpa[pdf-intake]' (or pip install pdfplumber)."
        ) from exc
    return pdfplumber


def validate_pdf_bytes(pdf_bytes: bytes) -> None:
    """Validate non-empty PDF bytes, 25 MiB size cap, and `%PDF-` magic header."""
    if not isinstance(pdf_bytes, (bytes, bytearray)):
        raise TypeError("pdf_bytes must be bytes or bytearray.")
    if not pdf_bytes:
        raise ValueError("PDF payload is empty.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError(f"PDF payload exceeds 25 MiB limit ({len(pdf_bytes)} bytes).")
    if not bytes(pdf_bytes[:5]) == PDF_MAGIC:
        raise ValueError("Invalid PDF file: missing '%PDF-' magic header.")


def _detect_bank_from_text(text: str) -> str:
    low = (text or "").lower()
    if "jpmorgan chase" in low or "chase.com" in low or "chase bank" in low or re.search(r"\bchase\b", low):
        return "chase"
    if "bank of america" in low or "bankofamerica.com" in low or "bofa" in low:
        return "bofa"
    if "american express" in low or "americanexpress.com" in low or re.search(r"\bamex\b", low):
        return "amex"
    if "wells fargo" in low or "wellsfargo.com" in low:
        return "wells_fargo"
    return "generic"


_MONTH_NAMES = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_TOKEN = (
    rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|"
    rf"\d{{1,2}}/\d{{1,2}}/\d{{2,4}}|"
    rf"{_MONTH_NAMES}\.?\s+\d{{1,2}},?\s+\d{{4}})"
)
_PERIOD_RANGE_RE = re.compile(
    rf"(?P<start>{_DATE_TOKEN})\s*(?:through|thru|to|-|–|—)\s*(?P<end>{_DATE_TOKEN})",
    re.IGNORECASE,
)
_CLOSING_DATE_RE = re.compile(
    rf"(?:closing\s+date|statement\s+closing\s+date|statement\s+date)\s*[:\-]?\s*(?P<dt>{_DATE_TOKEN})",
    re.IGNORECASE,
)


def _parse_text_date(raw: str) -> Optional[datetime.date]:
    s = " ".join((raw or "").strip().split())
    if not s:
        return None
    dt = _parse_any_date(s)
    if dt is not None:
        return dt
    # Strip trailing period on abbreviated month names (e.g. "Jan. 1, 2026")
    s_clean = re.sub(r"\b([A-Za-z]{3,4})\.\s+", r"\1 ", s)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.datetime.strptime(s_clean, fmt).date()
        except ValueError:
            continue
    return None


def _extract_statement_period(full_text: str) -> Tuple[Optional[str], Optional[str]]:
    for m in _PERIOD_RANGE_RE.finditer(full_text or ""):
        d1 = _parse_text_date(m.group("start"))
        d2 = _parse_text_date(m.group("end"))
        if d1 is not None and d2 is not None and d1 <= d2:
            # Sanity bound: statement period should be <= 370 days
            if (d2 - d1).days <= 370:
                return d1.isoformat(), d2.isoformat()
    m_close = _CLOSING_DATE_RE.search(full_text or "")
    if m_close:
        d_end = _parse_text_date(m_close.group("dt"))
        if d_end is not None:
            return None, d_end.isoformat()
    return None, None


_MONEY_TOKEN_RE = r"[+-]?\$?\s*\(?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?-?"


def _parse_pdf_money(raw: str) -> Tuple[Optional[Decimal], str]:
    s = (raw or "").strip()
    if s.endswith("-") and not s.startswith("-"):
        s = "-" + s[:-1].strip()
    return _parse_money_cell(s, allow_blank=False)

_OPENING_BAL_PATTERNS = (
    re.compile(
        rf"(?:beginning|opening|previous)\s+balance(?:\s+(?:on|as\s+of)\s+[^\n:$]{{1,32}})?\s*[:\-]?\s*(?P<amt>{_MONEY_TOKEN_RE})",
        re.IGNORECASE,
    ),
)
_CLOSING_BAL_PATTERNS = (
    re.compile(
        rf"(?:ending|closing|new)\s+balance(?:\s+(?:on|as\s+of)\s+[^\n:$]{{1,32}})?\s*[:\-]?\s*(?P<amt>{_MONEY_TOKEN_RE})",
        re.IGNORECASE,
    ),
)


def _extract_balances(full_text: str) -> Tuple[Optional[int], Optional[int]]:
    opening_cents: Optional[int] = None
    closing_cents: Optional[int] = None
    text = full_text or ""

    for pat in _OPENING_BAL_PATTERNS:
        m = pat.search(text)
        if m:
            val, st = _parse_pdf_money(m.group("amt"))
            if val is not None and st == "ok":
                opening_cents = _dec_to_cents(val)
                break

    for pat in _CLOSING_BAL_PATTERNS:
        m = pat.search(text)
        if m:
            val, st = _parse_pdf_money(m.group("amt"))
            if val is not None and st == "ok":
                closing_cents = _dec_to_cents(val)
                break

    return opening_cents, closing_cents


def _resolve_partial_date(
    raw_date: str,
    period_start: Optional[str],
    period_end: Optional[str],
) -> Optional[datetime.date]:
    s = (raw_date or "").strip()
    if not s:
        return None
    full = _parse_text_date(s)
    if full is not None:
        return full

    # Handle MM/DD (very common in Chase, BofA, Wells Fargo, Amex statements)
    m = re.match(r"^(\d{1,2})/(\d{1,2})$", s)
    if not m:
        return None
    month = int(m.group(1))
    day = int(m.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None

    ref_start = datetime.date.fromisoformat(period_start) if period_start else None
    ref_end = datetime.date.fromisoformat(period_end) if period_end else None

    if ref_start and ref_end:
        if ref_start.year == ref_end.year:
            year = ref_start.year
        else:
            # Year-boundary rollover (e.g., Dec 15, 2025 -> Jan 14, 2026)
            year = ref_start.year if month >= ref_start.month else ref_end.year
    elif ref_end:
        year = ref_end.year
    elif ref_start:
        year = ref_start.year
    else:
        year = datetime.date.today().year

    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


_SKIP_LINE_PREFIXES = (
    "beginning balance",
    "opening balance",
    "previous balance",
    "ending balance",
    "closing balance",
    "new balance",
    "total deposits",
    "total withdrawals",
    "total additions",
    "total subtractions",
    "total purchases",
    "total payments",
    "total credits",
    "total debits",
    "total fees",
    "subtotal",
    "page ",
    "statement period",
    "account number",
)

_SECTION_INFLOW_RE = re.compile(
    r"\b(?:deposits\s+and\s+additions|deposits|additions|credits|payments\s+and\s+credits|refunds)\b",
    re.IGNORECASE,
)
_SECTION_OUTFLOW_RE = re.compile(
    r"\b(?:withdrawals|subtractions|electronic\s+withdrawals|atm\s*&\s*debit|checks\s+paid|"
    r"purchases|charges|debits|fees|other\s+withdrawals|card\s+purchases)\b",
    re.IGNORECASE,
)


def _detect_section_sign(line_text: str) -> Optional[str]:
    low = " ".join((line_text or "").strip().lower().split())
    if not low or len(low) > 80:
        return None
    # Section headings do not start with a transaction date or end with a dollar amount
    if re.match(r"^\d{1,2}/\d{1,2}", low):
        return None
    if re.search(r"\d+\.\d{2}\s*$", low):
        return None
    if _SECTION_INFLOW_RE.search(low) and not _SECTION_OUTFLOW_RE.search(low):
        return "inflow"
    if _SECTION_OUTFLOW_RE.search(low) and not _SECTION_INFLOW_RE.search(low):
        return "outflow"
    return None


def _is_summary_or_header_line(desc: str) -> bool:
    low = " ".join((desc or "").strip().lower().split())
    if not low:
        return True
    for pref in _SKIP_LINE_PREFIXES:
        if low.startswith(pref):
            return True
    if low in ("date", "description", "amount", "balance", "totals", "total"):
        return True
    return False


def _normalize_signed_cents(
    raw_cents: int,
    raw_amt_text: str,
    *,
    section_sign: Optional[str],
    account_kind: str,
    sign_convention: str,
    detected_bank: str,
) -> int:
    """
    Normalize a parsed PDF amount into LocalCPA's universal cash-flow sign convention:
      - signed_cents < 0 : outflow / spend / card purchase / fee
      - signed_cents > 0 : inflow / deposit / refund / card payment
    """
    txt = (raw_amt_text or "").strip()
    has_explicit_neg = txt.startswith("-") or txt.endswith("-") or (txt.startswith("(") and txt.endswith(")"))
    has_explicit_pos = txt.startswith("+")

    if section_sign == "inflow":
        return abs(raw_cents)
    if section_sign == "outflow":
        return -abs(raw_cents)

    if has_explicit_neg or has_explicit_pos:
        # Respect explicit sign_convention; only flip explicit signs on credit cards
        # when sign_convention is positive_outflow (charges positive, payments negative).
        if account_kind == "credit_card" and sign_convention == "positive_outflow":
            return -raw_cents
        return raw_cents

    # Unsigned positive amount with no section header
    if account_kind == "credit_card" or sign_convention == "positive_outflow":
        return -abs(raw_cents)
    return raw_cents


def _extract_rows_from_table(
    table: List[List[Optional[str]]],
    page_num: int,
    *,
    period_start: Optional[str],
    period_end: Optional[str],
    account_kind: str,
    sign_convention: str,
    detected_bank: str,
) -> List[Dict[str, Any]]:
    """Extract normalized transaction rows from a single pdfplumber table."""
    if not table or len(table) < 2:
        return []

    # Identify header row (first non-empty row with date/amount/deposit/withdrawal labels)
    header_idx: Optional[int] = None
    col_date: Optional[int] = None
    col_desc: Optional[int] = None
    col_amt: Optional[int] = None
    col_inflow: Optional[int] = None
    col_outflow: Optional[int] = None

    for idx, row in enumerate(table[:3]):
        cells = [" ".join((c or "").strip().lower().split()) for c in row]
        d_i = next((i for i, c in enumerate(cells) if "date" in c), None)
        if d_i is None:
            continue
        desc_i = next(
            (i for i, c in enumerate(cells) if any(k in c for k in ("description", "transaction", "merchant", "payee", "details"))),
            None,
        )
        in_i = next(
            (i for i, c in enumerate(cells) if any(k in c for k in ("deposit", "addition", "credit", "inflow"))),
            None,
        )
        out_i = next(
            (
                i
                for i, c in enumerate(cells)
                if i != in_i and any(k in c for k in ("withdrawal", "subtraction", "debit", "charge", "outflow"))
            ),
            None,
        )
        amt_i = next(
            (i for i, c in enumerate(cells) if "amount" in c and i not in (in_i, out_i)),
            None,
        )
        if amt_i is not None or (in_i is not None and out_i is not None):
            header_idx = idx
            col_date = d_i
            col_desc = desc_i
            col_amt = amt_i
            col_inflow = in_i
            col_outflow = out_i
            break

    if header_idx is None or col_date is None:
        return []

    rows_out: List[Dict[str, Any]] = []
    for raw_row in table[header_idx + 1 :]:
        if not raw_row or col_date >= len(raw_row):
            continue
        date_cell = (raw_row[col_date] or "").strip()
        dt = _resolve_partial_date(date_cell, period_start, period_end)
        if dt is None:
            continue

        desc_cell = ""
        if col_desc is not None and col_desc < len(raw_row):
            desc_cell = " ".join((raw_row[col_desc] or "").strip().split())
        if _is_summary_or_header_line(desc_cell):
            continue

        signed_cents: Optional[int] = None
        if col_inflow is not None and col_outflow is not None:
            in_raw = (raw_row[col_inflow] or "").strip() if col_inflow < len(raw_row) else ""
            out_raw = (raw_row[col_outflow] or "").strip() if col_outflow < len(raw_row) else ""
            in_val, in_st = _parse_money_cell(in_raw, allow_blank=True)
            out_val, out_st = _parse_money_cell(out_raw, allow_blank=True)
            if in_st == "error" or out_st == "error":
                continue
            if in_st == "blank" and out_st == "blank":
                continue
            assert in_val is not None and out_val is not None
            in_cents = abs(_dec_to_cents(in_val))
            out_cents = abs(_dec_to_cents(out_val))
            if in_cents == 0 and out_cents == 0:
                continue
            signed_cents = in_cents - out_cents
        elif col_amt is not None and col_amt < len(raw_row):
            amt_raw = (raw_row[col_amt] or "").strip()
            amt_val, amt_st = _parse_pdf_money(amt_raw)
            if amt_val is None or amt_st != "ok":
                continue
            signed_cents = _normalize_signed_cents(
                _dec_to_cents(amt_val),
                amt_raw,
                section_sign=None,
                account_kind=account_kind,
                sign_convention=sign_convention,
                detected_bank=detected_bank,
            )

        if signed_cents is not None:
            rows_out.append(
                {
                    "iso_date": dt.isoformat(),
                    "raw_description": desc_cell,
                    "signed_cents": signed_cents,
                    "source_page": page_num,
                }
            )
    return rows_out


# Line pattern: <date> <description> <amount> [optional trailing running balance]
_TXN_LINE_RE = re.compile(
    rf"^(?P<dt>\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?)\s+"
    rf"(?P<rest>.+?)\s+"
    rf"(?P<amt>{_MONEY_TOKEN_RE})"
    rf"(?:\s+(?P<bal>{_MONEY_TOKEN_RE}))?$"
)


def _extract_rows_from_text_lines(
    page_text: str,
    page_num: int,
    *,
    period_start: Optional[str],
    period_end: Optional[str],
    account_kind: str,
    sign_convention: str,
    detected_bank: str,
    section_sign: Optional[str],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    rows_out: List[Dict[str, Any]] = []
    cur_section = section_sign

    for raw_line in (page_text or "").splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue

        sec = _detect_section_sign(line)
        if sec is not None:
            cur_section = sec
            continue

        m = _TXN_LINE_RE.match(line)
        if not m:
            continue

        dt = _resolve_partial_date(m.group("dt"), period_start, period_end)
        if dt is None:
            continue

        desc = m.group("rest").strip()
        if _is_summary_or_header_line(desc):
            continue

        amt_raw = m.group("amt").strip()
        amt_val, amt_st = _parse_pdf_money(amt_raw)
        if amt_val is None or amt_st != "ok":
            continue

        signed_cents = _normalize_signed_cents(
            _dec_to_cents(amt_val),
            amt_raw,
            section_sign=cur_section,
            account_kind=account_kind,
            sign_convention=sign_convention,
            detected_bank=detected_bank,
        )
        rows_out.append(
            {
                "iso_date": dt.isoformat(),
                "raw_description": desc,
                "signed_cents": signed_cents,
                "source_page": page_num,
            }
        )
    return rows_out, cur_section


def parse_bank_statement_pdf(
    pdf_bytes: bytes,
    *,
    bank_hint: str = "auto",
    sign_convention: str = "positive_inflow",
    account_kind: str = "checking",
) -> Dict[str, Any]:
    """
    Parse a digital text PDF bank or credit-card statement into normalized rows
    with `source_page` provenance, statement period, and extracted opening/closing balances.
    """
    validate_pdf_bytes(pdf_bytes)
    hint = (bank_hint or "auto").strip().lower()
    if hint not in SUPPORTED_PDF_BANKS:
        raise ValueError(f"Unsupported bank_hint {bank_hint!r}; expected one of {sorted(SUPPORTED_PDF_BANKS)}.")

    pdfplumber = _require_pdfplumber()

    page_texts: List[Tuple[int, str, List[List[List[Optional[str]]]]]] = []
    with pdfplumber.open(io.BytesIO(bytes(pdf_bytes))) as pdf:
        for idx, page in enumerate(pdf.pages, start=1):
            txt = page.extract_text() or ""
            tables = page.extract_tables() or []
            page_texts.append((idx, txt, tables))

    full_text = "\n".join(txt for _, txt, _ in page_texts).strip()
    if not full_text:
        raise ValueError(
            "No extractable digital text found in PDF. Scanned/image-only PDFs are not supported in v0.4; "
            "export a CSV or digital PDF statement."
        )

    detected_bank = _detect_bank_from_text(full_text) if hint == "auto" else hint
    period_start, period_end = _extract_statement_period(full_text)
    opening_cents, closing_cents = _extract_balances(full_text)

    parsed_rows: List[Dict[str, Any]] = []
    cur_section: Optional[str] = None

    for page_num, txt, tables in page_texts:
        page_table_rows: List[Dict[str, Any]] = []
        for tbl in tables:
            page_table_rows.extend(
                _extract_rows_from_table(
                    tbl,
                    page_num,
                    period_start=period_start,
                    period_end=period_end,
                    account_kind=account_kind,
                    sign_convention=sign_convention,
                    detected_bank=detected_bank,
                )
            )
        if page_table_rows:
            parsed_rows.extend(page_table_rows)
        else:
            text_rows, cur_section = _extract_rows_from_text_lines(
                txt,
                page_num,
                period_start=period_start,
                period_end=period_end,
                account_kind=account_kind,
                sign_convention=sign_convention,
                detected_bank=detected_bank,
                section_sign=cur_section,
            )
            parsed_rows.extend(text_rows)

    if not parsed_rows:
        raise ValueError(
            f"Could not extract any transaction rows from PDF (detected bank: {detected_bank}). "
            "Verify the PDF is a digital bank/card statement or import the bank CSV instead."
        )

    for row_idx, r in enumerate(parsed_rows, start=1):
        r["row_num"] = row_idx

    return {
        "detected_bank": detected_bank,
        "page_count": len(page_texts),
        "period_start": period_start,
        "period_end": period_end,
        "opening_balance_cents": opening_cents,
        "closing_balance_cents": closing_cents,
        "rows": parsed_rows,
    }


def import_bank_pdf(
    slug: str,
    bank_account_id: int,
    pdf_bytes: bytes,
    filename: str = "statement.pdf",
    *,
    opening_balance_cents: Optional[int] = None,
    closing_balance_cents: Optional[int] = None,
    period_start: Optional[str] = None,
    period_end: Optional[str] = None,
    bank_hint: str = "auto",
    run_transfer_pairing: bool = True,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Import a digital PDF bank or credit-card statement into a client workspace using
    the exact same integer-cent tie-out, continuity, duplicate-ordinal, waterfall,
    and transfer-pairing pipeline as `import_bank_csv()`.
    """
    acct_id = strict_int(bank_account_id, "bank_account_id")
    if (opening_balance_cents is None) != (closing_balance_cents is None):
        raise ValueError("Provide both opening_balance_cents and closing_balance_cents together.")
    if opening_balance_cents is not None:
        if isinstance(opening_balance_cents, bool) or not isinstance(opening_balance_cents, int):
            raise ValueError("opening_balance_cents must be an integer (exact cents).")
        if isinstance(closing_balance_cents, bool) or not isinstance(closing_balance_cents, int):
            raise ValueError("closing_balance_cents must be an integer (exact cents).")

    p_start_arg = validate_iso_date(period_start, "period_start") if period_start is not None else None
    p_end_arg = validate_iso_date(period_end, "period_end") if period_end is not None else None
    if p_start_arg is not None and p_end_arg is not None and p_start_arg > p_end_arg:
        raise ValueError(f"period_start ({p_start_arg}) cannot be after period_end ({p_end_arg}).")

    validate_pdf_bytes(pdf_bytes)

    # Read bank account metadata strictly before any DB mutation or file storage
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

    parsed = parse_bank_statement_pdf(
        pdf_bytes,
        bank_hint=bank_hint,
        sign_convention=bank_acct["sign_convention"],
        account_kind=bank_acct["kind"],
    )

    eff_opening = (
        opening_balance_cents
        if opening_balance_cents is not None
        else parsed["opening_balance_cents"]
    )
    eff_closing = (
        closing_balance_cents
        if closing_balance_cents is not None
        else parsed["closing_balance_cents"]
    )
    # Require both opening and closing if only one was extracted
    if (eff_opening is None) != (eff_closing is None):
        eff_opening = None
        eff_closing = None

    eff_p_start = p_start_arg if p_start_arg is not None else parsed["period_start"]
    eff_p_end = p_end_arg if p_end_arg is not None else parsed["period_end"]

    res = _ingest_parsed_statement_rows(
        slug,
        bank_acct,
        parsed["rows"],
        bytes(pdf_bytes),
        filename,
        mime_type="application/pdf",
        parser_version=PDF_PARSER_VERSION,
        opening_balance_cents=eff_opening,
        closing_balance_cents=eff_closing,
        period_start=eff_p_start,
        period_end=eff_p_end,
        effective_col_map=None,
        save_column_map=False,
        format_meta={
            "effective_sign_convention": bank_acct["sign_convention"],
            "detected_format": f"pdf_{parsed['detected_bank']}",
            "preamble_lines_stripped": 0,
            "skipped_non_posted_rows": 0,
        },
        run_transfer_pairing=run_transfer_pairing,
        data_dir=data_dir,
    )
    res["detected_bank"] = parsed["detected_bank"]
    res["page_count"] = parsed["page_count"]
    res["extracted_opening_cents"] = parsed["opening_balance_cents"]
    res["extracted_closing_cents"] = parsed["closing_balance_cents"]
    res["extracted_period_start"] = parsed["period_start"]
    res["extracted_period_end"] = parsed["period_end"]
    return res
