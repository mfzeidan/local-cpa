"""
QuickBooks Desktop (`.iif`) & QuickBooks Online (QBO Journal Entry CSV) exporters
for LocalCPA.

Non-negotiable invariants:
- Pure Python stdlib only (zero third-party dependencies).
- Exact integer-cent / `Decimal` math (zero floating-point drift).
- Strictly read-only SQLite access (`open_workspace_ledger_ro`).
- Exports posted, non-reversed journal entries only (excluding both reversal
  entries and original entries that have been reversed).
- Verifies every exported journal entry balances to `$0.00` (`Σ debits == Σ credits`).
- Sanitizes tabs/newlines/control chars in `.iif` fields and neutralizes CSV
  formula-injection prefixes (`=`, `+`, `-`, `@`, `\\t`, `\\r`) in QBO CSV cells.
"""
from __future__ import annotations

import csv
import datetime
import io
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import _csv_safe_cell, validate_iso_date
from .schema_smb import has_smb_schema
from .workspaces import (
    get_workspace,
    get_workspace_fiscal_period,
    open_workspace_ledger_ro,
)

_IIF_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _iif_safe_cell(val: Any) -> str:
    """Sanitize a string for QuickBooks Desktop `.iif` tab-delimited output."""
    if val is None:
        return ""
    cleaned = _IIF_CTRL_RE.sub(" ", str(val))
    collapsed = " ".join(cleaned.split()).strip()
    if '"' in collapsed:
        return '"' + collapsed.replace('"', '""') + '"'
    return collapsed


_QB_NAME_ACCT_TYPES = frozenset(
    {"EXPENSE", "EXPENDITURE", "OFU", "REVENUE", "CONTRA_REVENUE", "OFS"}
)


def _line_accepts_qb_name(acct_type: str, account_name: str) -> bool:
    """Only stamp vendor/customer NAME on expense, income, AR, or AP lines (not bank, card, or equity)."""
    at = (acct_type or "").upper()
    if at in _QB_NAME_ACCT_TYPES:
        return True
    name_low = (account_name or "").strip().lower()
    if at == "ASSET" and (
        "receivable" in name_low or name_low == "ar" or name_low.startswith("a/r")
    ):
        return True
    if at == "LIABILITY" and (
        "accounts payable" in name_low or name_low == "ap" or name_low.startswith("a/p")
    ):
        return True
    return False


def _iso_to_qb_date(iso_date: str) -> str:
    """Format a validated `YYYY-MM-DD` date as `MM/DD/YYYY` for QuickBooks."""
    d = datetime.date.fromisoformat(iso_date)
    return d.strftime("%m/%d/%Y")


def _resolve_date_bounds(
    slug: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[str]]:
    sdate = validate_iso_date(start_date, "start_date") if start_date is not None else None
    edate = validate_iso_date(end_date, "end_date") if end_date is not None else None
    if sdate is None and edate is None and tax_year is not None:
        ws = get_workspace(slug, data_dir=data_dir)
        sdate, edate = get_workspace_fiscal_period(ws, tax_year=tax_year)
    if sdate is not None and edate is not None and sdate > edate:
        raise ValueError(f"start_date ({sdate}) must be on or before end_date ({edate}).")
    return sdate, edate


