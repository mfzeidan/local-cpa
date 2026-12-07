"""
Pure-stdlib OpenXML (`.xlsx`) CPA Workpaper Workbook Exporter for LocalCPA.

Zero third-party dependencies (`zipfile` + `xml.sax.saxutils` only).
Produces deterministic, formula-enabled ECMA-376 `.xlsx` workbooks with:
  - Exact `Decimal` numeric amounts (`cents / 100`, never binary `float`)
  - Live Excel `SUM(...)` and `$0.00` balance-sheet tie-out formulas (`<f>...</f><v>...</v>`)
  - Inline string escaping + CSV/Excel formula-prefix neutralization on untrusted text
  - Fixed ZipInfo timestamps `(tax_year, 12, 31, 0, 0, 0)` for byte-for-byte reproducibility
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import io
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from xml.sax.saxutils import escape as _xml_escape
import zipfile

from .ledger import verify_chain
from .reports import (
    balance_sheet,
    cash_flow_direct,
    entity_lead_sheet,
    format_source_citation,
    general_ledger_detail,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from .reconcile import adjusted_statement_closing_cents, list_reconciliations
from .tax_1099 import compute_1099_nec_worksheet
from .tax_tables import SUPPORTED_TAX_YEARS, canonical_template_name
from .workspaces import (
    _chmod_0600,
    get_workspace,
    get_workspace_fiscal_period,
    resolve_workspace_paths,
)

# Strip XML 1.0 illegal control characters (0x00-0x08, 0x0B, 0x0C, 0x0E-0x1F)
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# Style indices in `xl/styles.xml`:
STYLE_DEFAULT = 0      # General text / integer
STYLE_HEADER = 1       # Bold header w/ bottom border & slate fill
STYLE_BOLD = 2         # Bold text label (totals / section headers)
STYLE_CURRENCY = 3     # $#,##0.00;($#,##0.00);"-"
STYLE_CURRENCY_BOLD = 4  # Bold $#,##0.00;($#,##0.00);"-" w/ top+double-bottom border


@dataclass(frozen=True)
class XlsxCell:
    kind: str  # "str", "cents", "int", "formula_cents", "blank"
    value: Any = ""
    formula: str = ""
    style: int = STYLE_DEFAULT


def str_cell(val: Any, *, style: int = STYLE_DEFAULT, neutralize_formula: bool = True) -> XlsxCell:
    s = _ILLEGAL_XML_CHARS_RE.sub("", str(val if val is not None else ""))
    if neutralize_formula and s:
        stripped = s.lstrip(" \t\r\n")
        if s[0] in ("=", "+", "-", "@", "\t", "\r", "\n") or (
            stripped and stripped[0] in ("=", "+", "-", "@")
        ):
            s = "'" + s
    return XlsxCell(kind="str", value=s, style=style)


def cents_cell(cents: int, *, bold: bool = False) -> XlsxCell:
    return XlsxCell(
        kind="cents",
        value=int(cents),
        style=STYLE_CURRENCY_BOLD if bold else STYLE_CURRENCY,
    )


def int_cell(val: int, *, bold: bool = False) -> XlsxCell:
    return XlsxCell(
        kind="int",
        value=int(val),
        style=STYLE_BOLD if bold else STYLE_DEFAULT,
    )


def formula_cents_cell(formula: str, cached_cents: int, *, bold: bool = True) -> XlsxCell:
    clean_f = formula.lstrip("=").strip()
    return XlsxCell(
        kind="formula_cents",
        value=int(cached_cents),
        formula=clean_f,
        style=STYLE_CURRENCY_BOLD if bold else STYLE_CURRENCY,
    )


def blank_cell() -> XlsxCell:
    return XlsxCell(kind="blank")


def _col_letter(col_idx_1based: int) -> str:
    n = int(col_idx_1based)
    chars: List[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _cents_to_dec_str(cents: int) -> str:
    val = Decimal(int(cents)) / Decimal("100")
    return f"{val:.2f}"


def _sanitize_sheet_name(name: str) -> str:
    cleaned = re.sub(r"[:\\/?*\[\]]+", "_", (name or "Sheet").strip())
    return (cleaned or "Sheet")[:31]


def _render_sheet_xml(rows: Sequence[Sequence[XlsxCell]], col_widths: Optional[Sequence[int]] = None) -> bytes:
    parts: List[str] = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    ]
    if col_widths:
        parts.append("<cols>")
        for idx, width in enumerate(col_widths, start=1):
            parts.append(f'<col min="{idx}" max="{idx}" width="{int(width)}" customWidth="1"/>')
        parts.append("</cols>")

    parts.append("<sheetData>")
    for r_idx, row in enumerate(rows, start=1):
        if not row or all(c.kind == "blank" for c in row):
            continue
        parts.append(f'<row r="{r_idx}">')
        for c_idx, cell in enumerate(row, start=1):
            if cell.kind == "blank":
                continue
            ref = f"{_col_letter(c_idx)}{r_idx}"
            s_attr = f' s="{cell.style}"' if cell.style else ""
            if cell.kind == "str":
                esc = _xml_escape(str(cell.value))
                preserve = ' xml:space="preserve"' if (str(cell.value).startswith(" ") or str(cell.value).endswith(" ") or "\n" in str(cell.value)) else ""
                parts.append(f'<c r="{ref}"{s_attr} t="inlineStr"><is><t{preserve}>{esc}</t></is></c>')
            elif cell.kind == "cents":
                parts.append(f'<c r="{ref}"{s_attr}><v>{_cents_to_dec_str(int(cell.value))}</v></c>')
            elif cell.kind == "int":
                parts.append(f'<c r="{ref}"{s_attr}><v>{int(cell.value)}</v></c>')
            elif cell.kind == "formula_cents":
                f_esc = _xml_escape(cell.formula)
                parts.append(
                    f'<c r="{ref}"{s_attr}><f>{f_esc}</f><v>{_cents_to_dec_str(int(cell.value))}</v></c>'
                )
        parts.append("</row>")
    parts.append("</sheetData></worksheet>")
    return "".join(parts).encode("utf-8")


_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="1">'
    '<numFmt numFmtId="164" formatCode="$#,##0.00;($#,##0.00);&quot;-&quot;"/>'
    "</numFmts>"
    '<fonts count="2">'
    '<font><sz val="10"/><name val="Calibri"/></font>'
    '<font><b/><sz val="10"/><name val="Calibri"/></font>'
    "</fonts>"
    '<fills count="3">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFEFF6FF"/></patternFill></fill>'
    "</fills>"
    '<borders count="3">'
    "<border><left/><right/><top/><bottom/><diagonal/></border>"
    '<border><left/><right/><top/><bottom style="thin"/><diagonal/></border>'
    '<border><left/><right/><top style="thin"/><bottom style="double"/><diagonal/></border>'
    "</borders>"
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="5">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="164" fontId="1" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1"/>'
    "</cellXfs>"
    "</styleSheet>"
).encode("utf-8")


_ROOT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
    "</Relationships>"
).encode("utf-8")


def build_xlsx_bytes(
    sheets: Sequence[Tuple[str, Sequence[Sequence[XlsxCell]], Optional[Sequence[int]]]],
    *,
    fixed_dt: Tuple[int, int, int, int, int, int] = (2026, 12, 31, 0, 0, 0),
) -> bytes:
    """Pack one or more `(sheet_name, rows, col_widths)` definitions into deterministic `.xlsx` bytes."""
    if not sheets:
        raise ValueError("At least one worksheet is required.")

    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    wb_sheets: List[str] = []
    wb_rels: List[str] = [
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    ]
    sheet_blobs: List[Tuple[str, bytes]] = []

    seen_names: set[str] = set()
    for idx, (raw_name, rows, widths) in enumerate(sheets, start=1):
        sname = _sanitize_sheet_name(raw_name)
        if sname.lower() in seen_names:
            sname = f"{sname[:28]}_{idx}"
        seen_names.add(sname.lower())

        rid = f"rId{idx}"
        ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        escaped_sname = _xml_escape(sname, {'"': "&quot;"})
        wb_sheets.append(
            f'<sheet name="{escaped_sname}" sheetId="{idx}" r:id="{rid}"/>'
        )
        wb_rels.append(
            f'<Relationship Id="{rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        sheet_blobs.append((f"xl/worksheets/sheet{idx}.xml", _render_sheet_xml(rows, widths)))

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(ct_overrides)
        + "</Types>"
    ).encode("utf-8")

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        + "".join(wb_sheets)
        + "</sheets></workbook>"
    ).encode("utf-8")

    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels)
        + "</Relationships>"
    ).encode("utf-8")

    archive_members: List[Tuple[str, bytes]] = [
        ("[Content_Types].xml", content_types_xml),
        ("_rels/.rels", _ROOT_RELS_XML),
        ("xl/workbook.xml", workbook_xml),
        ("xl/_rels/workbook.xml.rels", workbook_rels_xml),
        ("xl/styles.xml", _STYLES_XML),
        *sheet_blobs,
    ]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc_path, payload in archive_members:
            zi = zipfile.ZipInfo(filename=arc_path, date_time=fixed_dt)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o600 << 16
            zf.writestr(zi, payload)
    return buf.getvalue()


def render_workpapers_xlsx_bytes(
    *,
    ws: Dict[str, Any],
    tax_year: int,
    chain: Dict[str, Any],
    readiness_verdict: str,
    readiness_reasons: Sequence[str],
    lead: Dict[str, Any],
    pnl: Dict[str, Any],
    bs: Dict[str, Any],
    cf: Dict[str, Any],
    ws_1099: Dict[str, Any],
    reconciliations: Sequence[Dict[str, Any]],
    gl_lines: Optional[Sequence[Dict[str, Any]]] = None,
) -> bytes:
    """Build the live-formula CPA Workpaper `.xlsx` workbook from deterministic payloads."""
    yr = int(tax_year)
    bridge = lead.get("book_to_tax_bridge") or {}
    tax_net_cents = int(
        lead.get("tax_net_income_cents")
        if lead.get("tax_net_income_cents") is not None
        else lead.get("line_31_tentative_profit_cents", 0)
    )

    # 1. Cover & Integrity Summary
    cover_rows: List[List[XlsxCell]] = [
        [str_cell("Field", style=STYLE_HEADER, neutralize_formula=False), str_cell("Value / Amount", style=STYLE_HEADER, neutralize_formula=False)],
        [str_cell("Client Name", style=STYLE_BOLD, neutralize_formula=False), str_cell(ws.get("display_name", ws.get("slug", "")))],
        [str_cell("Workspace Slug", neutralize_formula=False), str_cell(ws.get("slug", ""))],
        [str_cell("Tax Year", neutralize_formula=False), int_cell(yr)],
        [str_cell("Tax Form / Template", neutralize_formula=False), str_cell(lead.get("form") or ws.get("template", ""))],
        [str_cell("Close Readiness Verdict", style=STYLE_BOLD, neutralize_formula=False), str_cell(readiness_verdict, style=STYLE_BOLD)],
        [str_cell("Open Blockers", neutralize_formula=False), str_cell(", ".join(readiness_reasons) if readiness_reasons else "None")],
        [str_cell("Ledger Hash Chain Valid", neutralize_formula=False), str_cell("YES" if chain.get("valid") else "NO")],
        [str_cell("Ledger Head SHA-256", neutralize_formula=False), str_cell(chain.get("head_hash", "GENESIS"))],
        [blank_cell()],
        [str_cell("M-1 Book-to-Tax Bridge", style=STYLE_HEADER, neutralize_formula=False), str_cell("Amount", style=STYLE_HEADER, neutralize_formula=False)],
        [str_cell("Book Net Income", neutralize_formula=False), cents_cell(int(bridge.get("book_net_income_cents", 0)))],
        [str_cell("50% Meals Disallowance (IRC § 274(n))", neutralize_formula=False), cents_cell(int(bridge.get("meals_50pct_disallowed_cents", 0)))],
        [str_cell("Nondeductible Penalties (IRC § 162(f))", neutralize_formula=False), cents_cell(int(bridge.get("nondeductible_penalties_cents", 0)))],
        [str_cell("Other M-1 Adjustments", neutralize_formula=False), cents_cell(int(bridge.get("other_disallowed_cents", 0)))],
        [
            str_cell("Tax Return Net Income (M-1 Formula)", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell("SUM(B12:B15)", tax_net_cents, bold=True),
        ],
    ]

    # 2. Tax Lead Sheet
    lead_rows: List[List[XlsxCell]] = [
        [
            str_cell("Form Line", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Section", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Line Description", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Book Amount", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("M-1 Disallowed", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Tax Return Amount", style=STYLE_HEADER, neutralize_formula=False),
        ]
    ]
    raw_lead_lines = lead.get("all_lines") or lead.get("lines") or []
    for ln in raw_lead_lines:
        lead_rows.append(
            [
                str_cell(ln.get("form_line") or ln.get("line") or ""),
                str_cell(ln.get("part") or ""),
                str_cell(ln.get("label") or ""),
                cents_cell(int(ln.get("book_cents", 0))),
                cents_cell(int(ln.get("disallowed_cents", 0))),
                cents_cell(int(ln.get("tax_cents", 0))),
            ]
        )
    lead_rows.append(
        [
            str_cell("NET", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Summary", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Tax Return Net Profit / Ordinary Income", style=STYLE_BOLD, neutralize_formula=False),
            cents_cell(int(bridge.get("book_net_income_cents", 0)), bold=True),
            cents_cell(
                int(bridge.get("meals_50pct_disallowed_cents", 0))
                + int(bridge.get("nondeductible_penalties_cents", 0))
                + int(bridge.get("other_disallowed_cents", 0)),
                bold=True,
            ),
            cents_cell(tax_net_cents, bold=True),
        ]
    )

    # 3. Profit & Loss (Book vs. Tax with live SUM formulas)
    pnl_rows: List[List[XlsxCell]] = [
        [
            str_cell("Account", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Section", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Account Name", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Book Amount", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Tax Amount", style=STYLE_HEADER, neutralize_formula=False),
        ]
    ]
    inc_items = pnl.get("income") or []
    inc_start = len(pnl_rows) + 1
    for a in inc_items:
        pnl_rows.append(
            [
                str_cell(a["account_code"]),
                str_cell("Income", neutralize_formula=False),
                str_cell(a["account_name"]),
                cents_cell(int(a["book_cents"])),
                cents_cell(int(a["tax_deductible_cents"])),
            ]
        )
    inc_end = len(pnl_rows)
    inc_total_row = len(pnl_rows) + 1
    pnl_rows.append(
        [
            blank_cell(),
            str_cell("Total", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Total Income", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell(f"SUM(D{inc_start}:D{inc_end})", int(pnl.get("total_income_cents", 0)))
            if inc_items
            else cents_cell(0, bold=True),
            formula_cents_cell(f"SUM(E{inc_start}:E{inc_end})", int(pnl.get("tax_total_income_cents", pnl.get("total_income_cents", 0))))
            if inc_items
            else cents_cell(0, bold=True),
        ]
    )

    exp_items = list(pnl.get("cogs") or []) + list(pnl.get("operating_expenses") or []) + list(pnl.get("nondeductible_expenses") or [])
    exp_start = len(pnl_rows) + 1
    for a in exp_items:
        pnl_rows.append(
            [
                str_cell(a["account_code"]),
                str_cell(a.get("report_section") or "Expense"),
                str_cell(a["account_name"]),
                cents_cell(int(a["book_cents"])),
                cents_cell(int(a["tax_deductible_cents"])),
            ]
        )
    exp_end = len(pnl_rows)
    exp_total_row = len(pnl_rows) + 1
    tot_book_exp = (
        int(pnl.get("total_cogs_cents", 0))
        + int(pnl.get("total_operating_expenses_cents", 0))
        + int(pnl.get("total_nondeductible_expenses_cents", 0))
    )
    tot_tax_exp = int(pnl.get("tax_total_cogs_cents", pnl.get("total_cogs_cents", 0))) + int(
        pnl.get("tax_total_operating_expenses_cents", 0)
    )
    pnl_rows.append(
        [
            blank_cell(),
            str_cell("Total", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Total COGS & Expenses", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell(f"SUM(D{exp_start}:D{exp_end})", tot_book_exp)
            if exp_items
            else cents_cell(0, bold=True),
            formula_cents_cell(f"SUM(E{exp_start}:E{exp_end})", tot_tax_exp)
            if exp_items
            else cents_cell(0, bold=True),
        ]
    )
    pnl_rows.append(
        [
            blank_cell(),
            str_cell("Net", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Net Income / Profit", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell(f"D{inc_total_row}-D{exp_total_row}", int(pnl.get("book_net_income_cents", 0))),
            formula_cents_cell(f"E{inc_total_row}-E{exp_total_row}", int(pnl.get("tax_net_profit_cents", 0))),
        ]
    )

    # 4. Balance Sheet (with live Assets - (L+E) == $0.00 tie-out check)
    bs_rows: List[List[XlsxCell]] = [
        [
            str_cell("Account", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Section", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Account Name", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Balance", style=STYLE_HEADER, neutralize_formula=False),
        ]
    ]
    assets = bs.get("assets") or []
    a_start = len(bs_rows) + 1
    for a in assets:
        bs_rows.append([str_cell(a["account_code"]), str_cell("Asset", neutralize_formula=False), str_cell(a["account_name"]), cents_cell(int(a["balance_cents"]))])
    a_end = len(bs_rows)
    a_tot_row = len(bs_rows) + 1
    bs_rows.append(
        [
            blank_cell(),
            str_cell("Total", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Total Assets", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell(f"SUM(D{a_start}:D{a_end})", int(bs.get("total_assets_cents", 0)))
            if assets
            else cents_cell(0, bold=True),
        ]
    )

    liab_eq_start = len(bs_rows) + 1
    for l in (bs.get("liabilities") or []):
        bs_rows.append([str_cell(l["account_code"]), str_cell("Liability", neutralize_formula=False), str_cell(l["account_name"]), cents_cell(int(l["balance_cents"]))])
    for e in (bs.get("posted_equity") or bs.get("equity") or []):
        bs_rows.append([str_cell(e["account_code"]), str_cell("Equity", neutralize_formula=False), str_cell(e["account_name"]), cents_cell(int(e["balance_cents"]))])
    bs_rows.append(
        [
            str_cell("CY-NI", neutralize_formula=False),
            str_cell("Equity", neutralize_formula=False),
            str_cell("Current-Year Net Income", neutralize_formula=False),
            cents_cell(int(bs.get("current_year_net_income_cents", 0))),
        ]
    )
    prior_re_cents = int(
        bs.get(
            "prior_years_retained_earnings_cents",
            bs.get("prior_retained_earnings_cents", 0),
        )
    )
    if prior_re_cents != 0:
        bs_rows.append(
            [
                str_cell("PY-RE", neutralize_formula=False),
                str_cell("Equity", neutralize_formula=False),
                str_cell("Prior Retained Earnings", neutralize_formula=False),
                cents_cell(prior_re_cents),
            ]
        )
    liab_eq_end = len(bs_rows)
    le_tot_row = len(bs_rows) + 1
    tot_le = int(bs.get("total_liabilities_and_equity_cents", 0))
    bs_rows.append(
        [
            blank_cell(),
            str_cell("Total", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Total Liabilities & Equity", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell(f"SUM(D{liab_eq_start}:D{liab_eq_end})", tot_le),
        ]
    )
    bs_rows.append(
        [
            blank_cell(),
            str_cell("Check", style=STYLE_BOLD, neutralize_formula=False),
            str_cell("Balance Check (Assets - L&E, must be $0.00)", style=STYLE_BOLD, neutralize_formula=False),
            formula_cents_cell(f"D{a_tot_row}-D{le_tot_row}", int(bs.get("total_assets_cents", 0)) - tot_le),
        ]
    )

    # 5. 1099-NEC Worksheet
    nec_rows: List[List[XlsxCell]] = [
        [
            str_cell("Vendor Name", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Tax Classification", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("W-9 Status", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Reportable Non-Card ($)", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Excluded Card/TPSO ($)", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Requires 1099-NEC", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Form", style=STYLE_HEADER, neutralize_formula=False),
        ]
    ]
    vlist = ws_1099.get("vendors") or []
    ulist = ws_1099.get("unmapped_payees") or []
    v_start = len(nec_rows) + 1
    rendered_rep_cents = 0
    rendered_excl_cents = 0
    for v in vlist:
        rep_c = int(v["reportable_rail_cents"])
        excl_c = int(v["excluded_card_or_tpso_cents"])
        rendered_rep_cents += rep_c
        rendered_excl_cents += excl_c
        nec_rows.append(
            [
                str_cell(v["vendor_name"]),
                str_cell(v["tax_classification"]),
                str_cell(v["w9_status"]),
                cents_cell(rep_c),
                cents_cell(excl_c),
                str_cell("YES" if v["requires_1099_nec"] else "NO", neutralize_formula=False),
                str_cell(v.get("form_type") or "1099-NEC"),
            ]
        )
    for u in ulist:
        rep_c = int(u.get("reportable_rail_cents", 0))
        excl_c = int(u.get("excluded_card_or_tpso_cents", 0))
        rendered_rep_cents += rep_c
        rendered_excl_cents += excl_c
        nec_rows.append(
            [
                str_cell(u.get("payee") or "(Unmapped Payee)"),
                str_cell("unmapped", neutralize_formula=False),
                str_cell("missing", neutralize_formula=False),
                cents_cell(rep_c),
                cents_cell(excl_c),
                str_cell("REVIEW" if u.get("exceeds_threshold") else "NO", neutralize_formula=False),
                str_cell(u.get("form_type") or "1099-NEC"),
            ]
        )
    v_end = len(nec_rows)
    if vlist or ulist:
        nec_rows.append(
            [
                str_cell("Total Vendors & Payees" if ulist else "Total Vendors", style=STYLE_BOLD, neutralize_formula=False),
                blank_cell(),
                blank_cell(),
                formula_cents_cell(f"SUM(D{v_start}:D{v_end})", rendered_rep_cents),
                formula_cents_cell(f"SUM(E{v_start}:E{v_end})", rendered_excl_cents),
                blank_cell(),
                blank_cell(),
            ]
        )

    # 6. Cash Flow & Reconciliations
    rec_rows: List[List[XlsxCell]] = [
        [
            str_cell("Account", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Period Start", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Period End", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Status", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Opening", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Statement Closing", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Deposits in Transit", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Outstanding Checks", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Adjusted Bank Closing", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("GL Closing", style=STYLE_HEADER, neutralize_formula=False),
            str_cell("Variance", style=STYLE_HEADER, neutralize_formula=False),
        ]
    ]
    for r in reconciliations:
        kind = str(r.get("kind") or "")
        closing_c = int(r.get("closing_cents", 0))
        dit_c = int(r.get("deposits_in_transit_cents", 0))
        oc_c = int(r.get("outstanding_checks_cents", 0))
        gl_c = int(r.get("gl_closing_cents", 0))
        adj_c = int(
            r.get(
                "adjusted_bank_closing_cents",
                adjusted_statement_closing_cents(kind, closing_c, dit_c, oc_c),
            )
        )
        var_c = int(r.get("variance_cents", adj_c - gl_c))
        row_num = len(rec_rows) + 1
        adj_formula = (
            f"F{row_num}-G{row_num}+H{row_num}"
            if kind.lower() == "credit_card"
            else f"F{row_num}+G{row_num}-H{row_num}"
        )
        rec_rows.append(
            [
                str_cell(r.get("account_code", "")),
                str_cell(r.get("period_start", "")),
                str_cell(r.get("period_end", "")),
                str_cell(r.get("status", "")),
                cents_cell(int(r.get("opening_cents", 0))),
                cents_cell(closing_c),
                cents_cell(dit_c),
                cents_cell(oc_c),
                formula_cents_cell(adj_formula, adj_c, bold=False),
                cents_cell(gl_c),
                formula_cents_cell(f"I{row_num}-J{row_num}", var_c, bold=False),
            ]
        )
    rec_rows.extend(
        [
            [blank_cell()],
            [str_cell("ASC 230 Direct Cash Flow Summary", style=STYLE_HEADER, neutralize_formula=False), str_cell("Amount", style=STYLE_HEADER, neutralize_formula=False)],
            [str_cell("Net Operating Cash Flow", neutralize_formula=False), cents_cell(int(cf.get("net_cash_operating_cents", cf.get("net_operating_cash_cents", 0))))],
            [str_cell("Net Investing Cash Flow", neutralize_formula=False), cents_cell(int(cf.get("net_cash_investing_cents", cf.get("net_investing_cash_cents", 0))))],
            [str_cell("Net Financing Cash Flow", neutralize_formula=False), cents_cell(int(cf.get("net_cash_financing_cents", cf.get("net_financing_cash_cents", 0))))],
            [str_cell("Ending Cash Balance", style=STYLE_BOLD, neutralize_formula=False), cents_cell(int(cf.get("ending_cash_cents", 0)), bold=True)],
        ]
    )

    sheet_defs: List[Tuple[str, Sequence[Sequence[XlsxCell]], Optional[Sequence[int]]]] = [
        ("Cover_TieOut", cover_rows, [38, 44]),
        ("Tax_Lead_Sheet", lead_rows, [12, 18, 42, 18, 18, 18]),
        ("PnL_Book_vs_Tax", pnl_rows, [12, 16, 40, 18, 18]),
        ("Balance_Sheet", bs_rows, [12, 16, 42, 18]),
        ("1099_NEC", nec_rows, [32, 22, 14, 20, 20, 16, 14]),
        ("Recon_CashFlow", rec_rows, [14, 14, 14, 14, 16, 18, 18, 18, 20, 16, 14]),
    ]

    if gl_lines is not None:
        gl_rows: List[List[XlsxCell]] = [
            [
                str_cell("Date", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Entry #", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Account", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Account Name", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Description", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Vendor", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Debit", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Credit", style=STYLE_HEADER, neutralize_formula=False),
                str_cell("Source Citation", style=STYLE_HEADER, neutralize_formula=False),
            ]
        ]
        gl_start = len(gl_rows) + 1
        tot_dr_cents = 0
        tot_cr_cents = 0
        for ln in gl_lines:
            dr_c = int(ln.get("debit_cents", 0))
            cr_c = int(ln.get("credit_cents", 0))
            tot_dr_cents += dr_c
            tot_cr_cents += cr_c
            cit = ln.get("source_citation") or format_source_citation(
                ln.get("source_file") or ln.get("source_filename"),
                ln.get("source_page"),
                ln.get("source_row_index"),
            ) or ""
            gl_rows.append(
                [
                    str_cell(ln.get("entry_date", "")),
                    int_cell(int(ln.get("entry_id", 0))),
                    str_cell(ln.get("account_code", "")),
                    str_cell(ln.get("account_name", "")),
                    str_cell(ln.get("description", "")),
                    str_cell(ln.get("vendor_name") or ""),
                    cents_cell(dr_c),
                    cents_cell(cr_c),
                    str_cell(cit),
                ]
            )
        gl_end = len(gl_rows)
        if gl_lines:
            gl_rows.append(
                [
                    str_cell("TOTAL", style=STYLE_BOLD, neutralize_formula=False),
                    blank_cell(),
                    blank_cell(),
                    blank_cell(),
                    blank_cell(),
                    blank_cell(),
                    formula_cents_cell(f"SUM(G{gl_start}:G{gl_end})", tot_dr_cents),
                    formula_cents_cell(f"SUM(H{gl_start}:H{gl_end})", tot_cr_cents),
                    blank_cell(),
                ]
            )
        sheet_defs.append(
            ("General_Ledger", gl_rows, [12, 10, 10, 28, 36, 24, 16, 16, 28])
        )

    return build_xlsx_bytes(
        sheet_defs,
        fixed_dt=(yr, 12, 31, 0, 0, 0),
    )


def export_workpapers_xlsx(
    slug: str,
    *,
    tax_year: int = 2026,
    output_path: Optional[Union[str, Path]] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Export a standalone `.xlsx` CPA Workpaper Workbook (`0600` permissions) for `slug`."""
    from .packet import get_close_readiness

    yr = int(tax_year)
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    ws = get_workspace(paths.slug, data_dir=data_dir)
    ws_tpl = canonical_template_name(ws.get("template") or "schedule-c-cash")
    start_date, end_date = get_workspace_fiscal_period(ws, tax_year=yr)

    readiness = get_close_readiness(paths.slug, tax_year=yr, data_dir=data_dir)
    chain = verify_chain(paths.books_db)
    lead = (
        schedule_c_lead_sheet(paths.slug, tax_year=yr, data_dir=data_dir)
        if ws_tpl == "schedule-c-cash"
        else entity_lead_sheet(paths.slug, tax_year=yr, template=ws_tpl, data_dir=data_dir)
    )
    pnl = profit_and_loss(paths.slug, start_date=start_date, end_date=end_date, data_dir=data_dir)
    bs = balance_sheet(paths.slug, as_of=end_date, fiscal_year_start=start_date, data_dir=data_dir)
    cf = cash_flow_direct(paths.slug, start_date=start_date, end_date=end_date, data_dir=data_dir)
    effective_1099_year = (
        yr
        if yr in SUPPORTED_TAX_YEARS
        else (min(SUPPORTED_TAX_YEARS) if yr < min(SUPPORTED_TAX_YEARS) else max(SUPPORTED_TAX_YEARS))
    )
    ws_1099 = compute_1099_nec_worksheet(paths.slug, tax_year=effective_1099_year, data_dir=data_dir)
    all_recons = list_reconciliations(paths.slug, data_dir=data_dir)
    recons = [
        r
        for r in all_recons
        if str(r.get("period_end") or "") >= start_date
        and str(r.get("period_start") or "") <= end_date
    ]
    gl = general_ledger_detail(paths.slug, start_date=start_date, end_date=end_date, data_dir=data_dir)

    raw_xlsx = render_workpapers_xlsx_bytes(
        ws=ws,
        tax_year=yr,
        chain=chain,
        readiness_verdict=str(readiness["verdict"]),
        readiness_reasons=list(readiness.get("blockers") or []),
        lead=lead,
        pnl=pnl,
        bs=bs,
        cf=cf,
        ws_1099=ws_1099,
        reconciliations=recons,
        gl_lines=gl["lines"],
    )

    dest = (
        Path(output_path).expanduser().resolve()
        if output_path is not None
        else (paths.exports_dir / f"{paths.slug}_ty{yr}_workpapers.xlsx")
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_p: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False) as tf:
            tmp_p = Path(tf.name)
            tf.write(raw_xlsx)
        _chmod_0600(tmp_p)
        os.replace(tmp_p, dest)
        _chmod_0600(dest)
    except Exception:
        if tmp_p is not None and tmp_p.exists():
            try:
                tmp_p.unlink()
            except OSError:
                pass
        raise

    return {
        "slug": paths.slug,
        "tax_year": yr,
        "format": "xlsx",
        "sheet_count": 7,
        "output_path": str(dest),
        "workbook_path": str(dest),
        "byte_size": len(raw_xlsx),
        "readiness_verdict": readiness["verdict"],
    }