def _load_non_reversed_entries(
    slug: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Load posted, non-reversed journal entries with their account-joined lines and
    optional linked vendor name. Strictly read-only.
    """
    sdate, edate = _resolve_date_bounds(
        slug,
        start_date=start_date,
        end_date=end_date,
        tax_year=tax_year,
        data_dir=data_dir,
    )

    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        where_clauses = [
            "je.reverses_entry_id IS NULL",
            "NOT EXISTS (SELECT 1 FROM journal_entries rev WHERE rev.reverses_entry_id = je.id)",
        ]
        params: List[Any] = []
        if sdate is not None:
            where_clauses.append("je.entry_date >= ?")
            params.append(sdate)
        if edate is not None:
            where_clauses.append("je.entry_date <= ?")
            params.append(edate)

        where_sql = " AND ".join(where_clauses)
        entry_rows = con.execute(
            f"""
            SELECT je.id, je.entry_date, je.fund_code, je.description, je.reference
            FROM journal_entries je
            WHERE {where_sql}
            ORDER BY je.entry_date ASC, je.id ASC
            """,
            params,
        ).fetchall()

        if not entry_rows:
            return []

        entry_ids = [int(r["id"]) for r in entry_rows]
        lines_by_entry: Dict[int, List[Dict[str, Any]]] = {}
        vendor_by_entry: Dict[int, str] = {}

        for i in range(0, len(entry_ids), 500):
            chunk = entry_ids[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)

            line_rows = con.execute(
                f"""
                SELECT jl.id, jl.entry_id, jl.account_code, a.name AS account_name,
                       a.acct_type AS acct_type,
                       jl.debit_cents, jl.credit_cents, jl.memo
                FROM journal_lines jl
                JOIN accounts a ON a.code = jl.account_code
                WHERE jl.entry_id IN ({placeholders})
                ORDER BY jl.entry_id ASC, jl.id ASC
                """,
                chunk,
            ).fetchall()

            for lr in line_rows:
                lines_by_entry.setdefault(int(lr["entry_id"]), []).append(
                    {
                        "id": int(lr["id"]),
                        "account_code": str(lr["account_code"]),
                        "account_name": str(lr["account_name"]),
                        "acct_type": str(lr["acct_type"] or ""),
                        "debit_cents": int(lr["debit_cents"]),
                        "credit_cents": int(lr["credit_cents"]),
                        "memo": str(lr["memo"] or ""),
                    }
                )

            if smb:
                v_rows = con.execute(
                    f"""
                    SELECT el.entry_id, v.name AS vendor_name
                    FROM entry_links el
                    JOIN vendors v ON v.id = el.vendor_id
                    WHERE el.entry_id IN ({placeholders})
                      AND el.vendor_id IS NOT NULL
                    ORDER BY el.id ASC
                    """,
                    chunk,
                ).fetchall()
                for vr in v_rows:
                    eid = int(vr["entry_id"])
                    if eid not in vendor_by_entry and vr["vendor_name"]:
                        vendor_by_entry[eid] = str(vr["vendor_name"])

        out: List[Dict[str, Any]] = []
        for er in entry_rows:
            eid = int(er["id"])
            lines = lines_by_entry.get(eid, [])
            if len(lines) < 2:
                raise ValueError(
                    f"Journal entry #{eid} has fewer than 2 lines ({len(lines)}); cannot export."
                )
            dr_sum = sum(ln["debit_cents"] for ln in lines)
            cr_sum = sum(ln["credit_cents"] for ln in lines)
            if dr_sum != cr_sum:
                raise ValueError(
                    f"Journal entry #{eid} is out of balance: debits={dr_sum} cents != credits={cr_sum} cents."
                )
            out.append(
                {
                    "id": eid,
                    "entry_date": str(er["entry_date"]),
                    "fund_code": str(er["fund_code"]),
                    "description": str(er["description"] or ""),
                    "reference": str(er["reference"] or ""),
                    "vendor_name": vendor_by_entry.get(eid, ""),
                    "lines": lines,
                }
            )
        return out
    finally:
        con.close()


def export_qbd_iif(
    slug: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> str:
    """
    Export posted, non-reversed journal entries in QuickBooks Desktop `.iif`
    tab-delimited General Journal format (`!TRNS`, `!SPL`, `!ENDTRNS`).

    Signed amounts follow the QuickBooks `.iif` convention: positive for debits,
    negative for credits, formatted to exact 2 decimal places with `Decimal`.
    Each journal entry block is verified to sum to `Decimal('0.00')`.
    """
    entries = _load_non_reversed_entries(
        slug,
        start_date=start_date,
        end_date=end_date,
        tax_year=tax_year,
        data_dir=data_dir,
    )

    out_lines: List[str] = [
        "\t".join(["!TRNS", "TRNSID", "TRNSTYPE", "DATE", "ACCNT", "NAME", "AMOUNT", "DOCNUM", "MEMO"]),
        "\t".join(["!SPL", "SPLID", "TRNSTYPE", "DATE", "ACCNT", "NAME", "AMOUNT", "DOCNUM", "MEMO"]),
        "!ENDTRNS",
    ]

    for entry in entries:
        qb_date = _iso_to_qb_date(entry["entry_date"])
        docnum = _iif_safe_cell(entry["reference"] or f"JE-{entry['id']}")
        vendor_name = _iif_safe_cell(entry["vendor_name"])
        entry_desc = _iif_safe_cell(entry["description"])

        running_dec = Decimal("0.00")
        for idx, ln in enumerate(entry["lines"]):
            signed_cents = int(ln["debit_cents"]) - int(ln["credit_cents"])
            amt_dec = (Decimal(signed_cents) / Decimal("100")).quantize(Decimal("0.01"))
            running_dec += amt_dec
            row_tag = "TRNS" if idx == 0 else "SPL"
            row_id = str(entry["id"]) if idx == 0 else str(ln["id"])
            accnt = _iif_safe_cell(ln["account_name"])
            memo = _iif_safe_cell(ln["memo"]) or entry_desc
            line_name = (
                vendor_name
                if vendor_name and _line_accepts_qb_name(ln.get("acct_type", ""), ln["account_name"])
                else ""
            )
            out_lines.append(
                "\t".join(
                    [
                        row_tag,
                        row_id,
                        "GENERAL JOURNAL",
                        qb_date,
                        accnt,
                        line_name,
                        f"{amt_dec:.2f}",
                        docnum,
                        memo,
                    ]
                )
            )
        if running_dec != Decimal("0.00"):
            raise ValueError(
                f"IIF export balance check failed for journal entry #{entry['id']}: sum={running_dec}"
            )
        out_lines.append("ENDTRNS")

    return "\n".join(out_lines) + "\n"


def export_qbo_journal_csv(
    slug: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> str:
    """
    Export posted, non-reversed journal entries in QuickBooks Online (QBO)
    Journal Entry batch import CSV format:
      `*JournalNo,*JournalDate,*AccountName,*Debits,*Credits,Description,Name`

    Exact 2-decimal amounts (`Decimal`), balanced per journal entry, with
    CSV formula-injection neutralization via `_csv_safe_cell`.
    """
    entries = _load_non_reversed_entries(
        slug,
        start_date=start_date,
        end_date=end_date,
        tax_year=tax_year,
        data_dir=data_dir,
    )

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "*JournalNo",
            "*JournalDate",
            "*AccountName",
            "*Debits",
            "*Credits",
            "Description",
            "Name",
        ]
    )

    for entry in entries:
        journal_no = _csv_safe_cell(f"JE-{entry['id']}")
        qb_date = _iso_to_qb_date(entry["entry_date"])
        vendor_cell = _csv_safe_cell(entry["vendor_name"])
        entry_desc = entry["description"]

        dr_dec_sum = Decimal("0.00")
        cr_dec_sum = Decimal("0.00")
        for ln in entry["lines"]:
            dr_cents = int(ln["debit_cents"])
            cr_cents = int(ln["credit_cents"])
            dr_dec = (Decimal(dr_cents) / Decimal("100")).quantize(Decimal("0.01"))
            cr_dec = (Decimal(cr_cents) / Decimal("100")).quantize(Decimal("0.01"))
            dr_dec_sum += dr_dec
            cr_dec_sum += cr_dec
            dr_cell = f"{dr_dec:.2f}" if dr_cents else ""
            cr_cell = f"{cr_dec:.2f}" if cr_cents else ""
            desc_cell = _csv_safe_cell(ln["memo"] or entry_desc)
            acct_cell = _csv_safe_cell(ln["account_name"])
            line_name = (
                vendor_cell
                if vendor_cell and _line_accepts_qb_name(ln.get("acct_type", ""), ln["account_name"])
                else ""
            )
            writer.writerow(
                [
                    journal_no,
                    qb_date,
                    acct_cell,
                    dr_cell,
                    cr_cell,
                    desc_cell,
                    line_name,
                ]
            )
        if dr_dec_sum != cr_dec_sum:
            raise ValueError(
                f"QBO CSV export balance check failed for journal entry #{entry['id']}: "
                f"debits={dr_dec_sum} != credits={cr_dec_sum}"
            )

    return buf.getvalue()
