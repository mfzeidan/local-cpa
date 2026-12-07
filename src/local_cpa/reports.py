"""
CPA Workpapers & Financial Reports for LocalCPA v0.3+.

All monetary calculations use exact integer cents (`int`) and `Decimal` with
`ROUND_HALF_UP` (zero floating-point arithmetic on money). Both `_cents` integers
and UI-friendly formatted strings / `from_cents` numbers are returned.

All database reads open ledgers strictly read-only (`open_workspace_ledger_ro` or
`open_ledger_ro`) and verify `has_smb_schema(con)` before querying sidecar tables
so pre-v0.3 ledgers open cleanly in `mode=ro`.
"""
from __future__ import annotations

import os
import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from .calc import STD_DED, calc_tax1040
from .calc_extra import QBI_THRESHOLDS, calc_qbi_199a, calc_schedule_se
from .ledger import (
    from_cents,
    open_ledger_ro,
    to_cents,
    validate_iso_date,
    verify_chain,
)
from .primitives import D, fmt_money
from .schema_smb import get_active_period_lock, get_fiscal_year_meta, has_smb_schema
from .tax_tables import (
    DEFAULT_1065_TAX_MAP,
    DEFAULT_1120S_TAX_MAP,
    DEFAULT_SCHEDULE_C_TAX_MAP,
    DEFAULT_SCHEDULE_E_TAX_MAP,
    FORM_1065_LINES,
    FORM_1120S_LINES,
    SCHEDULE_C_LINES,
    SCHEDULE_E_LINES,
    SUPPORTED_TAX_YEARS,
    TAX_AUTHORITIES,
    canonical_template_name,
    get_entity_type_for_template,
    get_safe_harbor_prior_tax_bps,
)
from .workspaces import (
    _shift_iso_date_years,
    get_workspace,
    get_workspace_fiscal_period,
    list_workspaces,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)

_INCOME_TYPES = frozenset({"REVENUE", "CONTRA_REVENUE", "OFS"})
_EXPENSE_TYPES = frozenset({"EXPENSE", "EXPENDITURE", "OFU"})
_ASSET_TYPES = frozenset({"ASSET", "CONTRA_ASSET", "DEFERRED_OUTFLOW"})
_LIABILITY_TYPES = frozenset({"LIABILITY", "CONTRA_LIABILITY", "DEFERRED_INFLOW"})
_EQUITY_TYPES = frozenset({"EQUITY", "FUND_BALANCE"})
_BUDGET_TYPES = frozenset({"BUDGET_DR", "BUDGET_CR"})


def _apply_bps(cents: int, bps: int) -> int:
    """Scale signed integer cents by basis points (10000 = 100%) using exact Decimal ROUND_HALF_UP."""
    val = (Decimal(cents) * Decimal(bps)) / Decimal("10000")
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _fmt_cents(cents: int) -> str:
    """Format exact integer cents as a US dollar string (e.g. '$1,234.56' or '-$50.00')."""
    return fmt_money(Decimal(cents) / Decimal("100"))


def _cents_to_decimal(cents: int) -> Decimal:
    return Decimal(cents) / Decimal("100")


def _validate_tax_year(tax_year: int, *, require_supported: bool = False) -> int:
    if isinstance(tax_year, bool) or not isinstance(tax_year, int):
        raise ValueError(f"tax_year must be an integer, got {tax_year!r}")
    if require_supported and tax_year not in SUPPORTED_TAX_YEARS:
        raise ValueError(
            f"Unsupported tax_year {tax_year}. Supported tax years: {SUPPORTED_TAX_YEARS}"
        )
    if not (2000 <= tax_year <= 2100):
        raise ValueError(f"tax_year out of valid range (2000..2100): {tax_year}")
    return tax_year


def _is_path_arg(slug_or_db: Union[str, Path]) -> bool:
    if isinstance(slug_or_db, Path):
        return True
    s = str(slug_or_db)
    return (
        os.sep in s
        or "/" in s
        or "\\" in s
        or s.endswith((".sqlite", ".db"))
    )


def _open_ro(
    slug_or_db: Union[str, Path],
    data_dir: Optional[Path] = None,
) -> Tuple[sqlite3.Connection, Path, Optional[str]]:
    """
    Open a ledger strictly read-only from either a workspace slug or a filesystem Path.
    Returns (connection, db_path, resolved_slug_or_None).
    """
    if _is_path_arg(slug_or_db):
        db_path = Path(slug_or_db)
        return open_ledger_ro(db_path), db_path, None
    slug = str(slug_or_db)
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    con = open_workspace_ledger_ro(paths.slug, data_dir=data_dir)
    return con, paths.books_db, paths.slug


def _load_tax_map(con: sqlite3.Connection, smb: bool) -> Dict[str, Dict[str, Any]]:
    if not smb:
        return {}
    rows = con.execute(
        """
        SELECT account_code, tax_form, tax_line, report_section,
               cash_flow_section, deductibility_bps, track_1099
        FROM account_tax_map
        """
    ).fetchall()
    return {r["account_code"]: dict(r) for r in rows}


def _is_cogs_account(code: str, acct_type: str, tax_map_row: Optional[Dict[str, Any]]) -> bool:
    if tax_map_row is not None:
        return str(tax_map_row.get("report_section", "")).lower() == "cogs"
    return acct_type == "EXPENSE" and code.isdigit() and 5000 <= int(code) <= 5099


def _resolve_report_fiscal_period(
    con: sqlite3.Connection,
    resolved_slug: Optional[str],
    *,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Tuple[int, str, str]:
    """
    Resolve `(effective_tax_year, fiscal_year_start, fiscal_year_end)` for a report
    from workspace metadata (`ext_meta` + `workspaces_registry`), defaulting cleanly
    to calendar year when no custom fiscal year is configured.
    """
    meta = get_fiscal_year_meta(con)
    ws_dict: Dict[str, Any] = dict(meta)
    if resolved_slug is not None and (
        not ws_dict.get("fiscal_year_start")
        or not ws_dict.get("fiscal_year_end")
        or ws_dict.get("tax_year") is None
    ):
        try:
            ws = get_workspace(resolved_slug, data_dir=data_dir)
            if ws_dict.get("tax_year") is None:
                ws_dict["tax_year"] = ws.get("tax_year")
            if not ws_dict.get("fiscal_year_start"):
                ws_dict["fiscal_year_start"] = ws.get("fiscal_year_start")
            if not ws_dict.get("fiscal_year_end"):
                ws_dict["fiscal_year_end"] = ws.get("fiscal_year_end")
        except Exception:
            pass

    eff_ty = (
        _validate_tax_year(tax_year, require_supported=False)
        if tax_year is not None
        else int(ws_dict["tax_year"]) if ws_dict.get("tax_year") is not None else 2026
    )
    fy_start, fy_end = get_workspace_fiscal_period(ws_dict, tax_year=eff_ty)
    return eff_ty, fy_start, fy_end


def _resolve_fy_start_for_as_of(as_of_date: str, ws_fy_start: str, ws_fy_end: str) -> str:
    """Determine the fiscal-year start date corresponding to `as_of_date`."""
    if ws_fy_start <= as_of_date <= ws_fy_end:
        return ws_fy_start
    if ws_fy_start.endswith("-01-01") and ws_fy_end.endswith("-12-31"):
        return f"{as_of_date[:4]}-01-01"
    as_of_year = int(as_of_date[:4])
    fy_month_day = ws_fy_start[5:]
    try:
        cand = validate_iso_date(f"{as_of_year}-{fy_month_day}", "fiscal_year_start")
    except ValueError:
        cand = f"{as_of_year}-02-28"
    if cand <= as_of_date:
        return cand
    return _shift_iso_date_years(cand, -1)


# ---------------- 1. Date-Range Profit & Loss (Book vs. Tax) ----------------


def profit_and_loss(
    slug_or_db: Union[str, Path],
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Date-range Profit & Loss statement (`start_date <= entry_date <= end_date`)
    excluding budgetary accounts, with side-by-side Book and Tax-Deductible columns.
    When `start_date` or `end_date` are omitted, defaults to the workspace's configured
    fiscal year bounds.
    """
    con, db_path, resolved_slug = _open_ro(slug_or_db, data_dir=data_dir)
    try:
        if start_date is None or end_date is None:
            _, fy_start, fy_end = _resolve_report_fiscal_period(
                con, resolved_slug, data_dir=data_dir
            )
            sdate = validate_iso_date(start_date, "start_date") if start_date is not None else fy_start
            edate = validate_iso_date(end_date, "end_date") if end_date is not None else fy_end
        else:
            sdate = validate_iso_date(start_date, "start_date")
            edate = validate_iso_date(end_date, "end_date")
        if sdate > edate:
            raise ValueError(f"start_date ({sdate}) must be <= end_date ({edate}).")

        smb = has_smb_schema(con)
        tax_map = _load_tax_map(con, smb)

        sql = """
            SELECT a.code, a.name, a.acct_type, a.normal_side,
                   COALESCE(SUM(jl.debit_cents), 0) AS dr_cents,
                   COALESCE(SUM(jl.credit_cents), 0) AS cr_cents,
                   COUNT(DISTINCT je.id) AS entry_count
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE je.entry_date >= ? AND je.entry_date <= ?
              AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')
              AND a.acct_type IN ('REVENUE', 'CONTRA_REVENUE', 'OFS', 'EXPENSE', 'EXPENDITURE', 'OFU')
        """
        params: List[Any] = [sdate, edate]
        if fund_code:
            sql += " AND je.fund_code = ?"
            params.append(fund_code)
        sql += " GROUP BY a.code, a.name, a.acct_type, a.normal_side ORDER BY a.code ASC"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    income_lines: List[Dict[str, Any]] = []
    cogs_lines: List[Dict[str, Any]] = []
    operating_expense_lines: List[Dict[str, Any]] = []
    nondeductible_expense_lines: List[Dict[str, Any]] = []

    for r in rows:
        code = r["code"]
        acct_type = r["acct_type"]
        dr_cents = int(r["dr_cents"])
        cr_cents = int(r["cr_cents"])
        entry_count = int(r["entry_count"])
        tmap = tax_map.get(code)
        bps = int(tmap["deductibility_bps"]) if tmap is not None else 10000
        tax_line = str(tmap["tax_line"]) if tmap is not None else None

        if acct_type in _INCOME_TYPES:
            # REVENUE / OFS: cr - dr is positive; CONTRA_REVENUE normal DR yields negative cr - dr
            book_cents = cr_cents - dr_cents
            if book_cents == 0:
                continue
            tax_cents = _apply_bps(book_cents, bps)
            disallowed_cents = book_cents - tax_cents
            income_lines.append(
                {
                    "account_code": code,
                    "account_name": r["name"],
                    "acct_type": acct_type,
                    "tax_line": tax_line,
                    "deductibility_bps": bps,
                    "book_cents": book_cents,
                    "book_amount": from_cents(book_cents),
                    "book_formatted": _fmt_cents(book_cents),
                    "tax_deductible_cents": tax_cents,
                    "tax_deductible_amount": from_cents(tax_cents),
                    "tax_deductible_formatted": _fmt_cents(tax_cents),
                    "disallowed_cents": disallowed_cents,
                    "disallowed_amount": from_cents(disallowed_cents),
                    "disallowed_formatted": _fmt_cents(disallowed_cents),
                    "entry_count": entry_count,
                }
            )
        elif acct_type in _EXPENSE_TYPES:
            book_cents = dr_cents - cr_cents
            if book_cents == 0:
                continue
            tax_cents = _apply_bps(book_cents, bps)
            disallowed_cents = book_cents - tax_cents
            item = {
                "account_code": code,
                "account_name": r["name"],
                "acct_type": acct_type,
                "tax_line": tax_line,
                "deductibility_bps": bps,
                "book_cents": book_cents,
                "book_amount": from_cents(book_cents),
                "book_formatted": _fmt_cents(book_cents),
                "tax_deductible_cents": tax_cents,
                "tax_deductible_amount": from_cents(tax_cents),
                "tax_deductible_formatted": _fmt_cents(tax_cents),
                "disallowed_cents": disallowed_cents,
                "disallowed_amount": from_cents(disallowed_cents),
                "disallowed_formatted": _fmt_cents(disallowed_cents),
                "entry_count": entry_count,
            }
            if _is_cogs_account(code, acct_type, tmap) and bps > 0:
                cogs_lines.append(item)
            elif bps == 0 or (tmap is not None and tmap.get("report_section") == "nondeductible"):
                nondeductible_expense_lines.append(item)
            else:
                operating_expense_lines.append(item)

    total_income_cents = sum(x["book_cents"] for x in income_lines)
    tax_total_income_cents = sum(x["tax_deductible_cents"] for x in income_lines)

    total_cogs_cents = sum(x["book_cents"] for x in cogs_lines)
    tax_total_cogs_cents = sum(x["tax_deductible_cents"] for x in cogs_lines)

    gross_profit_cents = total_income_cents - total_cogs_cents
    tax_gross_profit_cents = tax_total_income_cents - tax_total_cogs_cents

    total_operating_expenses_cents = sum(x["book_cents"] for x in operating_expense_lines)
    tax_total_operating_expenses_cents = sum(x["tax_deductible_cents"] for x in operating_expense_lines)

    total_nondeductible_expenses_cents = sum(x["book_cents"] for x in nondeductible_expense_lines)
    tax_total_nondeductible_expenses_cents = sum(x["tax_deductible_cents"] for x in nondeductible_expense_lines)

    total_expenses_cents = total_operating_expenses_cents + total_nondeductible_expenses_cents
    tax_total_expenses_cents = tax_total_operating_expenses_cents + tax_total_nondeductible_expenses_cents

    book_net_income_cents = gross_profit_cents - total_expenses_cents
    tax_net_profit_cents = tax_gross_profit_cents - tax_total_expenses_cents
    non_deductible_addback_cents = (
        (total_cogs_cents - tax_total_cogs_cents)
        + (total_operating_expenses_cents - tax_total_operating_expenses_cents)
        + (total_nondeductible_expenses_cents - tax_total_nondeductible_expenses_cents)
    )

    return {
        "slug": resolved_slug,
        "db_path": str(db_path),
        "fund_code": fund_code or "ALL",
        "start_date": sdate,
        "end_date": edate,
        "has_smb_schema": smb,
        "income": income_lines,
        "cogs": cogs_lines,
        "operating_expenses": operating_expense_lines,
        "nondeductible_expenses": nondeductible_expense_lines,
        "total_income_cents": total_income_cents,
        "total_income": from_cents(total_income_cents),
        "total_income_formatted": _fmt_cents(total_income_cents),
        "tax_total_income_cents": tax_total_income_cents,
        "tax_total_income": from_cents(tax_total_income_cents),
        "tax_total_income_formatted": _fmt_cents(tax_total_income_cents),
        "total_cogs_cents": total_cogs_cents,
        "total_cogs": from_cents(total_cogs_cents),
        "total_cogs_formatted": _fmt_cents(total_cogs_cents),
        "tax_total_cogs_cents": tax_total_cogs_cents,
        "tax_total_cogs": from_cents(tax_total_cogs_cents),
        "tax_total_cogs_formatted": _fmt_cents(tax_total_cogs_cents),
        "gross_profit_cents": gross_profit_cents,
        "gross_profit": from_cents(gross_profit_cents),
        "gross_profit_formatted": _fmt_cents(gross_profit_cents),
        "tax_gross_profit_cents": tax_gross_profit_cents,
        "tax_gross_profit": from_cents(tax_gross_profit_cents),
        "tax_gross_profit_formatted": _fmt_cents(tax_gross_profit_cents),
        "total_operating_expenses_cents": total_operating_expenses_cents,
        "total_operating_expenses": from_cents(total_operating_expenses_cents),
        "total_operating_expenses_formatted": _fmt_cents(total_operating_expenses_cents),
        "tax_total_operating_expenses_cents": tax_total_operating_expenses_cents,
        "tax_total_operating_expenses": from_cents(tax_total_operating_expenses_cents),
        "tax_total_operating_expenses_formatted": _fmt_cents(tax_total_operating_expenses_cents),
        "total_nondeductible_expenses_cents": total_nondeductible_expenses_cents,
        "total_nondeductible_expenses": from_cents(total_nondeductible_expenses_cents),
        "total_nondeductible_expenses_formatted": _fmt_cents(total_nondeductible_expenses_cents),
        "total_expenses_cents": total_expenses_cents,
        "total_expenses": from_cents(total_expenses_cents),
        "total_expenses_formatted": _fmt_cents(total_expenses_cents),
        "tax_total_expenses_cents": tax_total_expenses_cents,
        "tax_total_expenses": from_cents(tax_total_expenses_cents),
        "tax_total_expenses_formatted": _fmt_cents(tax_total_expenses_cents),
        "book_net_income_cents": book_net_income_cents,
        "book_net_income": from_cents(book_net_income_cents),
        "book_net_income_formatted": _fmt_cents(book_net_income_cents),
        "non_deductible_addback_cents": non_deductible_addback_cents,
        "non_deductible_addback": from_cents(non_deductible_addback_cents),
        "non_deductible_addback_formatted": _fmt_cents(non_deductible_addback_cents),
        "tax_net_profit_cents": tax_net_profit_cents,
        "tax_net_profit": from_cents(tax_net_profit_cents),
        "tax_net_profit_formatted": _fmt_cents(tax_net_profit_cents),
    }


# ---------------- 2. Cumulative Balance Sheet (Virtual Year-End Close) ----------------


def balance_sheet(
    slug_or_db: Union[str, Path],
    *,
    as_of: Optional[str] = None,
    fiscal_year_start: Optional[str] = None,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Cumulative Balance Sheet as of `as_of` with virtual year-end close:
      - `prior_years_retained_earnings_cents`: net P&L strictly `< fiscal_year_start`
      - `current_year_net_income_cents`: net P&L in `[fiscal_year_start, as_of]`
      - Verifies `total_assets_cents == total_liabilities_and_equity_cents`.
    When `as_of` or `fiscal_year_start` are omitted, respects the workspace's
    configured fiscal year bounds.
    """
    con, db_path, resolved_slug = _open_ro(slug_or_db, data_dir=data_dir)
    try:
        if as_of is None or fiscal_year_start is None:
            _, ws_fy_start, ws_fy_end = _resolve_report_fiscal_period(
                con, resolved_slug, data_dir=data_dir
            )
            as_of_date = validate_iso_date(as_of, "as_of") if as_of is not None else ws_fy_end
            fy_start = (
                validate_iso_date(fiscal_year_start, "fiscal_year_start")
                if fiscal_year_start is not None
                else _resolve_fy_start_for_as_of(as_of_date, ws_fy_start, ws_fy_end)
            )
        else:
            as_of_date = validate_iso_date(as_of, "as_of")
            fy_start = validate_iso_date(fiscal_year_start, "fiscal_year_start")
        if fy_start > as_of_date:
            raise ValueError(f"fiscal_year_start ({fy_start}) must be <= as_of ({as_of_date}).")

        smb = has_smb_schema(con)

        # Balance-sheet accounts cumulative through as_of
        bs_sql = """
            SELECT a.code, a.name, a.acct_type, a.normal_side,
                   COALESCE(SUM(jl.debit_cents), 0) AS dr_cents,
                   COALESCE(SUM(jl.credit_cents), 0) AS cr_cents
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE je.entry_date <= ?
              AND a.acct_type IN (
                  'ASSET', 'CONTRA_ASSET', 'DEFERRED_OUTFLOW',
                  'LIABILITY', 'CONTRA_LIABILITY', 'DEFERRED_INFLOW',
                  'EQUITY', 'FUND_BALANCE'
              )
        """
        bs_params: List[Any] = [as_of_date]
        if fund_code:
            bs_sql += " AND je.fund_code = ?"
            bs_params.append(fund_code)
        bs_sql += " GROUP BY a.code, a.name, a.acct_type, a.normal_side ORDER BY a.code ASC"
        bs_rows = con.execute(bs_sql, bs_params).fetchall()

        # Virtual close: P&L accounts strictly before fiscal_year_start
        prior_sql = """
            SELECT COALESCE(SUM(jl.credit_cents - jl.debit_cents), 0) AS net_cents
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE je.entry_date < ?
              AND a.acct_type IN ('REVENUE', 'CONTRA_REVENUE', 'OFS', 'EXPENSE', 'EXPENDITURE', 'OFU')
        """
        prior_params: List[Any] = [fy_start]
        if fund_code:
            prior_sql += " AND je.fund_code = ?"
            prior_params.append(fund_code)
        prior_years_retained_earnings_cents = int(
            con.execute(prior_sql, prior_params).fetchone()["net_cents"]
        )

        # Virtual close: P&L accounts in [fiscal_year_start, as_of]
        curr_sql = """
            SELECT COALESCE(SUM(jl.credit_cents - jl.debit_cents), 0) AS net_cents
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE je.entry_date >= ? AND je.entry_date <= ?
              AND a.acct_type IN ('REVENUE', 'CONTRA_REVENUE', 'OFS', 'EXPENSE', 'EXPENDITURE', 'OFU')
        """
        curr_params: List[Any] = [fy_start, as_of_date]
        if fund_code:
            curr_sql += " AND je.fund_code = ?"
            curr_params.append(fund_code)
        current_year_net_income_cents = int(
            con.execute(curr_sql, curr_params).fetchone()["net_cents"]
        )
    finally:
        con.close()

    assets: List[Dict[str, Any]] = []
    liabilities: List[Dict[str, Any]] = []
    posted_equity: List[Dict[str, Any]] = []

    for r in bs_rows:
        acct_type = r["acct_type"]
        dr_cents = int(r["dr_cents"])
        cr_cents = int(r["cr_cents"])

        if acct_type in _ASSET_TYPES:
            # ASSET / DEFERRED_OUTFLOW: DR - CR positive; CONTRA_ASSET normal CR yields negative DR - CR
            bal_cents = dr_cents - cr_cents
            if bal_cents == 0:
                continue
            assets.append(
                {
                    "account_code": r["code"],
                    "account_name": r["name"],
                    "acct_type": acct_type,
                    "is_contra": acct_type == "CONTRA_ASSET",
                    "balance_cents": bal_cents,
                    "balance": from_cents(bal_cents),
                    "balance_formatted": _fmt_cents(bal_cents),
                }
            )
        elif acct_type in _LIABILITY_TYPES:
            bal_cents = cr_cents - dr_cents
            if bal_cents == 0:
                continue
            liabilities.append(
                {
                    "account_code": r["code"],
                    "account_name": r["name"],
                    "acct_type": acct_type,
                    "is_contra": acct_type == "CONTRA_LIABILITY",
                    "balance_cents": bal_cents,
                    "balance": from_cents(bal_cents),
                    "balance_formatted": _fmt_cents(bal_cents),
                }
            )
        elif acct_type in _EQUITY_TYPES:
            # EQUITY / FUND_BALANCE: CR - DR positive; Owner Draws (3200 DR) yields negative equity reduction
            bal_cents = cr_cents - dr_cents
            if bal_cents == 0:
                continue
            posted_equity.append(
                {
                    "account_code": r["code"],
                    "account_name": r["name"],
                    "acct_type": acct_type,
                    "balance_cents": bal_cents,
                    "balance": from_cents(bal_cents),
                    "balance_formatted": _fmt_cents(bal_cents),
                }
            )

    total_assets_cents = sum(x["balance_cents"] for x in assets)
    total_liabilities_cents = sum(x["balance_cents"] for x in liabilities)
    total_posted_equity_cents = sum(x["balance_cents"] for x in posted_equity)
    total_equity_cents = (
        total_posted_equity_cents
        + prior_years_retained_earnings_cents
        + current_year_net_income_cents
    )
    total_liabilities_and_equity_cents = total_liabilities_cents + total_equity_cents
    difference_cents = total_assets_cents - total_liabilities_and_equity_cents
    balanced = total_assets_cents == total_liabilities_and_equity_cents

    return {
        "slug": resolved_slug,
        "db_path": str(db_path),
        "fund_code": fund_code or "ALL",
        "as_of": as_of_date,
        "fiscal_year_start": fy_start,
        "has_smb_schema": smb,
        "assets": assets,
        "liabilities": liabilities,
        "posted_equity": posted_equity,
        "prior_years_retained_earnings_cents": prior_years_retained_earnings_cents,
        "prior_years_retained_earnings": from_cents(prior_years_retained_earnings_cents),
        "prior_years_retained_earnings_formatted": _fmt_cents(prior_years_retained_earnings_cents),
        "current_year_net_income_cents": current_year_net_income_cents,
        "current_year_net_income": from_cents(current_year_net_income_cents),
        "current_year_net_income_formatted": _fmt_cents(current_year_net_income_cents),
        "total_assets_cents": total_assets_cents,
        "total_assets": from_cents(total_assets_cents),
        "total_assets_formatted": _fmt_cents(total_assets_cents),
        "total_liabilities_cents": total_liabilities_cents,
        "total_liabilities": from_cents(total_liabilities_cents),
        "total_liabilities_formatted": _fmt_cents(total_liabilities_cents),
        "total_posted_equity_cents": total_posted_equity_cents,
        "total_posted_equity": from_cents(total_posted_equity_cents),
        "total_posted_equity_formatted": _fmt_cents(total_posted_equity_cents),
        "total_equity_cents": total_equity_cents,
        "total_equity": from_cents(total_equity_cents),
        "total_equity_formatted": _fmt_cents(total_equity_cents),
        "total_liabilities_and_equity_cents": total_liabilities_and_equity_cents,
        "total_liabilities_and_equity": from_cents(total_liabilities_and_equity_cents),
        "total_liabilities_and_equity_formatted": _fmt_cents(total_liabilities_and_equity_cents),
        "difference_cents": difference_cents,
        "difference": from_cents(difference_cents),
        "difference_formatted": _fmt_cents(difference_cents),
        "balanced": balanced,
    }


# ---------------- 3. Schedule C Tax-Line Lead Sheet ----------------


def schedule_c_lead_sheet(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    IRS Form 1040 Schedule C CPA Lead Sheet for `tax_year` (respecting workspace
    fiscal year bounds when `start_date`/`end_date` are omitted).

    Groups mapped accounts by `SCHEDULE_C_LINES` (Part I Income, Part III COGS,
    Part II Expenses Lines 8-26, Part V Line 27a itemized per account), computes exact
    Book vs. Disallowed vs. Tax columns, provides an explicit M-1 Book-to-Tax Bridge
    to Line 31 tentative profit, and reports Owner Equity activity in a separate memo
    section so equity never pollutes Schedule C.
    """
    con, db_path, resolved_slug = _open_ro(slug, data_dir=data_dir)
    try:
        year, fy_start, fy_end = _resolve_report_fiscal_period(
            con, resolved_slug, tax_year=tax_year, data_dir=data_dir
        )
        sdate = validate_iso_date(start_date, "start_date") if start_date is not None else fy_start
        edate = validate_iso_date(end_date, "end_date") if end_date is not None else fy_end
        if sdate > edate:
            raise ValueError(f"start_date ({sdate}) must be <= end_date ({edate}).")
        start_date = sdate
        end_date = edate

        smb = has_smb_schema(con)
        tax_map = _load_tax_map(con, smb)

        ext_meta: Dict[str, str] = {}
        if smb:
            ext_meta = {
                r["key"]: r["value"]
                for r in con.execute("SELECT key, value FROM ext_meta").fetchall()
            }

        sql = """
            SELECT a.code, a.name, a.acct_type, a.normal_side,
                   COALESCE(SUM(jl.debit_cents), 0) AS dr_cents,
                   COALESCE(SUM(jl.credit_cents), 0) AS cr_cents,
                   COUNT(DISTINCT je.id) AS entry_count
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE je.entry_date >= ? AND je.entry_date <= ?
              AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')
        """
        params: List[Any] = [start_date, end_date]
        if fund_code:
            sql += " AND je.fund_code = ?"
            params.append(fund_code)
        sql += " GROUP BY a.code, a.name, a.acct_type, a.normal_side ORDER BY a.code ASC"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    # Buckets keyed by tax_line
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    part_v_accounts: List[Dict[str, Any]] = []
    nondeductible_accounts: List[Dict[str, Any]] = []
    unmapped_pnl_accounts: List[Dict[str, Any]] = []

    owner_contributions_cents = 0
    owner_draws_cents = 0
    owner_est_taxes_paid_cents = 0
    equity_activity: List[Dict[str, Any]] = []

    for r in rows:
        code = r["code"]
        name = r["name"]
        acct_type = r["acct_type"]
        dr_cents = int(r["dr_cents"])
        cr_cents = int(r["cr_cents"])
        entry_count = int(r["entry_count"])

        # Track Owner Equity memo separately (never enters Schedule C!)
        if acct_type in _EQUITY_TYPES:
            net_cr_cents = cr_cents - dr_cents
            net_dr_cents = dr_cents - cr_cents
            if net_cr_cents == 0:
                continue
            if code == "3100":
                owner_contributions_cents += net_cr_cents
            elif code == "3200":
                owner_draws_cents += net_dr_cents
            elif code == "3300":
                owner_est_taxes_paid_cents += net_dr_cents
            equity_activity.append(
                {
                    "account_code": code,
                    "account_name": name,
                    "debit_cents": dr_cents,
                    "credit_cents": cr_cents,
                    "net_credit_cents": net_cr_cents,
                    "net_credit_amount": from_cents(net_cr_cents),
                    "net_credit_formatted": _fmt_cents(net_cr_cents),
                    "entry_count": entry_count,
                }
            )
            continue

        # Ignore other balance-sheet accounts (Assets, Liabilities)
        if acct_type not in _INCOME_TYPES and acct_type not in _EXPENSE_TYPES:
            continue

        # Resolve tax mapping (DB account_tax_map first, then default fallback if non-SMB)
        tmap = tax_map.get(code)
        if tmap is None and not smb and code in DEFAULT_SCHEDULE_C_TAX_MAP:
            tmap = dict(DEFAULT_SCHEDULE_C_TAX_MAP[code])

        tax_line = str(tmap["tax_line"]) if tmap is not None else None
        bps = int(tmap["deductibility_bps"]) if tmap is not None else 10000
        if tax_line == "NONE_nondeductible":
            bps = 0

        if acct_type in _INCOME_TYPES:
            if tax_line == "L2_returns_allowances" or acct_type == "CONTRA_REVENUE":
                # On Schedule C Line 2, Returns & Allowances is a positive number subtracted on Line 3
                book_cents = dr_cents - cr_cents
            else:
                book_cents = cr_cents - dr_cents
        else:
            book_cents = dr_cents - cr_cents

        if book_cents == 0:
            continue

        tax_cents = _apply_bps(book_cents, bps)
        disallowed_cents = book_cents - tax_cents

        acct_entry = {
            "account_code": code,
            "account_name": name,
            "acct_type": acct_type,
            "tax_line": tax_line,
            "deductibility_bps": bps,
            "book_cents": book_cents,
            "book_amount": from_cents(book_cents),
            "book_formatted": _fmt_cents(book_cents),
            "disallowed_cents": disallowed_cents,
            "disallowed_amount": from_cents(disallowed_cents),
            "disallowed_formatted": _fmt_cents(disallowed_cents),
            "tax_cents": tax_cents,
            "tax_amount": from_cents(tax_cents),
            "tax_formatted": _fmt_cents(tax_cents),
            "entry_count": entry_count,
        }

        if tax_line == "NONE_nondeductible" or (acct_type in _EXPENSE_TYPES and bps == 0):
            nondeductible_accounts.append(acct_entry)
            grouped.setdefault("NONE_nondeductible", []).append(acct_entry)
        elif tax_line in SCHEDULE_C_LINES and tax_line != "NONE_balance_sheet":
            grouped.setdefault(tax_line, []).append(acct_entry)
            if tax_line == "L27a_other_expenses":
                part_v_accounts.append(acct_entry)
        else:
            unmapped_pnl_accounts.append(acct_entry)

    def _build_line(line_key: str) -> Dict[str, Any]:
        meta = SCHEDULE_C_LINES[line_key]
        accts = grouped.get(line_key, [])
        b_cents = sum(a["book_cents"] for a in accts)
        d_cents = sum(a["disallowed_cents"] for a in accts)
        t_cents = sum(a["tax_cents"] for a in accts)
        e_count = sum(a["entry_count"] for a in accts)
        return {
            "tax_line": line_key,
            "form_line": str(meta["form_line"]),
            "part": str(meta["part"]),
            "label": str(meta["label"]),
            "order": int(meta["order"]),
            "book_cents": b_cents,
            "book_amount": from_cents(b_cents),
            "book_formatted": _fmt_cents(b_cents),
            "disallowed_cents": d_cents,
            "disallowed_amount": from_cents(d_cents),
            "disallowed_formatted": _fmt_cents(d_cents),
            "tax_cents": t_cents,
            "tax_amount": from_cents(t_cents),
            "tax_formatted": _fmt_cents(t_cents),
            "entry_count": e_count,
            "accounts": accts,
        }

    ordered_keys = sorted(
        (k for k in SCHEDULE_C_LINES if k != "NONE_balance_sheet"),
        key=lambda k: int(SCHEDULE_C_LINES[k]["order"]),
    )
    all_lines_by_key = {k: _build_line(k) for k in ordered_keys}

    part_i_keys = [k for k in ordered_keys if SCHEDULE_C_LINES[k]["part"] == "Part I"]
    part_iii_keys = [k for k in ordered_keys if SCHEDULE_C_LINES[k]["part"] == "Part III"]
    part_ii_keys = [k for k in ordered_keys if SCHEDULE_C_LINES[k]["part"] == "Part II"]

    part_i_lines = [all_lines_by_key[k] for k in part_i_keys]
    part_iii_lines = [all_lines_by_key[k] for k in part_iii_keys]
    part_ii_lines = [all_lines_by_key[k] for k in part_ii_keys]
    line_27a = all_lines_by_key["L27a_other_expenses"]
    nonded_line = all_lines_by_key["NONE_nondeductible"]

    # Unmapped P&L adjustments (keep book & tax consistent so nothing silently drops)
    unmapped_income_book = sum(
        a["book_cents"] for a in unmapped_pnl_accounts if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE"
    )
    unmapped_contra_rev_book = sum(
        a["book_cents"] for a in unmapped_pnl_accounts if a["acct_type"] == "CONTRA_REVENUE"
    )
    unmapped_income_tax = sum(
        a["tax_cents"] for a in unmapped_pnl_accounts if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE"
    )
    unmapped_contra_rev_tax = sum(
        a["tax_cents"] for a in unmapped_pnl_accounts if a["acct_type"] == "CONTRA_REVENUE"
    )
    unmapped_exp_book = sum(
        a["book_cents"] for a in unmapped_pnl_accounts if a["acct_type"] in _EXPENSE_TYPES
    )
    unmapped_exp_tax = sum(
        a["tax_cents"] for a in unmapped_pnl_accounts if a["acct_type"] in _EXPENSE_TYPES
    )

    # Part I & Part III totals (Tax basis for Schedule C lines)
    line_1_gross_receipts_cents = all_lines_by_key["L1_gross_receipts"]["tax_cents"]
    line_2_returns_allowances_cents = all_lines_by_key["L2_returns_allowances"]["tax_cents"]
    line_3_net_receipts_cents = line_1_gross_receipts_cents - line_2_returns_allowances_cents
    line_42_cogs_cents = sum(x["tax_cents"] for x in part_iii_lines)
    line_4_cogs_cents = line_42_cogs_cents
    line_5_gross_profit_cents = line_3_net_receipts_cents - line_4_cogs_cents
    line_6_other_income_cents = all_lines_by_key["L6_other_income"]["tax_cents"] + unmapped_income_tax - unmapped_contra_rev_tax
    line_7_gross_income_cents = line_5_gross_profit_cents + line_6_other_income_cents

    # Part II + Part V expenses (Tax basis)
    part_ii_total_tax_cents = sum(x["tax_cents"] for x in part_ii_lines)
    line_27a_other_expenses_cents = line_27a["tax_cents"]
    line_28_total_expenses_cents = part_ii_total_tax_cents + line_27a_other_expenses_cents + unmapped_exp_tax
    line_31_tentative_profit_cents = line_7_gross_income_cents - line_28_total_expenses_cents

    # Book totals for M-1 / Book-to-Tax Bridge
    book_gross_receipts_cents = all_lines_by_key["L1_gross_receipts"]["book_cents"]
    book_returns_cents = all_lines_by_key["L2_returns_allowances"]["book_cents"]
    book_other_income_cents = all_lines_by_key["L6_other_income"]["book_cents"] + unmapped_income_book - unmapped_contra_rev_book
    book_total_income_cents = book_gross_receipts_cents - book_returns_cents + book_other_income_cents
    book_cogs_cents = sum(x["book_cents"] for x in part_iii_lines)
    book_part_ii_cents = sum(x["book_cents"] for x in part_ii_lines)
    book_part_v_cents = line_27a["book_cents"]
    book_nondeductible_cents = nonded_line["book_cents"]
    book_net_income_cents = (
        book_total_income_cents
        - book_cogs_cents
        - book_part_ii_cents
        - book_part_v_cents
        - book_nondeductible_cents
        - unmapped_exp_book
    )

    meals_50pct_disallowed_cents = all_lines_by_key["L24b_meals"]["disallowed_cents"]
    nondeductible_penalties_cents = nonded_line["disallowed_cents"]
    all_expense_disallowed_cents = (
        sum(x["disallowed_cents"] for x in part_iii_lines)
        + sum(x["disallowed_cents"] for x in part_ii_lines)
        + line_27a["disallowed_cents"]
        + nonded_line["disallowed_cents"]
        + (unmapped_exp_book - unmapped_exp_tax)
    )
    other_disallowed_cents = (
        all_expense_disallowed_cents
        - meals_50pct_disallowed_cents
        - nondeductible_penalties_cents
    )
    income_book_tax_diff_cents = (
        (all_lines_by_key["L1_gross_receipts"]["tax_cents"] - all_lines_by_key["L1_gross_receipts"]["book_cents"])
        - (all_lines_by_key["L2_returns_allowances"]["tax_cents"] - all_lines_by_key["L2_returns_allowances"]["book_cents"])
        + (all_lines_by_key["L6_other_income"]["tax_cents"] - all_lines_by_key["L6_other_income"]["book_cents"])
        + ((unmapped_income_tax - unmapped_contra_rev_tax) - (unmapped_income_book - unmapped_contra_rev_book))
    )
    total_addbacks_cents = all_expense_disallowed_cents + income_book_tax_diff_cents
    bridge_reconciles = (book_net_income_cents + total_addbacks_cents) == line_31_tentative_profit_cents

    # Active lines list (Schedule C lines with activity, plus full structured parts)
    active_lines = [
        all_lines_by_key[k]
        for k in ordered_keys
        if k != "NONE_nondeductible" and (all_lines_by_key[k]["book_cents"] != 0 or all_lines_by_key[k]["entry_count"] > 0)
    ]

    return {
        "slug": resolved_slug,
        "display_name": ext_meta.get("display_name", resolved_slug or db_path.stem),
        "tax_year": year,
        "start_date": start_date,
        "end_date": end_date,
        "fund_code": fund_code or "ALL",
        "has_smb_schema": smb,
        "form": "Form 1040 Schedule C (Profit or Loss From Business)",
        "part_i_income": part_i_lines,
        "part_iii_cogs": part_iii_lines,
        "part_ii_expenses": part_ii_lines,
        "part_v_line_27a": line_27a,
        "part_v_other_expenses": part_v_accounts,
        "nondeductible_items": nondeductible_accounts,
        "unmapped_accounts": unmapped_pnl_accounts,
        "lines": active_lines,
        "all_lines": [all_lines_by_key[k] for k in ordered_keys if k != "NONE_nondeductible"],
        # Key Schedule C form lines
        "line_1_gross_receipts_cents": line_1_gross_receipts_cents,
        "line_1_gross_receipts": from_cents(line_1_gross_receipts_cents),
        "line_1_gross_receipts_formatted": _fmt_cents(line_1_gross_receipts_cents),
        "line_2_returns_allowances_cents": line_2_returns_allowances_cents,
        "line_2_returns_allowances": from_cents(line_2_returns_allowances_cents),
        "line_2_returns_allowances_formatted": _fmt_cents(line_2_returns_allowances_cents),
        "line_3_net_receipts_cents": line_3_net_receipts_cents,
        "line_3_net_receipts": from_cents(line_3_net_receipts_cents),
        "line_3_net_receipts_formatted": _fmt_cents(line_3_net_receipts_cents),
        "line_4_cogs_cents": line_4_cogs_cents,
        "line_4_cogs": from_cents(line_4_cogs_cents),
        "line_4_cogs_formatted": _fmt_cents(line_4_cogs_cents),
        "line_42_cogs_cents": line_42_cogs_cents,
        "line_5_gross_profit_cents": line_5_gross_profit_cents,
        "line_5_gross_profit": from_cents(line_5_gross_profit_cents),
        "line_5_gross_profit_formatted": _fmt_cents(line_5_gross_profit_cents),
        "line_6_other_income_cents": line_6_other_income_cents,
        "line_6_other_income": from_cents(line_6_other_income_cents),
        "line_6_other_income_formatted": _fmt_cents(line_6_other_income_cents),
        "line_7_gross_income_cents": line_7_gross_income_cents,
        "line_7_gross_income": from_cents(line_7_gross_income_cents),
        "line_7_gross_income_formatted": _fmt_cents(line_7_gross_income_cents),
        "line_27a_other_expenses_cents": line_27a_other_expenses_cents,
        "line_27a_other_expenses": from_cents(line_27a_other_expenses_cents),
        "line_27a_other_expenses_formatted": _fmt_cents(line_27a_other_expenses_cents),
        "line_28_total_expenses_cents": line_28_total_expenses_cents,
        "line_28_total_expenses": from_cents(line_28_total_expenses_cents),
        "line_28_total_expenses_formatted": _fmt_cents(line_28_total_expenses_cents),
        "line_29_tentative_profit_cents": line_31_tentative_profit_cents,
        "line_31_tentative_profit_cents": line_31_tentative_profit_cents,
        "line_31_tentative_profit": from_cents(line_31_tentative_profit_cents),
        "line_31_tentative_profit_formatted": _fmt_cents(line_31_tentative_profit_cents),
        "line_31_net_profit_cents": line_31_tentative_profit_cents,
        # M-1 / Book-to-Tax Bridge
        "book_to_tax_bridge": {
            "book_net_income_cents": book_net_income_cents,
            "book_net_income": from_cents(book_net_income_cents),
            "book_net_income_formatted": _fmt_cents(book_net_income_cents),
            "meals_50pct_disallowed_cents": meals_50pct_disallowed_cents,
            "meals_50pct_disallowed": from_cents(meals_50pct_disallowed_cents),
            "meals_50pct_disallowed_formatted": _fmt_cents(meals_50pct_disallowed_cents),
            "nondeductible_penalties_cents": nondeductible_penalties_cents,
            "nondeductible_penalties": from_cents(nondeductible_penalties_cents),
            "nondeductible_penalties_formatted": _fmt_cents(nondeductible_penalties_cents),
            "other_disallowed_cents": other_disallowed_cents,
            "other_disallowed": from_cents(other_disallowed_cents),
            "other_disallowed_formatted": _fmt_cents(other_disallowed_cents),
            "total_addbacks_cents": total_addbacks_cents,
            "total_addbacks": from_cents(total_addbacks_cents),
            "total_addbacks_formatted": _fmt_cents(total_addbacks_cents),
            "line_31_tentative_profit_cents": line_31_tentative_profit_cents,
            "line_31_tentative_profit": from_cents(line_31_tentative_profit_cents),
            "line_31_tentative_profit_formatted": _fmt_cents(line_31_tentative_profit_cents),
            "reconciles": bridge_reconciles,
            "authorities": {
                "meals": TAX_AUTHORITIES["meals_limit"],
                "penalties": TAX_AUTHORITIES["nondeductible_penalties"],
            },
        },
        # Owner Equity Memo (Balance Sheet only — never included in Schedule C profit)
        "owner_equity_memo": {
            "owner_contributions_cents": owner_contributions_cents,
            "owner_contributions": from_cents(owner_contributions_cents),
            "owner_contributions_formatted": _fmt_cents(owner_contributions_cents),
            "owner_draws_cents": owner_draws_cents,
            "owner_draws": from_cents(owner_draws_cents),
            "owner_draws_formatted": _fmt_cents(owner_draws_cents),
            "owner_est_taxes_paid_cents": owner_est_taxes_paid_cents,
            "owner_est_taxes_paid": from_cents(owner_est_taxes_paid_cents),
            "owner_est_taxes_paid_formatted": _fmt_cents(owner_est_taxes_paid_cents),
            "accounts": equity_activity,
            "note": (
                "Owner equity accounts (3100 Contributions, 3200 Draws & Personal, 3300 Estimated Taxes Paid) "
                "are Balance Sheet items and are excluded from Schedule C net profit."
            ),
        },
        "template": "schedule-c-cash",
        "tax_net_income_cents": line_31_tentative_profit_cents,
        "tax_net_income": from_cents(line_31_tentative_profit_cents),
        "tax_net_income_formatted": _fmt_cents(line_31_tentative_profit_cents),
    }


# ---------------- 3b. Form 1120-S, Form 1065 & Schedule E Lead Sheets (v0.5.0) ----------------


def _query_lead_sheet_rows(
    slug: str,
    *,
    start_date: str,
    end_date: str,
    fund_code: Optional[str] = None,
    by_fund: bool = False,
    data_dir: Optional[Path] = None,
) -> Tuple[Path, Optional[str], bool, Dict[str, Dict[str, Any]], Dict[str, str], List[Dict[str, Any]], Dict[str, str]]:
    """Shared read-only query helper for entity tax-line lead sheets."""
    con, db_path, resolved_slug = _open_ro(slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        tax_map = _load_tax_map(con, smb)
        ext_meta: Dict[str, str] = {}
        if smb:
            ext_meta = {
                r["key"]: r["value"]
                for r in con.execute("SELECT key, value FROM ext_meta").fetchall()
            }
        fund_names = {
            r["code"]: r["name"]
            for r in con.execute("SELECT code, name FROM funds ORDER BY code ASC").fetchall()
        }

        if by_fund:
            sql = """
                SELECT je.fund_code, a.code, a.name, a.acct_type, a.normal_side,
                       COALESCE(SUM(jl.debit_cents), 0) AS dr_cents,
                       COALESCE(SUM(jl.credit_cents), 0) AS cr_cents,
                       COUNT(DISTINCT je.id) AS entry_count
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                JOIN accounts a ON a.code = jl.account_code
                WHERE je.entry_date >= ? AND je.entry_date <= ?
                  AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')
            """
        else:
            sql = """
                SELECT a.code, a.name, a.acct_type, a.normal_side,
                       COALESCE(SUM(jl.debit_cents), 0) AS dr_cents,
                       COALESCE(SUM(jl.credit_cents), 0) AS cr_cents,
                       COUNT(DISTINCT je.id) AS entry_count
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                JOIN accounts a ON a.code = jl.account_code
                WHERE je.entry_date >= ? AND je.entry_date <= ?
                  AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')
            """
        params: List[Any] = [start_date, end_date]
        if fund_code:
            sql += " AND je.fund_code = ?"
            params.append(fund_code)
        if by_fund:
            sql += " GROUP BY je.fund_code, a.code, a.name, a.acct_type, a.normal_side ORDER BY je.fund_code ASC, a.code ASC"
        else:
            sql += " GROUP BY a.code, a.name, a.acct_type, a.normal_side ORDER BY a.code ASC"
        rows = [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()
    return db_path, resolved_slug, smb, tax_map, ext_meta, rows, fund_names


def _aggregate_entity_rows(
    rows: List[Dict[str, Any]],
    *,
    line_catalog: Dict[str, Dict[str, object]],
    default_tax_map: Dict[str, Dict[str, object]],
    tax_map: Dict[str, Dict[str, Any]],
    smb: bool,
    contra_revenue_line_key: Optional[str] = None,
    other_deduction_line_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministic exact-cent aggregation of GL rows into a canonical form line catalog."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    other_accounts: List[Dict[str, Any]] = []
    nondeductible_accounts: List[Dict[str, Any]] = []
    unmapped_pnl_accounts: List[Dict[str, Any]] = []
    equity_activity: List[Dict[str, Any]] = []
    equity_by_code: Dict[str, Dict[str, int]] = {}
    meals_disallowed_cents = 0

    for r in rows:
        code = str(r["code"])
        name = str(r["name"])
        acct_type = str(r["acct_type"])
        dr_cents = int(r["dr_cents"])
        cr_cents = int(r["cr_cents"])
        entry_count = int(r["entry_count"])

        if acct_type in _EQUITY_TYPES:
            net_cr_cents = cr_cents - dr_cents
            net_dr_cents = dr_cents - cr_cents
            if net_cr_cents == 0:
                continue
            equity_by_code[code] = {
                "debit_cents": dr_cents,
                "credit_cents": cr_cents,
                "net_credit_cents": net_cr_cents,
                "net_debit_cents": net_dr_cents,
            }
            equity_activity.append(
                {
                    "account_code": code,
                    "account_name": name,
                    "debit_cents": dr_cents,
                    "credit_cents": cr_cents,
                    "net_credit_cents": net_cr_cents,
                    "net_credit_amount": from_cents(net_cr_cents),
                    "net_credit_formatted": _fmt_cents(net_cr_cents),
                    "entry_count": entry_count,
                }
            )
            continue

        if acct_type not in _INCOME_TYPES and acct_type not in _EXPENSE_TYPES:
            continue

        tmap = tax_map.get(code)
        target_form = next(
            (str(v.get("tax_form", "")) for v in default_tax_map.values() if v.get("tax_form")),
            "",
        )
        if tmap is not None and target_form and str(tmap.get("tax_form", "")) not in ("", target_form):
            tmap = None
        if tmap is None and code in default_tax_map:
            tmap = dict(default_tax_map[code])

        tax_line = str(tmap["tax_line"]) if tmap is not None else None
        bps = int(tmap["deductibility_bps"]) if tmap is not None else 10000
        if tax_line == "NONE_nondeductible":
            bps = 0
        if tax_line == "NONE_nondeductible":
            bps = 0

        if acct_type in _INCOME_TYPES:
            if acct_type == "CONTRA_REVENUE" or (contra_revenue_line_key and tax_line == contra_revenue_line_key):
                book_cents = dr_cents - cr_cents
            else:
                book_cents = cr_cents - dr_cents
        else:
            book_cents = dr_cents - cr_cents

        if book_cents == 0:
            continue

        tax_cents = _apply_bps(book_cents, bps)
        disallowed_cents = book_cents - tax_cents
        if acct_type in _EXPENSE_TYPES and bps == 5000:
            meals_disallowed_cents += disallowed_cents

        acct_entry = {
            "account_code": code,
            "account_name": name,
            "acct_type": acct_type,
            "tax_line": tax_line,
            "deductibility_bps": bps,
            "book_cents": book_cents,
            "book_amount": from_cents(book_cents),
            "book_formatted": _fmt_cents(book_cents),
            "disallowed_cents": disallowed_cents,
            "disallowed_amount": from_cents(disallowed_cents),
            "disallowed_formatted": _fmt_cents(disallowed_cents),
            "tax_cents": tax_cents,
            "tax_amount": from_cents(tax_cents),
            "tax_formatted": _fmt_cents(tax_cents),
            "entry_count": entry_count,
        }

        if tax_line == "NONE_nondeductible" or (acct_type in _EXPENSE_TYPES and bps == 0):
            nondeductible_accounts.append(acct_entry)
            grouped.setdefault("NONE_nondeductible", []).append(acct_entry)
        elif tax_line in line_catalog and tax_line != "NONE_balance_sheet":
            grouped.setdefault(tax_line, []).append(acct_entry)
            if other_deduction_line_key and tax_line == other_deduction_line_key:
                other_accounts.append(acct_entry)
        else:
            unmapped_pnl_accounts.append(acct_entry)

    def _build_line(line_key: str) -> Dict[str, Any]:
        meta = line_catalog[line_key]
        accts = grouped.get(line_key, [])
        b_cents = sum(a["book_cents"] for a in accts)
        d_cents = sum(a["disallowed_cents"] for a in accts)
        t_cents = sum(a["tax_cents"] for a in accts)
        e_count = sum(a["entry_count"] for a in accts)
        return {
            "tax_line": line_key,
            "form_line": str(meta["form_line"]),
            "part": str(meta["part"]),
            "label": str(meta["label"]),
            "order": int(meta["order"]),
            "book_cents": b_cents,
            "book_amount": from_cents(b_cents),
            "book_formatted": _fmt_cents(b_cents),
            "disallowed_cents": d_cents,
            "disallowed_amount": from_cents(d_cents),
            "disallowed_formatted": _fmt_cents(d_cents),
            "tax_cents": t_cents,
            "tax_amount": from_cents(t_cents),
            "tax_formatted": _fmt_cents(t_cents),
            "entry_count": e_count,
            "accounts": accts,
        }

    ordered_keys = sorted(
        (k for k in line_catalog if k != "NONE_balance_sheet"),
        key=lambda k: int(line_catalog[k]["order"]),
    )
    all_lines_by_key = {k: _build_line(k) for k in ordered_keys}
    active_lines = [
        all_lines_by_key[k]
        for k in ordered_keys
        if k != "NONE_nondeductible" and (all_lines_by_key[k]["book_cents"] != 0 or all_lines_by_key[k]["entry_count"] > 0)
    ]

    return {
        "ordered_keys": ordered_keys,
        "all_lines_by_key": all_lines_by_key,
        "active_lines": active_lines,
        "other_accounts": other_accounts,
        "nondeductible_accounts": nondeductible_accounts,
        "unmapped_pnl_accounts": unmapped_pnl_accounts,
        "equity_activity": equity_activity,
        "equity_by_code": equity_by_code,
        "meals_disallowed_cents": meals_disallowed_cents,
    }


def form_1120s_lead_sheet(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    IRS Form 1120-S (S-Corporation) CPA Lead Sheet for `tax_year` (respecting
    workspace fiscal year bounds when `start_date`/`end_date` are omitted).

    Includes Page 1 Income (Lines 1a-6), Deductions (Lines 7-20, highlighting Officer Compensation
    on Line 7), Line 21 Ordinary Business Income (Loss), Schedule M-1 Book-to-Tax Bridge
    (50% meals IRC § 274(n), 0% penalties IRC § 162(f)), and Shareholder Distributions / AAA Memo.
    """
    con_tmp, _, slug_tmp = _open_ro(slug, data_dir=data_dir)
    try:
        year, fy_start, fy_end = _resolve_report_fiscal_period(
            con_tmp, slug_tmp, tax_year=tax_year, data_dir=data_dir
        )
    finally:
        con_tmp.close()
    sdate = validate_iso_date(start_date, "start_date") if start_date is not None else fy_start
    edate = validate_iso_date(end_date, "end_date") if end_date is not None else fy_end
    if sdate > edate:
        raise ValueError(f"start_date ({sdate}) must be <= end_date ({edate}).")
    start_date, end_date = sdate, edate
    db_path, resolved_slug, smb, tax_map, ext_meta, rows, _ = _query_lead_sheet_rows(
        slug, start_date=start_date, end_date=end_date, fund_code=fund_code, data_dir=data_dir
    )

    agg = _aggregate_entity_rows(
        rows,
        line_catalog=FORM_1120S_LINES,
        default_tax_map=DEFAULT_1120S_TAX_MAP,
        tax_map=tax_map,
        smb=smb,
        contra_revenue_line_key="L1b_returns_allowances",
        other_deduction_line_key="L19_other_deductions",
    )
    by_key = agg["all_lines_by_key"]
    ordered_keys = agg["ordered_keys"]
    unmapped = agg["unmapped_pnl_accounts"]

    unmapped_inc_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE")
    unmapped_cr_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] == "CONTRA_REVENUE")
    unmapped_inc_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE")
    unmapped_cr_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] == "CONTRA_REVENUE")
    unmapped_exp_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] in _EXPENSE_TYPES)
    unmapped_exp_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] in _EXPENSE_TYPES)

    income_lines = [by_key[k] for k in ordered_keys if FORM_1120S_LINES[k]["part"] == "Income"]
    cogs_lines = [by_key[k] for k in ordered_keys if FORM_1120S_LINES[k]["part"] == "COGS"]
    deduction_lines = [by_key[k] for k in ordered_keys if FORM_1120S_LINES[k]["part"] == "Deductions"]
    line_19 = by_key["L19_other_deductions"]
    nonded_line = by_key["NONE_nondeductible"]

    line_1a_cents = by_key["L1a_gross_receipts"]["tax_cents"]
    line_1b_cents = by_key["L1b_returns_allowances"]["tax_cents"]
    line_1c_cents = line_1a_cents - line_1b_cents
    line_2_cogs_cents = by_key["L2_cogs"]["tax_cents"]
    line_3_gross_profit_cents = line_1c_cents - line_2_cogs_cents
    line_5_other_income_cents = by_key["L5_other_income"]["tax_cents"] + unmapped_inc_tax - unmapped_cr_tax
    line_6_total_income_cents = line_3_gross_profit_cents + line_5_other_income_cents

    line_7_officer_comp_cents = by_key["L7_officer_comp"]["tax_cents"]
    deductions_7_to_18_tax = sum(x["tax_cents"] for x in deduction_lines)
    line_19_other_deductions_cents = line_19["tax_cents"]
    line_20_total_deductions_cents = deductions_7_to_18_tax + line_19_other_deductions_cents + unmapped_exp_tax
    line_21_ordinary_income_cents = line_6_total_income_cents - line_20_total_deductions_cents

    book_total_income_cents = (
        by_key["L1a_gross_receipts"]["book_cents"]
        - by_key["L1b_returns_allowances"]["book_cents"]
        + by_key["L5_other_income"]["book_cents"]
        + unmapped_inc_book
        - unmapped_cr_book
    )
    book_cogs_cents = by_key["L2_cogs"]["book_cents"]
    book_deductions_cents = sum(x["book_cents"] for x in deduction_lines) + line_19["book_cents"] + nonded_line["book_cents"] + unmapped_exp_book
    book_net_income_cents = book_total_income_cents - book_cogs_cents - book_deductions_cents

    meals_disallowed_cents = agg["meals_disallowed_cents"]
    penalties_disallowed_cents = nonded_line["disallowed_cents"]
    all_exp_disallowed_cents = (
        by_key["L2_cogs"]["disallowed_cents"]
        + sum(x["disallowed_cents"] for x in deduction_lines)
        + line_19["disallowed_cents"]
        + nonded_line["disallowed_cents"]
        + (unmapped_exp_book - unmapped_exp_tax)
    )
    other_disallowed_cents = all_exp_disallowed_cents - meals_disallowed_cents - penalties_disallowed_cents
    income_diff_cents = (
        (by_key["L1a_gross_receipts"]["tax_cents"] - by_key["L1a_gross_receipts"]["book_cents"])
        - (by_key["L1b_returns_allowances"]["tax_cents"] - by_key["L1b_returns_allowances"]["book_cents"])
        + (by_key["L5_other_income"]["tax_cents"] - by_key["L5_other_income"]["book_cents"])
        + ((unmapped_inc_tax - unmapped_cr_tax) - (unmapped_inc_book - unmapped_cr_book))
    )
    total_addbacks_cents = all_exp_disallowed_cents + income_diff_cents
    bridge_reconciles = (book_net_income_cents + total_addbacks_cents) == line_21_ordinary_income_cents

    eq = agg["equity_by_code"]
    common_stock_cents = eq.get("3000", {}).get("net_credit_cents", 0)
    aaa_retained_cents = eq.get("3100", {}).get("net_credit_cents", 0)
    distributions_cents = eq.get("3200", {}).get("net_debit_cents", 0)
    contributions_cents = eq.get("3300", {}).get("net_credit_cents", 0)
    reasonable_comp_warning = distributions_cents > 0 and line_7_officer_comp_cents == 0

    return {
        "slug": resolved_slug,
        "display_name": ext_meta.get("display_name", resolved_slug or db_path.stem),
        "template": "s-corp-1120s",
        "tax_year": year,
        "start_date": start_date,
        "end_date": end_date,
        "fund_code": fund_code or "ALL",
        "has_smb_schema": smb,
        "form": "Form 1120-S (U.S. Income Tax Return for an S Corporation)",
        "income_lines": income_lines,
        "cogs_lines": cogs_lines,
        "deduction_lines": deduction_lines,
        "line_19_other_deductions_group": line_19,
        "other_deductions_detail": agg["other_accounts"],
        "nondeductible_items": agg["nondeductible_accounts"],
        "unmapped_accounts": unmapped,
        "lines": agg["active_lines"],
        "all_lines": [by_key[k] for k in ordered_keys if k != "NONE_nondeductible"],
        "line_1a_gross_receipts_cents": line_1a_cents,
        "line_1a_gross_receipts_formatted": _fmt_cents(line_1a_cents),
        "line_1b_returns_allowances_cents": line_1b_cents,
        "line_1b_returns_allowances_formatted": _fmt_cents(line_1b_cents),
        "line_1c_net_receipts_cents": line_1c_cents,
        "line_1c_net_receipts_formatted": _fmt_cents(line_1c_cents),
        "line_2_cogs_cents": line_2_cogs_cents,
        "line_2_cogs_formatted": _fmt_cents(line_2_cogs_cents),
        "line_3_gross_profit_cents": line_3_gross_profit_cents,
        "line_3_gross_profit_formatted": _fmt_cents(line_3_gross_profit_cents),
        "line_5_other_income_cents": line_5_other_income_cents,
        "line_5_other_income_formatted": _fmt_cents(line_5_other_income_cents),
        "line_6_total_income_cents": line_6_total_income_cents,
        "line_6_total_income_formatted": _fmt_cents(line_6_total_income_cents),
        "line_7_officer_comp_cents": line_7_officer_comp_cents,
        "line_7_officer_comp_formatted": _fmt_cents(line_7_officer_comp_cents),
        "line_19_other_deductions_cents": line_19_other_deductions_cents,
        "line_19_other_deductions_formatted": _fmt_cents(line_19_other_deductions_cents),
        "line_20_total_deductions_cents": line_20_total_deductions_cents,
        "line_20_total_deductions_formatted": _fmt_cents(line_20_total_deductions_cents),
        "line_21_ordinary_income_cents": line_21_ordinary_income_cents,
        "line_21_ordinary_income": from_cents(line_21_ordinary_income_cents),
        "line_21_ordinary_income_formatted": _fmt_cents(line_21_ordinary_income_cents),
        "tax_net_income_cents": line_21_ordinary_income_cents,
        "tax_net_income": from_cents(line_21_ordinary_income_cents),
        "tax_net_income_formatted": _fmt_cents(line_21_ordinary_income_cents),
        "book_to_tax_bridge": {
            "book_net_income_cents": book_net_income_cents,
            "book_net_income": from_cents(book_net_income_cents),
            "book_net_income_formatted": _fmt_cents(book_net_income_cents),
            "meals_50pct_disallowed_cents": meals_disallowed_cents,
            "meals_50pct_disallowed_formatted": _fmt_cents(meals_disallowed_cents),
            "nondeductible_penalties_cents": penalties_disallowed_cents,
            "nondeductible_penalties_formatted": _fmt_cents(penalties_disallowed_cents),
            "other_disallowed_cents": other_disallowed_cents,
            "other_disallowed_formatted": _fmt_cents(other_disallowed_cents),
            "total_addbacks_cents": total_addbacks_cents,
            "total_addbacks_formatted": _fmt_cents(total_addbacks_cents),
            "tax_ordinary_business_income_cents": line_21_ordinary_income_cents,
            "tax_ordinary_business_income_formatted": _fmt_cents(line_21_ordinary_income_cents),
            "reconciles": bridge_reconciles,
            "authorities": {
                "meals": TAX_AUTHORITIES["meals_limit"],
                "penalties": TAX_AUTHORITIES["nondeductible_penalties"],
                "officer_comp": TAX_AUTHORITIES["s_corp_officer_comp"],
                "aaa": TAX_AUTHORITIES["s_corp_aaa"],
            },
        },
        "shareholder_equity_memo": {
            "common_stock_apic_cents": common_stock_cents,
            "common_stock_apic_formatted": _fmt_cents(common_stock_cents),
            "aaa_retained_earnings_cents": aaa_retained_cents,
            "aaa_retained_earnings_formatted": _fmt_cents(aaa_retained_cents),
            "shareholder_distributions_cents": distributions_cents,
            "shareholder_distributions_formatted": _fmt_cents(distributions_cents),
            "shareholder_contributions_cents": contributions_cents,
            "shareholder_contributions_formatted": _fmt_cents(contributions_cents),
            "officer_compensation_cents": line_7_officer_comp_cents,
            "officer_compensation_formatted": _fmt_cents(line_7_officer_comp_cents),
            "reasonable_compensation_review_flag": reasonable_comp_warning,
            "accounts": agg["equity_activity"],
            "note": (
                "Shareholder Distributions (3200) reduce AAA/stock basis on Schedule M-2 / Form 7203 "
                "and are excluded from Form 1120-S Page 1 Ordinary Business Income. "
                "Verify reasonable Officer Compensation (Line 7) whenever distributions occur."
            ),
        },
    }


def form_1065_lead_sheet(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    IRS Form 1065 (Partnership) CPA Lead Sheet for `tax_year` (respecting
    workspace fiscal year bounds when `start_date`/`end_date` are omitted).

    Includes Page 1 Income (Lines 1a-8), Deductions (Lines 9-21, highlighting Guaranteed Payments
    to Partners on Line 10), Line 22 Ordinary Business Income (Loss), Schedule M-1 Book-to-Tax Bridge,
    and Partner Capital / Schedule M-2 Memo.
    """
    con_tmp, _, slug_tmp = _open_ro(slug, data_dir=data_dir)
    try:
        year, fy_start, fy_end = _resolve_report_fiscal_period(
            con_tmp, slug_tmp, tax_year=tax_year, data_dir=data_dir
        )
    finally:
        con_tmp.close()
    sdate = validate_iso_date(start_date, "start_date") if start_date is not None else fy_start
    edate = validate_iso_date(end_date, "end_date") if end_date is not None else fy_end
    if sdate > edate:
        raise ValueError(f"start_date ({sdate}) must be <= end_date ({edate}).")
    start_date, end_date = sdate, edate
    db_path, resolved_slug, smb, tax_map, ext_meta, rows, _ = _query_lead_sheet_rows(
        slug, start_date=start_date, end_date=end_date, fund_code=fund_code, data_dir=data_dir
    )

    agg = _aggregate_entity_rows(
        rows,
        line_catalog=FORM_1065_LINES,
        default_tax_map=DEFAULT_1065_TAX_MAP,
        tax_map=tax_map,
        smb=smb,
        contra_revenue_line_key="L1b_returns_allowances",
        other_deduction_line_key="L20_other_deductions",
    )
    by_key = agg["all_lines_by_key"]
    ordered_keys = agg["ordered_keys"]
    unmapped = agg["unmapped_pnl_accounts"]

    unmapped_inc_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE")
    unmapped_cr_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] == "CONTRA_REVENUE")
    unmapped_inc_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE")
    unmapped_cr_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] == "CONTRA_REVENUE")
    unmapped_exp_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] in _EXPENSE_TYPES)
    unmapped_exp_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] in _EXPENSE_TYPES)

    income_lines = [by_key[k] for k in ordered_keys if FORM_1065_LINES[k]["part"] == "Income"]
    cogs_lines = [by_key[k] for k in ordered_keys if FORM_1065_LINES[k]["part"] == "COGS"]
    deduction_lines = [by_key[k] for k in ordered_keys if FORM_1065_LINES[k]["part"] == "Deductions"]
    line_20 = by_key["L20_other_deductions"]
    nonded_line = by_key["NONE_nondeductible"]

    line_1a_cents = by_key["L1a_gross_receipts"]["tax_cents"]
    line_1b_cents = by_key["L1b_returns_allowances"]["tax_cents"]
    line_1c_cents = line_1a_cents - line_1b_cents
    line_2_cogs_cents = by_key["L2_cogs"]["tax_cents"]
    line_3_gross_profit_cents = line_1c_cents - line_2_cogs_cents
    line_7_other_income_cents = by_key["L7_other_income"]["tax_cents"] + unmapped_inc_tax - unmapped_cr_tax
    line_8_total_income_cents = line_3_gross_profit_cents + line_7_other_income_cents

    line_10_guaranteed_pmts_cents = by_key["L10_guaranteed_payments"]["tax_cents"]
    deductions_9_to_19_tax = sum(x["tax_cents"] for x in deduction_lines)
    line_20_other_deductions_cents = line_20["tax_cents"]
    line_21_total_deductions_cents = deductions_9_to_19_tax + line_20_other_deductions_cents + unmapped_exp_tax
    line_22_ordinary_income_cents = line_8_total_income_cents - line_21_total_deductions_cents

    book_total_income_cents = (
        by_key["L1a_gross_receipts"]["book_cents"]
        - by_key["L1b_returns_allowances"]["book_cents"]
        + by_key["L7_other_income"]["book_cents"]
        + unmapped_inc_book
        - unmapped_cr_book
    )
    book_cogs_cents = by_key["L2_cogs"]["book_cents"]
    book_deductions_cents = sum(x["book_cents"] for x in deduction_lines) + line_20["book_cents"] + nonded_line["book_cents"] + unmapped_exp_book
    book_net_income_cents = book_total_income_cents - book_cogs_cents - book_deductions_cents

    meals_disallowed_cents = agg["meals_disallowed_cents"]
    penalties_disallowed_cents = nonded_line["disallowed_cents"]
    all_exp_disallowed_cents = (
        by_key["L2_cogs"]["disallowed_cents"]
        + sum(x["disallowed_cents"] for x in deduction_lines)
        + line_20["disallowed_cents"]
        + nonded_line["disallowed_cents"]
        + (unmapped_exp_book - unmapped_exp_tax)
    )
    other_disallowed_cents = all_exp_disallowed_cents - meals_disallowed_cents - penalties_disallowed_cents
    income_diff_cents = (
        (by_key["L1a_gross_receipts"]["tax_cents"] - by_key["L1a_gross_receipts"]["book_cents"])
        - (by_key["L1b_returns_allowances"]["tax_cents"] - by_key["L1b_returns_allowances"]["book_cents"])
        + (by_key["L7_other_income"]["tax_cents"] - by_key["L7_other_income"]["book_cents"])
        + ((unmapped_inc_tax - unmapped_cr_tax) - (unmapped_inc_book - unmapped_cr_book))
    )
    total_addbacks_cents = all_exp_disallowed_cents + income_diff_cents
    bridge_reconciles = (book_net_income_cents + total_addbacks_cents) == line_22_ordinary_income_cents

    eq = agg["equity_by_code"]
    beginning_cap_cents = eq.get("3000", {}).get("net_credit_cents", 0)
    contributions_cents = eq.get("3100", {}).get("net_credit_cents", 0)
    distributions_cents = eq.get("3200", {}).get("net_debit_cents", 0)
    tax_distributions_cents = eq.get("3300", {}).get("net_debit_cents", 0)

    return {
        "slug": resolved_slug,
        "display_name": ext_meta.get("display_name", resolved_slug or db_path.stem),
        "template": "partnership-1065",
        "tax_year": year,
        "start_date": start_date,
        "end_date": end_date,
        "fund_code": fund_code or "ALL",
        "has_smb_schema": smb,
        "form": "Form 1065 (U.S. Return of Partnership Income)",
        "income_lines": income_lines,
        "cogs_lines": cogs_lines,
        "deduction_lines": deduction_lines,
        "line_20_other_deductions_group": line_20,
        "other_deductions_detail": agg["other_accounts"],
        "nondeductible_items": agg["nondeductible_accounts"],
        "unmapped_accounts": unmapped,
        "lines": agg["active_lines"],
        "all_lines": [by_key[k] for k in ordered_keys if k != "NONE_nondeductible"],
        "line_1a_gross_receipts_cents": line_1a_cents,
        "line_1a_gross_receipts_formatted": _fmt_cents(line_1a_cents),
        "line_1b_returns_allowances_cents": line_1b_cents,
        "line_1b_returns_allowances_formatted": _fmt_cents(line_1b_cents),
        "line_1c_net_receipts_cents": line_1c_cents,
        "line_1c_net_receipts_formatted": _fmt_cents(line_1c_cents),
        "line_2_cogs_cents": line_2_cogs_cents,
        "line_2_cogs_formatted": _fmt_cents(line_2_cogs_cents),
        "line_3_gross_profit_cents": line_3_gross_profit_cents,
        "line_3_gross_profit_formatted": _fmt_cents(line_3_gross_profit_cents),
        "line_7_other_income_cents": line_7_other_income_cents,
        "line_7_other_income_formatted": _fmt_cents(line_7_other_income_cents),
        "line_8_total_income_cents": line_8_total_income_cents,
        "line_8_total_income_formatted": _fmt_cents(line_8_total_income_cents),
        "line_10_guaranteed_payments_cents": line_10_guaranteed_pmts_cents,
        "line_10_guaranteed_payments_formatted": _fmt_cents(line_10_guaranteed_pmts_cents),
        "line_20_other_deductions_cents": line_20_other_deductions_cents,
        "line_20_other_deductions_formatted": _fmt_cents(line_20_other_deductions_cents),
        "line_21_total_deductions_cents": line_21_total_deductions_cents,
        "line_21_total_deductions_formatted": _fmt_cents(line_21_total_deductions_cents),
        "line_22_ordinary_income_cents": line_22_ordinary_income_cents,
        "line_22_ordinary_income": from_cents(line_22_ordinary_income_cents),
        "line_22_ordinary_income_formatted": _fmt_cents(line_22_ordinary_income_cents),
        "tax_net_income_cents": line_22_ordinary_income_cents,
        "tax_net_income": from_cents(line_22_ordinary_income_cents),
        "tax_net_income_formatted": _fmt_cents(line_22_ordinary_income_cents),
        "book_to_tax_bridge": {
            "book_net_income_cents": book_net_income_cents,
            "book_net_income": from_cents(book_net_income_cents),
            "book_net_income_formatted": _fmt_cents(book_net_income_cents),
            "meals_50pct_disallowed_cents": meals_disallowed_cents,
            "meals_50pct_disallowed_formatted": _fmt_cents(meals_disallowed_cents),
            "nondeductible_penalties_cents": penalties_disallowed_cents,
            "nondeductible_penalties_formatted": _fmt_cents(penalties_disallowed_cents),
            "other_disallowed_cents": other_disallowed_cents,
            "other_disallowed_formatted": _fmt_cents(other_disallowed_cents),
            "total_addbacks_cents": total_addbacks_cents,
            "total_addbacks_formatted": _fmt_cents(total_addbacks_cents),
            "tax_ordinary_business_income_cents": line_22_ordinary_income_cents,
            "tax_ordinary_business_income_formatted": _fmt_cents(line_22_ordinary_income_cents),
            "reconciles": bridge_reconciles,
            "authorities": {
                "meals": TAX_AUTHORITIES["meals_limit"],
                "penalties": TAX_AUTHORITIES["nondeductible_penalties"],
                "guaranteed_payments": TAX_AUTHORITIES["partnership_guaranteed_pmts"],
            },
        },
        "partner_capital_memo": {
            "partner_capital_beginning_cents": beginning_cap_cents,
            "partner_capital_beginning_formatted": _fmt_cents(beginning_cap_cents),
            "partner_contributions_cents": contributions_cents,
            "partner_contributions_formatted": _fmt_cents(contributions_cents),
            "partner_distributions_cents": distributions_cents,
            "partner_distributions_formatted": _fmt_cents(distributions_cents),
            "partner_tax_distributions_cents": tax_distributions_cents,
            "partner_tax_distributions_formatted": _fmt_cents(tax_distributions_cents),
            "guaranteed_payments_cents": line_10_guaranteed_pmts_cents,
            "guaranteed_payments_formatted": _fmt_cents(line_10_guaranteed_pmts_cents),
            "accounts": agg["equity_activity"],
            "note": (
                "Partner Capital Contributions (3100) and Distributions (3200/3300) roll into "
                "Form 1065 Schedule M-2 / Schedule K-1 Item L. Guaranteed Payments (Line 10, IRC § 707(c)) "
                "are deducted on Page 1 and separately reported on Schedule K / K-1 Box 4."
            ),
        },
    }


def _summarize_schedule_e_agg(agg: Dict[str, Any]) -> Dict[str, Any]:
    """Compute Schedule E Part I totals and M-1 bridge from an aggregated row bucket."""
    by_key = agg["all_lines_by_key"]
    ordered_keys = agg["ordered_keys"]
    unmapped = agg["unmapped_pnl_accounts"]

    unmapped_inc_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE")
    unmapped_cr_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] == "CONTRA_REVENUE")
    unmapped_inc_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] in _INCOME_TYPES and a["acct_type"] != "CONTRA_REVENUE")
    unmapped_cr_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] == "CONTRA_REVENUE")
    unmapped_exp_book = sum(a["book_cents"] for a in unmapped if a["acct_type"] in _EXPENSE_TYPES)
    unmapped_exp_tax = sum(a["tax_cents"] for a in unmapped if a["acct_type"] in _EXPENSE_TYPES)

    income_lines = [by_key[k] for k in ordered_keys if SCHEDULE_E_LINES[k]["part"] == "Income"]
    expense_lines = [by_key[k] for k in ordered_keys if SCHEDULE_E_LINES[k]["part"] == "Expenses"]
    line_19 = by_key["L19_other"]
    nonded_line = by_key["NONE_nondeductible"]

    line_3_rents_cents = by_key["L3_rents_received"]["tax_cents"]
    line_4_royalties_cents = by_key["L4_royalties_received"]["tax_cents"]
    total_income_cents = line_3_rents_cents + line_4_royalties_cents + unmapped_inc_tax - unmapped_cr_tax

    line_18_depreciation_cents = by_key["L18_depreciation"]["tax_cents"]
    line_19_other_cents = line_19["tax_cents"]
    line_20_total_expenses_cents = sum(x["tax_cents"] for x in expense_lines) + line_19_other_cents + unmapped_exp_tax
    line_21_net_rental_cents = total_income_cents - line_20_total_expenses_cents

    book_income_cents = (
        by_key["L3_rents_received"]["book_cents"]
        + by_key["L4_royalties_received"]["book_cents"]
        + unmapped_inc_book
        - unmapped_cr_book
    )
    book_expenses_cents = sum(x["book_cents"] for x in expense_lines) + line_19["book_cents"] + nonded_line["book_cents"] + unmapped_exp_book
    book_net_income_cents = book_income_cents - book_expenses_cents

    meals_disallowed_cents = agg["meals_disallowed_cents"]
    penalties_disallowed_cents = nonded_line["disallowed_cents"]
    all_exp_disallowed_cents = (
        sum(x["disallowed_cents"] for x in expense_lines)
        + line_19["disallowed_cents"]
        + nonded_line["disallowed_cents"]
        + (unmapped_exp_book - unmapped_exp_tax)
    )
    other_disallowed_cents = all_exp_disallowed_cents - meals_disallowed_cents - penalties_disallowed_cents
    income_diff_cents = (
        (by_key["L3_rents_received"]["tax_cents"] - by_key["L3_rents_received"]["book_cents"])
        + (by_key["L4_royalties_received"]["tax_cents"] - by_key["L4_royalties_received"]["book_cents"])
        + ((unmapped_inc_tax - unmapped_cr_tax) - (unmapped_inc_book - unmapped_cr_book))
    )
    total_addbacks_cents = all_exp_disallowed_cents + income_diff_cents
    bridge_reconciles = (book_net_income_cents + total_addbacks_cents) == line_21_net_rental_cents

    return {
        "income_lines": income_lines,
        "expense_lines": expense_lines,
        "line_19_other_group": line_19,
        "line_3_rents_received_cents": line_3_rents_cents,
        "line_3_rents_received_formatted": _fmt_cents(line_3_rents_cents),
        "line_4_royalties_received_cents": line_4_royalties_cents,
        "line_4_royalties_received_formatted": _fmt_cents(line_4_royalties_cents),
        "total_income_cents": total_income_cents,
        "total_income_formatted": _fmt_cents(total_income_cents),
        "line_18_depreciation_cents": line_18_depreciation_cents,
        "line_18_depreciation_formatted": _fmt_cents(line_18_depreciation_cents),
        "line_19_other_cents": line_19_other_cents,
        "line_19_other_formatted": _fmt_cents(line_19_other_cents),
        "line_20_total_expenses_cents": line_20_total_expenses_cents,
        "line_20_total_expenses_formatted": _fmt_cents(line_20_total_expenses_cents),
        "line_21_net_rental_income_cents": line_21_net_rental_cents,
        "line_21_net_rental_income": from_cents(line_21_net_rental_cents),
        "line_21_net_rental_income_formatted": _fmt_cents(line_21_net_rental_cents),
        "book_to_tax_bridge": {
            "book_net_income_cents": book_net_income_cents,
            "book_net_income": from_cents(book_net_income_cents),
            "book_net_income_formatted": _fmt_cents(book_net_income_cents),
            "meals_50pct_disallowed_cents": meals_disallowed_cents,
            "meals_50pct_disallowed_formatted": _fmt_cents(meals_disallowed_cents),
            "nondeductible_penalties_cents": penalties_disallowed_cents,
            "nondeductible_penalties_formatted": _fmt_cents(penalties_disallowed_cents),
            "other_disallowed_cents": other_disallowed_cents,
            "other_disallowed_formatted": _fmt_cents(other_disallowed_cents),
            "total_addbacks_cents": total_addbacks_cents,
            "total_addbacks_formatted": _fmt_cents(total_addbacks_cents),
            "line_21_net_rental_income_cents": line_21_net_rental_cents,
            "line_21_net_rental_income_formatted": _fmt_cents(line_21_net_rental_cents),
            "reconciles": bridge_reconciles,
            "authorities": {
                "meals": TAX_AUTHORITIES["meals_limit"],
                "penalties": TAX_AUTHORITIES["nondeductible_penalties"],
                "schedule_e": TAX_AUTHORITIES["schedule_e_rental"],
            },
        },
    }


def schedule_e_lead_sheet(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    IRS Form 1040 Schedule E (Part I — Rental Real Estate) CPA Lead Sheet for `tax_year`.

    Produces both per-property breakdowns (grouped by `fund_code`, e.g. `PROP_A`, `PROP_B`)
    and a combined Schedule E summary with Book-to-Tax M-1 bridge, depreciation line (Line 18),
    and Owner Equity memo.
    """
    con_tmp, _, slug_tmp = _open_ro(slug, data_dir=data_dir)
    try:
        year, fy_start, fy_end = _resolve_report_fiscal_period(
            con_tmp, slug_tmp, tax_year=tax_year, data_dir=data_dir
        )
    finally:
        con_tmp.close()
    sdate = validate_iso_date(start_date, "start_date") if start_date is not None else fy_start
    edate = validate_iso_date(end_date, "end_date") if end_date is not None else fy_end
    if sdate > edate:
        raise ValueError(f"start_date ({sdate}) must be <= end_date ({edate}).")
    start_date, end_date = sdate, edate
    db_path, resolved_slug, smb, tax_map, ext_meta, rows_by_fund, fund_names = _query_lead_sheet_rows(
        slug,
        start_date=start_date,
        end_date=end_date,
        fund_code=fund_code,
        by_fund=True,
        data_dir=data_dir,
    )

    # Group rows by property (fund_code) and also build combined rows
    prop_rows: Dict[str, List[Dict[str, Any]]] = {}
    combined_by_acct: Dict[str, Dict[str, Any]] = {}
    for r in rows_by_fund:
        fcode = str(r["fund_code"])
        prop_rows.setdefault(fcode, []).append(r)
        acode = str(r["code"])
        if acode not in combined_by_acct:
            combined_by_acct[acode] = {
                "code": acode,
                "name": r["name"],
                "acct_type": r["acct_type"],
                "normal_side": r["normal_side"],
                "dr_cents": 0,
                "cr_cents": 0,
                "entry_count": 0,
            }
        combined_by_acct[acode]["dr_cents"] += int(r["dr_cents"])
        combined_by_acct[acode]["cr_cents"] += int(r["cr_cents"])
        combined_by_acct[acode]["entry_count"] += int(r["entry_count"])

    properties: List[Dict[str, Any]] = []
    for fcode in sorted(prop_rows.keys()):
        p_agg = _aggregate_entity_rows(
            prop_rows[fcode],
            line_catalog=SCHEDULE_E_LINES,
            default_tax_map=DEFAULT_SCHEDULE_E_TAX_MAP,
            tax_map=tax_map,
            smb=smb,
            other_deduction_line_key="L19_other",
        )
        p_sum = _summarize_schedule_e_agg(p_agg)
        properties.append(
            {
                "fund_code": fcode,
                "property_name": fund_names.get(fcode, fcode),
                "lines": p_agg["active_lines"],
                "line_3_rents_received_cents": p_sum["line_3_rents_received_cents"],
                "line_3_rents_received_formatted": p_sum["line_3_rents_received_formatted"],
                "line_4_royalties_received_cents": p_sum["line_4_royalties_received_cents"],
                "line_4_royalties_received_formatted": p_sum["line_4_royalties_received_formatted"],
                "total_income_cents": p_sum["total_income_cents"],
                "total_income_formatted": p_sum["total_income_formatted"],
                "line_18_depreciation_cents": p_sum["line_18_depreciation_cents"],
                "line_18_depreciation_formatted": p_sum["line_18_depreciation_formatted"],
                "line_20_total_expenses_cents": p_sum["line_20_total_expenses_cents"],
                "line_20_total_expenses_formatted": p_sum["line_20_total_expenses_formatted"],
                "line_21_net_rental_income_cents": p_sum["line_21_net_rental_income_cents"],
                "line_21_net_rental_income": p_sum["line_21_net_rental_income"],
                "line_21_net_rental_income_formatted": p_sum["line_21_net_rental_income_formatted"],
                "book_to_tax_bridge": p_sum["book_to_tax_bridge"],
            }
        )

    combined_agg = _aggregate_entity_rows(
        list(combined_by_acct.values()),
        line_catalog=SCHEDULE_E_LINES,
        default_tax_map=DEFAULT_SCHEDULE_E_TAX_MAP,
        tax_map=tax_map,
        smb=smb,
        other_deduction_line_key="L19_other",
    )
    combined_sum = _summarize_schedule_e_agg(combined_agg)
    eq = combined_agg["equity_by_code"]
    contributions_cents = eq.get("3100", {}).get("net_credit_cents", 0)
    draws_cents = eq.get("3200", {}).get("net_debit_cents", 0)

    return {
        "slug": resolved_slug,
        "display_name": ext_meta.get("display_name", resolved_slug or db_path.stem),
        "template": "schedule-e-rental",
        "tax_year": year,
        "start_date": start_date,
        "end_date": end_date,
        "fund_code": fund_code or "ALL",
        "has_smb_schema": smb,
        "form": "Form 1040 Schedule E (Part I — Supplemental Income and Loss: Rental Real Estate)",
        "properties": properties,
        "property_count": len(properties),
        "income_lines": combined_sum["income_lines"],
        "expense_lines": combined_sum["expense_lines"],
        "line_19_other_group": combined_sum["line_19_other_group"],
        "other_expenses_detail": combined_agg["other_accounts"],
        "nondeductible_items": combined_agg["nondeductible_accounts"],
        "unmapped_accounts": combined_agg["unmapped_pnl_accounts"],
        "lines": combined_agg["active_lines"],
        "all_lines": [combined_agg["all_lines_by_key"][k] for k in combined_agg["ordered_keys"] if k != "NONE_nondeductible"],
        "line_3_rents_received_cents": combined_sum["line_3_rents_received_cents"],
        "line_3_rents_received_formatted": combined_sum["line_3_rents_received_formatted"],
        "line_4_royalties_received_cents": combined_sum["line_4_royalties_received_cents"],
        "line_4_royalties_received_formatted": combined_sum["line_4_royalties_received_formatted"],
        "total_income_cents": combined_sum["total_income_cents"],
        "total_income_formatted": combined_sum["total_income_formatted"],
        "line_18_depreciation_cents": combined_sum["line_18_depreciation_cents"],
        "line_18_depreciation_formatted": combined_sum["line_18_depreciation_formatted"],
        "line_19_other_cents": combined_sum["line_19_other_cents"],
        "line_19_other_formatted": combined_sum["line_19_other_formatted"],
        "line_20_total_expenses_cents": combined_sum["line_20_total_expenses_cents"],
        "line_20_total_expenses_formatted": combined_sum["line_20_total_expenses_formatted"],
        "line_21_net_rental_income_cents": combined_sum["line_21_net_rental_income_cents"],
        "line_21_net_rental_income": combined_sum["line_21_net_rental_income"],
        "line_21_net_rental_income_formatted": combined_sum["line_21_net_rental_income_formatted"],
        "tax_net_income_cents": combined_sum["line_21_net_rental_income_cents"],
        "tax_net_income": combined_sum["line_21_net_rental_income"],
        "tax_net_income_formatted": combined_sum["line_21_net_rental_income_formatted"],
        "book_to_tax_bridge": combined_sum["book_to_tax_bridge"],
        "owner_equity_memo": {
            "owner_contributions_cents": contributions_cents,
            "owner_contributions_formatted": _fmt_cents(contributions_cents),
            "owner_draws_cents": draws_cents,
            "owner_draws_formatted": _fmt_cents(draws_cents),
            "accounts": combined_agg["equity_activity"],
            "note": (
                "Owner Contributions (3100) and Draws/Distributions (3200) are Balance Sheet items "
                "excluded from Schedule E net rental income. Review IRC § 469 passive activity loss limits "
                "before carrying losses to Form 1040."
            ),
        },
    }


def entity_lead_sheet(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fund_code: Optional[str] = None,
    template: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Dispatch to the appropriate deterministic Tax-Line Lead Sheet for a workspace's entity template
    (`schedule-c-cash`, `s-corp-1120s`, `partnership-1065`, or `schedule-e-rental`).
    """
    resolved_template = template
    if not resolved_template:
        con, _, _ = _open_ro(slug, data_dir=data_dir)
        try:
            if has_smb_schema(con):
                row = con.execute("SELECT value FROM ext_meta WHERE key = 'template'").fetchone()
                if row and row["value"]:
                    resolved_template = str(row["value"])
        finally:
            con.close()

    canon = canonical_template_name(resolved_template or "schedule-c-cash")
    if canon == "s-corp-1120s":
        return form_1120s_lead_sheet(
            slug, tax_year=tax_year, start_date=start_date, end_date=end_date, fund_code=fund_code, data_dir=data_dir
        )
    if canon == "partnership-1065":
        return form_1065_lead_sheet(
            slug, tax_year=tax_year, start_date=start_date, end_date=end_date, fund_code=fund_code, data_dir=data_dir
        )
    if canon == "schedule-e-rental":
        return schedule_e_lead_sheet(
            slug, tax_year=tax_year, start_date=start_date, end_date=end_date, fund_code=fund_code, data_dir=data_dir
        )
    return schedule_c_lead_sheet(
        slug, tax_year=tax_year, start_date=start_date, end_date=end_date, fund_code=fund_code, data_dir=data_dir
    )


# ---------------- 4. General Ledger Drill-Down Detail ----------------


def format_source_citation(
    filename: Optional[str],
    page: Optional[int] = None,
    row_index: Optional[int] = None,
) -> Optional[str]:
    """
    Format a deterministic source-lineage citation for a GL row or bank transaction:
      - `filename#p{page}` when `page` is present (e.g. `stmt.pdf#p3`)
      - `filename#r{row_index}` when `page` is absent and `row_index` is present (e.g. `file.csv#r2`)
      - `filename` when neither `page` nor `row_index` is present
      - `None` when `filename` is blank/None
    """
    clean_name = str(filename or "").strip()
    if not clean_name:
        return None
    if page is not None and not isinstance(page, bool):
        return f"{clean_name}#p{int(page)}"
    if row_index is not None and not isinstance(row_index, bool):
        return f"{clean_name}#r{int(row_index)}"
    return clean_name


def general_ledger_detail(
    slug: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    account_code: Optional[str] = None,
    tax_line: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Drill-down General Ledger report returning posted journal lines with
    linked `bank_txn_id`, `raw_description`, `vendor_name`, and `source_document_id`
    from `entry_links` (without duplicating journal lines on multi-link entries).
    """
    sdate = validate_iso_date(start_date, "start_date") if start_date else None
    edate = validate_iso_date(end_date, "end_date") if end_date else None
    if sdate and edate and sdate > edate:
        raise ValueError(f"start_date ({sdate}) must be <= end_date ({edate}).")

    con, db_path, resolved_slug = _open_ro(slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        tax_map = _load_tax_map(con, smb)

        sql = """
            SELECT je.id AS entry_id, je.entry_date, je.fund_code, je.description,
                   je.reference, je.reverses_entry_id, je.entry_hash,
                   jl.id AS line_id, jl.account_code, a.name AS account_name,
                   a.acct_type, jl.debit_cents, jl.credit_cents, jl.memo
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.entry_id
            JOIN accounts a ON a.code = jl.account_code
            WHERE 1=1
        """
        params: List[Any] = []
        if sdate:
            sql += " AND je.entry_date >= ?"
            params.append(sdate)
        if edate:
            sql += " AND je.entry_date <= ?"
            params.append(edate)
        if account_code:
            sql += " AND jl.account_code = ?"
            params.append(str(account_code).strip())
        if tax_line:
            tl = str(tax_line).strip()
            if smb:
                matching_codes = [
                    code for code, cfg in tax_map.items() if cfg.get("tax_line") == tl
                ]
            else:
                matching_codes = [
                    code for code, cfg in DEFAULT_SCHEDULE_C_TAX_MAP.items() if cfg.get("tax_line") == tl
                ]
            if not matching_codes:
                return {
                    "slug": resolved_slug,
                    "db_path": str(db_path),
                    "start_date": sdate,
                    "end_date": edate,
                    "account_code": account_code,
                    "tax_line": tl,
                    "has_smb_schema": smb,
                    "line_count": 0,
                    "entry_count": 0,
                    "total_debit_cents": 0,
                    "total_debit": 0.0,
                    "total_debit_formatted": "$0.00",
                    "total_credit_cents": 0,
                    "total_credit": 0.0,
                    "total_credit_formatted": "$0.00",
                    "net_cents": 0,
                    "net_amount": 0.0,
                    "net_formatted": "$0.00",
                    "source_citations": [],
                    "lines": [],
                }
            placeholders = ",".join("?" for _ in matching_codes)
            sql += f" AND jl.account_code IN ({placeholders})"
            params.extend(matching_codes)

        sql += " ORDER BY je.entry_date ASC, je.id ASC, jl.id ASC"
        rows = con.execute(sql, params).fetchall()

        links_by_entry: Dict[int, List[Dict[str, Any]]] = {}
        if smb and rows:
            bt_cols = {r[1] for r in con.execute("PRAGMA table_info(bank_txns)").fetchall()}
            page_col_sql = "bt.source_page" if "source_page" in bt_cols else "NULL"
            row_col_sql = (
                "COALESCE(bt.source_row_index, bt.row_num)"
                if "source_row_index" in bt_cols
                else "bt.row_num"
            )
            entry_ids = sorted({int(r["entry_id"]) for r in rows})
            # Fetch in chunks of 500 to stay well within SQLite variable limits
            for i in range(0, len(entry_ids), 500):
                chunk = entry_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                link_rows = con.execute(
                    f"""
                    SELECT el.entry_id, el.bank_txn_id,
                           COALESCE(el.source_document_id, ib.source_document_id) AS source_document_id,
                           el.vendor_id, el.link_type,
                           bt.raw_description, bt.norm_payee, bt.signed_cents, bt.txn_date AS bank_txn_date,
                           {page_col_sql} AS source_page,
                           {row_col_sql} AS source_row_index,
                           v.name AS vendor_name,
                           COALESCE(sd.filename, bsd.filename) AS source_filename
                    FROM entry_links el
                    LEFT JOIN bank_txns bt ON bt.id = el.bank_txn_id
                    LEFT JOIN import_batches ib ON ib.id = bt.batch_id
                    LEFT JOIN vendors v ON v.id = el.vendor_id
                    LEFT JOIN source_documents sd ON sd.id = el.source_document_id
                    LEFT JOIN source_documents bsd ON bsd.id = ib.source_document_id
                    WHERE el.entry_id IN ({ph})
                    ORDER BY el.id ASC
                    """,
                    chunk,
                ).fetchall()
                for lr in link_rows:
                    ld = dict(lr)
                    ld["source_file"] = ld.get("source_filename")
                    ld["source_citation"] = format_source_citation(
                        ld.get("source_filename"),
                        ld.get("source_page"),
                        ld.get("source_row_index"),
                    )
                    links_by_entry.setdefault(int(lr["entry_id"]), []).append(ld)
    finally:
        con.close()

    out_lines: List[Dict[str, Any]] = []
    tot_dr = 0
    tot_cr = 0
    seen_entries: set[int] = set()

    for r in rows:
        eid = int(r["entry_id"])
        seen_entries.add(eid)
        dr_cents = int(r["debit_cents"])
        cr_cents = int(r["credit_cents"])
        tot_dr += dr_cents
        tot_cr += cr_cents
        elinks = links_by_entry.get(eid, [])
        primary = elinks[0] if elinks else {}

        # Prefer first non-null across links for vendor_name / bank_txn_id / source_document_id
        bank_txn_id = next((lk["bank_txn_id"] for lk in elinks if lk.get("bank_txn_id") is not None), None)
        raw_description = next((lk["raw_description"] for lk in elinks if lk.get("raw_description")), None)
        norm_payee = next((lk["norm_payee"] for lk in elinks if lk.get("norm_payee")), None)
        vendor_id = next((lk["vendor_id"] for lk in elinks if lk.get("vendor_id") is not None), None)
        vendor_name = next((lk["vendor_name"] for lk in elinks if lk.get("vendor_name")), None)
        source_document_id = next(
            (lk["source_document_id"] for lk in elinks if lk.get("source_document_id") is not None),
            None,
        )
        source_filename = next((lk["source_filename"] for lk in elinks if lk.get("source_filename")), None)
        lineage_link = next(
            (
                lk
                for lk in elinks
                if lk.get("bank_txn_id") is not None
                and (
                    lk.get("source_filename")
                    or lk.get("source_page") is not None
                    or lk.get("source_row_index") is not None
                )
            ),
            None,
        )
        if lineage_link is None:
            lineage_link = next(
                (lk for lk in elinks if lk.get("source_filename")),
                {},
            )
        source_file = lineage_link.get("source_filename") or source_filename
        source_page = lineage_link.get("source_page")
        source_row_index = lineage_link.get("source_row_index")
        source_citation = format_source_citation(source_file, source_page, source_row_index)

        acct_tmap = tax_map.get(r["account_code"])
        line_tax_line = str(acct_tmap["tax_line"]) if acct_tmap else None

        out_lines.append(
            {
                "entry_id": eid,
                "line_id": int(r["line_id"]),
                "entry_date": r["entry_date"],
                "fund_code": r["fund_code"],
                "description": r["description"],
                "reference": r["reference"],
                "reverses_entry_id": r["reverses_entry_id"],
                "entry_hash": str(r["entry_hash"])[:16],
                "account_code": r["account_code"],
                "account_name": r["account_name"],
                "acct_type": r["acct_type"],
                "tax_line": line_tax_line,
                "debit_cents": dr_cents,
                "debit": from_cents(dr_cents),
                "debit_formatted": _fmt_cents(dr_cents),
                "credit_cents": cr_cents,
                "credit": from_cents(cr_cents),
                "credit_formatted": _fmt_cents(cr_cents),
                "memo": r["memo"],
                "bank_txn_id": bank_txn_id,
                "raw_description": raw_description,
                "norm_payee": norm_payee,
                "vendor_id": vendor_id,
                "vendor_name": vendor_name,
                "source_document_id": source_document_id,
                "source_filename": source_filename,
                "source_file": source_file,
                "source_page": source_page,
                "source_row_index": source_row_index,
                "source_citation": source_citation,
                "link_type": primary.get("link_type"),
                "links": elinks,
            }
        )

    net_cents = tot_dr - tot_cr
    source_citations = sorted(
        {str(ln["source_citation"]) for ln in out_lines if ln.get("source_citation")}
    )
    return {
        "slug": resolved_slug,
        "db_path": str(db_path),
        "start_date": sdate,
        "end_date": edate,
        "account_code": account_code,
        "tax_line": tax_line,
        "has_smb_schema": smb,
        "line_count": len(out_lines),
        "entry_count": len(seen_entries),
        "total_debit_cents": tot_dr,
        "total_debit": from_cents(tot_dr),
        "total_debit_formatted": _fmt_cents(tot_dr),
        "total_credit_cents": tot_cr,
        "total_credit": from_cents(tot_cr),
        "total_credit_formatted": _fmt_cents(tot_cr),
        "net_cents": net_cents,
        "net_amount": from_cents(net_cents),
        "net_formatted": _fmt_cents(net_cents),
        "source_citations": source_citations,
        "lines": out_lines,
    }


# ---------------- 5. Form 1040-ES Safe-Harbor Planner ----------------


def estimate_1040_es_safe_harbor(
    slug: str,
    *,
    tax_year: int = 2026,
    annualization_factor: Union[str, Decimal] = "1",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Form 1040-ES Safe-Harbor & Federal Estimated Tax Planning Worksheet.

    Composes Schedule C Line 31 tax profit + `tax_profile` + `est_tax_payments`
    with deterministic `calc_schedule_se`, `calc_qbi_199a`, and `calc_tax1040`
    calculations, comparing the 90% current-year target against the 100% / 110%
    prior-year safe harbor (`IRC § 6654(d)(1)(C)`).
    """
    year = _validate_tax_year(tax_year, require_supported=True)
    ann_factor = D(annualization_factor)
    if ann_factor <= Decimal("0"):
        raise ValueError(f"annualization_factor must be > 0, got {annualization_factor!r}")

    lead = entity_lead_sheet(slug, tax_year=year, data_dir=data_dir)
    ws_tpl = canonical_template_name(str(lead.get("template") or "schedule-c-cash"))
    tax_form_label = str(lead.get("form") or "Schedule C (Form 1040)")

    def _ann_cents(raw_cents: int) -> int:
        return int((Decimal(int(raw_cents)) * ann_factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    all_lines_by_key = {
        str(ln.get("tax_line") or ln.get("key") or ""): int(ln.get("tax_cents") or 0)
        for ln in (lead.get("all_lines") or lead.get("lines") or [])
    }

    if ws_tpl == "s-corp-1120s":
        ytd_profit_cents = int(lead["line_21_ordinary_income_cents"])
        ytd_gp_cents = 0
        ytd_entity_w2_cents = max(
            0,
            int(lead.get("line_7_officer_comp_cents") or 0)
            + int(all_lines_by_key.get("L8_salaries_wages", 0)),
        )
    elif ws_tpl == "partnership-1065":
        ytd_ord_cents = int(lead["line_22_ordinary_income_cents"])
        ytd_gp_cents = int(lead.get("line_10_guaranteed_payments_cents") or 0)
        ytd_profit_cents = ytd_ord_cents + ytd_gp_cents
        ytd_entity_w2_cents = max(0, int(all_lines_by_key.get("L9_salaries_wages", 0)))
    elif ws_tpl == "schedule-e-rental":
        ytd_profit_cents = int(lead["line_21_net_rental_income_cents"])
        ytd_gp_cents = 0
        ytd_entity_w2_cents = 0
    else:
        ytd_profit_cents = int(lead["line_31_tentative_profit_cents"])
        ytd_gp_cents = 0
        ytd_entity_w2_cents = max(
            0,
            sum(
                int(ln.get("tax_cents") or 0)
                for ln in (lead.get("lines") or [])
                if str(ln.get("tax_line") or ln.get("key") or "") == "L26_wages"
            ),
        )

    projected_profit_cents = _ann_cents(ytd_profit_cents)
    projected_gp_cents = _ann_cents(ytd_gp_cents)
    projected_entity_w2_cents = _ann_cents(ytd_entity_w2_cents)

    con, db_path, resolved_slug = _open_ro(slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        profile: Dict[str, Any] = {
            "tax_year": year,
            "entity_type": get_entity_type_for_template(ws_tpl),
            "filing_status": "single",
            "accounting_basis": "cash",
            "prior_year_tax_cents": 0,
            "prior_year_agi_cents": 0,
            "w2_wages_cents": 0,
            "is_sstb": None,
        }
        payments: List[Dict[str, Any]] = []
        tax_profile_configured = False
        if smb:
            prow = con.execute(
                "SELECT * FROM tax_profile WHERE tax_year = ?",
                (year,),
            ).fetchone()
            if prow is None:
                prow = con.execute(
                    "SELECT * FROM tax_profile ORDER BY tax_year DESC LIMIT 1"
                ).fetchone()
            if prow is not None:
                profile = dict(prow)
                tax_profile_configured = True

            pay_rows = con.execute(
                """
                SELECT id, tax_year, quarter, paid_date, amount_cents, jurisdiction, reference
                FROM est_tax_payments
                WHERE tax_year = ? AND LOWER(jurisdiction) = 'federal'
                ORDER BY quarter ASC, paid_date ASC, id ASC
                """,
                (year,),
            ).fetchall()
            payments = [dict(r) for r in pay_rows]
    finally:
        con.close()

    filing_status = str(profile.get("filing_status", "single")).strip().lower()
    prior_year_tax_cents = int(profile.get("prior_year_tax_cents", 0))
    prior_year_agi_cents = int(profile.get("prior_year_agi_cents", 0))
    w2_wages_cents = int(profile.get("w2_wages_cents", 0))
    raw_sstb = profile.get("is_sstb") if tax_profile_configured else None
    is_sstb: Optional[bool] = None if raw_sstb is None else bool(raw_sstb)

    advisories: List[str] = []

    # Entity-specific Schedule SE & QBI base rules:
    # - S-Corp (IRC § 1366 / Rev. Rul. 59-221): K-1 ordinary income is EXEMPT from Schedule SE tax.
    # - Schedule E Rental (IRC § 1402(a)(1)): rental real estate income is EXEMPT from Schedule SE tax.
    # - Partnership 1065 (IRC § 1402(a) / § 707(c) / § 199A(c)(4)(B)): Guaranteed payments are subject to SE tax
    #   and EXCLUDED from the § 199A QBI base.
    if ws_tpl == "s-corp-1120s":
        se_calc: Dict[str, Any] = {
            "exempt": True,
            "authority": "IRC § 1366; Rev. Rul. 59-221",
            "total_se_and_addl_medicare": 0.0,
            "deductible_half_se_tax": 0.0,
        }
        se_tax_cents = 0
        deductible_half_se_cents = 0
        projected_agi_cents = w2_wages_cents + projected_profit_cents
        qbi_base_cents = max(0, projected_profit_cents)
        if lead.get("shareholder_equity_memo", {}).get("reasonable_compensation_review_flag"):
            advisories.append(
                "S-Corp Reasonable Compensation Warning (Rev. Rul. 74-44): Shareholder distributions (3200) were paid "
                "with $0.00 Officer Compensation (Line 7 / 6070). Confirm reasonable W-2 officer salary before relying on SE-exempt K-1 flow-through."
            )
        if w2_wages_cents == 0 and int(lead.get("line_7_officer_comp_cents") or 0) > 0:
            advisories.append(
                "S-Corp Officer W-2 Reminder: Line 7 Officer Compensation is deducted from Form 1120-S Line 21 ordinary income; "
                "set `tax_profile.w2_wages_cents` to include the shareholder's Form W-2 Box 1 wages on Form 1040."
            )
    elif ws_tpl == "schedule-e-rental":
        se_calc = {
            "exempt": True,
            "authority": "IRC § 1402(a)(1)",
            "total_se_and_addl_medicare": 0.0,
            "deductible_half_se_tax": 0.0,
        }
        se_tax_cents = 0
        deductible_half_se_cents = 0
        if projected_profit_cents < 0:
            projected_agi_cents = w2_wages_cents
            advisories.append(
                f"IRC § 469 Passive Activity Loss Advisory: Projected Schedule E net rental loss ({_fmt_cents(projected_profit_cents)}) "
                "is conservatively held at $0.00 against W-2/other income (verify $25,000 active participation allowance phaseout $100k–$150k MAGI or § 469(c)(7) RE pro status)."
            )
        else:
            projected_agi_cents = w2_wages_cents + projected_profit_cents
            if projected_profit_cents > 0:
                advisories.append(
                    "Schedule E § 199A Rental Safe Harbor Advisory: Confirm rental activity rises to a § 162 trade or business "
                    "or meets Rev. Proc. 2019-38 (250+ rental service hours) before claiming the § 199A QBI deduction."
                )
        qbi_base_cents = max(0, projected_profit_cents)
    elif ws_tpl == "partnership-1065":
        se_calc = calc_schedule_se(
            net_schedule_c_profit=_cents_to_decimal(projected_profit_cents),
            w2_ss_wages=_cents_to_decimal(w2_wages_cents),
            year=year,
            status=filing_status,
        )
        se_tax_cents = to_cents(se_calc["total_se_and_addl_medicare"])
        deductible_half_se_cents = to_cents(se_calc["deductible_half_se_tax"])
        projected_agi_cents = w2_wages_cents + projected_profit_cents - deductible_half_se_cents
        # IRC § 199A(c)(4)(B): Guaranteed payments (Line 10) are excluded from QBI
        projected_ord_only_cents = projected_profit_cents - projected_gp_cents
        qbi_base_cents = max(0, projected_ord_only_cents - deductible_half_se_cents)
        advisories.append(
            "Form 1065 Partner Allocation Note: Estimates assume 100% general-partner allocable share of Line 22 ordinary income "
            "and Line 10 guaranteed payments (excluded from QBI per IRC § 199A(c)(4)(B)); scale by Schedule K-1 ownership % for multi-partner firms."
        )
    else:
        se_calc = calc_schedule_se(
            net_schedule_c_profit=_cents_to_decimal(projected_profit_cents),
            w2_ss_wages=_cents_to_decimal(w2_wages_cents),
            year=year,
            status=filing_status,
        )
        se_tax_cents = to_cents(se_calc["total_se_and_addl_medicare"])
        deductible_half_se_cents = to_cents(se_calc["deductible_half_se_tax"])
        projected_agi_cents = w2_wages_cents + projected_profit_cents - deductible_half_se_cents
        # Treas. Reg. § 1.199A-3(b)(1)(vi): QBI is reduced by deductible half of SE tax
        qbi_base_cents = max(0, projected_profit_cents - deductible_half_se_cents)

    std_ded_cents = to_cents(STD_DED[year][filing_status])
    taxable_income_before_qbi_cents = max(0, projected_agi_cents - std_ded_cents)
    qbi_thresh_cents = to_cents(QBI_THRESHOLDS[year][filing_status][0])

    qbi_calc = calc_qbi_199a(
        qbi=_cents_to_decimal(qbi_base_cents),
        taxable_income_before_qbi=_cents_to_decimal(taxable_income_before_qbi_cents),
        w2_wages=_cents_to_decimal(projected_entity_w2_cents),
        is_sstb=is_sstb,
        year=year,
        status=filing_status,
    )
    if qbi_calc.get("status") == "NEEDS_FACTS":
        # Conservatively withhold QBI deduction until tax_profile.is_sstb is explicitly configured
        qbi_deduction_cents = 0
        advisories.append(
            f"NEEDS_FACTS (IRC § 199A(d)(2)): `tax_profile.is_sstb` is unconfigured/unknown and projected taxable income "
            f"before QBI ({_fmt_cents(taxable_income_before_qbi_cents)}) exceeds the {year} {filing_status.upper()} "
            f"§ 199A threshold ({_fmt_cents(qbi_thresh_cents)}). Configure tax_profile.is_sstb (true/false); "
            "QBI deduction is conservatively held at $0.00 to avoid underpayment risk."
        )
    else:
        qbi_deduction_cents = to_cents(qbi_calc["qbi_deduction"])
        if not tax_profile_configured:
            advisories.append(
                "No tax_profile row configured; using default filing_status='single', w2_wages=$0.00, "
                "and prior_year_tax=$0.00. Configure tax_profile for client-specific safe-harbor planning."
            )
        elif qbi_base_cents > 0 and taxable_income_before_qbi_cents > qbi_thresh_cents and is_sstb is False:
            advisories.append(
                f"Confirm tax_profile.is_sstb (IRC § 199A(d)(2)): projected taxable income before QBI "
                f"({_fmt_cents(taxable_income_before_qbi_cents)}) exceeds the {year} {filing_status.upper()} "
                f"§ 199A threshold ({_fmt_cents(qbi_thresh_cents)}) while tax_profile.is_sstb is 0 (non-SSTB). "
                "Verify whether this business is a Specified Service Trade or Business "
                "(consulting, legal, accounting, medical, actuarial, financial/brokerage, athletics, or performing arts) "
                "before relying on the § 199A deduction."
            )

    tax1040_calc = calc_tax1040(
        agi=_cents_to_decimal(max(0, projected_agi_cents)),
        year=year,
        status=filing_status,
        qbi_deduction=_cents_to_decimal(qbi_deduction_cents),
    )
    ordinary_income_tax_cents = to_cents(tax1040_calc["ordinary_income_tax"])
    projected_total_federal_tax_cents = ordinary_income_tax_cents + se_tax_cents
    current_year_90pct_target_cents = _apply_bps(projected_total_federal_tax_cents, 9000)

    # Prior-year safe harbor (100% or 110% per IRC § 6654(d)(1)(C))
    prior_safe_harbor_bps = get_safe_harbor_prior_tax_bps(prior_year_agi_cents, filing_status)
    prior_year_known = prior_year_tax_cents > 0
    prior_year_safe_harbor_cents: Optional[int] = (
        _apply_bps(prior_year_tax_cents, prior_safe_harbor_bps) if prior_year_known else None
    )

    if prior_year_safe_harbor_cents is not None:
        required_annual_payment_cents = min(
            prior_year_safe_harbor_cents, current_year_90pct_target_cents
        )
        binding_safe_harbor = (
            "prior_year_safe_harbor"
            if prior_year_safe_harbor_cents <= current_year_90pct_target_cents
            else "current_year_90pct"
        )
    else:
        required_annual_payment_cents = current_year_90pct_target_cents
        binding_safe_harbor = "current_year_90pct"

    payments_made_cents = sum(int(p["amount_cents"]) for p in payments)
    remaining_due_cents = max(0, required_annual_payment_cents - payments_made_cents)
    overpayment_cents = max(0, payments_made_cents - required_annual_payment_cents)
    quarterly_installment_cents = int(
        (Decimal(required_annual_payment_cents) / Decimal("4")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )

    return {
        "banner": "Planning Worksheet — Not a Tax Return",
        "disclaimer": (
            "Planning Worksheet — Not a Tax Return. Estimates federal Form 1040-ES safe-harbor "
            "payments from Schedule C books and profile inputs only; not tax filing advice."
        ),
        "slug": resolved_slug,
        "db_path": str(db_path),
        "template": ws_tpl,
        "entity_type": str(profile.get("entity_type") or get_entity_type_for_template(ws_tpl)),
        "tax_form": tax_form_label,
        "tax_year": year,
        "filing_status": filing_status,
        "annualization_factor": str(ann_factor),
        "has_smb_schema": smb,
        "tax_profile_configured": tax_profile_configured,
        "advisories": advisories,
        "authority": TAX_AUTHORITIES["safe_harbor_1040es"],
        # Inputs & entity pass-through / Schedule C basis
        "ytd_entity_tax_income_cents": ytd_profit_cents,
        "ytd_entity_tax_income_formatted": _fmt_cents(ytd_profit_cents),
        "projected_entity_tax_income_cents": projected_profit_cents,
        "projected_entity_tax_income_formatted": _fmt_cents(projected_profit_cents),
        "entity_qbi_w2_wages_cents": projected_entity_w2_cents,
        "entity_qbi_w2_wages_formatted": _fmt_cents(projected_entity_w2_cents),
        "projected_guaranteed_payments_cents": projected_gp_cents,
        "qbi_base_cents": qbi_base_cents,
        "ytd_schedule_c_profit_cents": ytd_profit_cents,
        "ytd_schedule_c_profit": from_cents(ytd_profit_cents),
        "ytd_schedule_c_profit_formatted": _fmt_cents(ytd_profit_cents),
        "projected_schedule_c_profit_cents": projected_profit_cents,
        "projected_schedule_c_profit": from_cents(projected_profit_cents),
        "projected_schedule_c_profit_formatted": _fmt_cents(projected_profit_cents),
        "w2_wages_cents": w2_wages_cents,
        "w2_wages": from_cents(w2_wages_cents),
        "w2_wages_formatted": _fmt_cents(w2_wages_cents),
        "is_sstb": is_sstb,
        # Deterministic component breakdown
        "deductible_half_se_cents": deductible_half_se_cents,
        "deductible_half_se": from_cents(deductible_half_se_cents),
        "deductible_half_se_formatted": _fmt_cents(deductible_half_se_cents),
        "projected_agi_cents": projected_agi_cents,
        "projected_agi": from_cents(projected_agi_cents),
        "projected_agi_formatted": _fmt_cents(projected_agi_cents),
        "standard_deduction_cents": std_ded_cents,
        "standard_deduction": from_cents(std_ded_cents),
        "standard_deduction_formatted": _fmt_cents(std_ded_cents),
        "qbi_deduction_cents": qbi_deduction_cents,
        "qbi_deduction": from_cents(qbi_deduction_cents),
        "qbi_deduction_formatted": _fmt_cents(qbi_deduction_cents),
        "ordinary_income_tax_cents": ordinary_income_tax_cents,
        "ordinary_income_tax": from_cents(ordinary_income_tax_cents),
        "ordinary_income_tax_formatted": _fmt_cents(ordinary_income_tax_cents),
        "se_tax_cents": se_tax_cents,
        "se_tax": from_cents(se_tax_cents),
        "se_tax_formatted": _fmt_cents(se_tax_cents),
        "projected_total_federal_tax_cents": projected_total_federal_tax_cents,
        "projected_total_federal_tax": from_cents(projected_total_federal_tax_cents),
        "projected_total_federal_tax_formatted": _fmt_cents(projected_total_federal_tax_cents),
        # Safe Harbor comparison
        "current_year_90pct_target_cents": current_year_90pct_target_cents,
        "current_year_90pct_target": from_cents(current_year_90pct_target_cents),
        "current_year_90pct_target_formatted": _fmt_cents(current_year_90pct_target_cents),
        "prior_year_agi_cents": prior_year_agi_cents,
        "prior_year_agi": from_cents(prior_year_agi_cents),
        "prior_year_agi_formatted": _fmt_cents(prior_year_agi_cents),
        "prior_year_tax_cents": prior_year_tax_cents,
        "prior_year_tax": from_cents(prior_year_tax_cents),
        "prior_year_tax_formatted": _fmt_cents(prior_year_tax_cents),
        "prior_year_safe_harbor_bps": prior_safe_harbor_bps,
        "prior_year_safe_harbor_pct": f"{prior_safe_harbor_bps // 100}%",
        "prior_year_safe_harbor_known": prior_year_known,
        "prior_year_safe_harbor_cents": prior_year_safe_harbor_cents,
        "prior_year_safe_harbor": (
            from_cents(prior_year_safe_harbor_cents) if prior_year_safe_harbor_cents is not None else None
        ),
        "prior_year_safe_harbor_formatted": (
            _fmt_cents(prior_year_safe_harbor_cents) if prior_year_safe_harbor_cents is not None else "N/A"
        ),
        "binding_safe_harbor": binding_safe_harbor,
        "required_annual_payment_cents": required_annual_payment_cents,
        "required_annual_payment": from_cents(required_annual_payment_cents),
        "required_annual_payment_formatted": _fmt_cents(required_annual_payment_cents),
        "quarterly_installment_cents": quarterly_installment_cents,
        "quarterly_installment": from_cents(quarterly_installment_cents),
        "quarterly_installment_formatted": _fmt_cents(quarterly_installment_cents),
        # Payments & remaining due
        "payments_made_cents": payments_made_cents,
        "payments_made": from_cents(payments_made_cents),
        "payments_made_formatted": _fmt_cents(payments_made_cents),
        "remaining_due_cents": remaining_due_cents,
        "remaining_due": from_cents(remaining_due_cents),
        "remaining_due_formatted": _fmt_cents(remaining_due_cents),
        "overpayment_cents": overpayment_cents,
        "overpayment": from_cents(overpayment_cents),
        "overpayment_formatted": _fmt_cents(overpayment_cents),
        "payments": [
            {
                **p,
                "amount": from_cents(int(p["amount_cents"])),
                "amount_formatted": _fmt_cents(int(p["amount_cents"])),
            }
            for p in payments
        ],
        "components": {
            "schedule_se": se_calc,
            "qbi_199a": qbi_calc,
            "tax_1040": tax1040_calc,
        },
        "scope_limitations": [
            "Planning Worksheet — Not a Tax Return.",
            "Excludes Alternative Minimum Tax (AMT), tax credits (CTC, EITC, AOTC, PTC), preferential LTCG/qualified dividend rates, and Form 8960 3.8% NIIT.",
            "Excludes W-2 federal income tax withholding, itemized deductions/SALT cap overrides, SEP-IRA/Solo 401(k)/self-employed health insurance adjustments, and state/local income taxes.",
            "Assumes equal quarterly installments; does not model Form 2210 Schedule AI annualized income installment exceptions or seasonal income timing.",
        ],
    }


# ---------------- 6. Multi-Client Firm Overview Dashboard ----------------


def firm_overview_dashboard(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """
    Iterate all registered workspaces strictly read-only and summarize per-client
    health metrics for the CPA Firm Overview dashboard.
    """
    from .tax_1099 import compute_1099_nec_worksheet

    workspaces = list_workspaces(data_dir=data_dir)
    clients: List[Dict[str, Any]] = []

    for ws in workspaces:
        slug = ws["slug"]
        db_path = Path(ws["books_db"])
        tax_year = ws.get("tax_year") or 2026
        effective_1099_year = tax_year if tax_year in SUPPORTED_TAX_YEARS else 2026

        if not db_path.is_file():
            clients.append(
                {
                    "slug": slug,
                    "display_name": ws["display_name"],
                    "template": ws["template"],
                    "tax_year": tax_year,
                    "exists": False,
                    "has_smb_schema": False,
                    "needs_review_count": 0,
                    "ready_unposted_count": 0,
                    "ask_client_count": 0,
                    "unreconciled_batches_count": 0,
                    "reconciled_statements_count": 0,
                    "missing_w9_1099_count": 0,
                    "active_period_lock": None,
                    "chain_valid": False,
                    "head_hash": "",
                    "entries_verified": 0,
                    "error": f"Ledger file missing: {db_path}",
                }
            )
            continue

        chain = verify_chain(db_path)
        chain_valid = bool(chain.get("valid"))
        head_hash = str(chain.get("head_hash", ""))
        entries_verified = int(chain.get("entries_verified", 0))

        con = open_workspace_ledger_ro(slug, data_dir=data_dir)
        try:
            smb = has_smb_schema(con)
            if smb:
                needs_review_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM txn_review WHERE status = 'needs_review'"
                    ).fetchone()[0]
                )
                ready_unposted_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM txn_review WHERE status = 'ready'"
                    ).fetchone()[0]
                )
                ask_client_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM txn_review WHERE status = 'ask_client'"
                    ).fetchone()[0]
                )
                unreconciled_batches_count = int(
                    con.execute(
                        """
                        SELECT COUNT(*)
                        FROM import_batches ib
                        WHERE NOT EXISTS (
                            SELECT 1 FROM recon_statements rs
                            WHERE rs.status = 'reconciled'
                              AND (
                                  rs.batch_id = ib.id
                                  OR (
                                      rs.bank_account_id = ib.bank_account_id
                                      AND rs.period_start = ib.period_start
                                      AND rs.period_end = ib.period_end
                                  )
                              )
                        )
                        """
                    ).fetchone()[0]
                )
                reconciled_statements_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM recon_statements WHERE status = 'reconciled'"
                    ).fetchone()[0]
                )
                active_period_lock = get_active_period_lock(con)
            else:
                needs_review_count = 0
                ready_unposted_count = 0
                ask_client_count = 0
                unreconciled_batches_count = 0
                reconciled_statements_count = 0
                active_period_lock = None
        finally:
            con.close()

        missing_w9_1099_count = 0
        if smb:
            ws_1099 = compute_1099_nec_worksheet(
                slug, tax_year=effective_1099_year, data_dir=data_dir
            )
            missing_w9_1099_count = len(ws_1099["w9_chase_list"])

        clients.append(
            {
                "slug": slug,
                "display_name": ws["display_name"],
                "template": ws["template"],
                "tax_year": tax_year,
                "exists": True,
                "has_smb_schema": smb,
                "needs_review_count": needs_review_count,
                "ready_unposted_count": ready_unposted_count,
                "ask_client_count": ask_client_count,
                "unreconciled_batches_count": unreconciled_batches_count,
                "reconciled_statements_count": reconciled_statements_count,
                "missing_w9_1099_count": missing_w9_1099_count,
                "active_period_lock": active_period_lock,
                "chain_valid": chain_valid,
                "head_hash": head_hash,
                "entries_verified": entries_verified,
            }
        )

    return {
        "client_count": len(clients),
        "all_chains_valid": all(c["chain_valid"] for c in clients) if clients else True,
        "totals": {
            "needs_review_count": sum(c["needs_review_count"] for c in clients),
            "ready_unposted_count": sum(c["ready_unposted_count"] for c in clients),
            "ask_client_count": sum(c["ask_client_count"] for c in clients),
            "unreconciled_batches_count": sum(c["unreconciled_batches_count"] for c in clients),
            "reconciled_statements_count": sum(c["reconciled_statements_count"] for c in clients),
            "missing_w9_1099_count": sum(c["missing_w9_1099_count"] for c in clients),
        },
        "clients": clients,
    }


def cash_flow_direct(
    slug_or_db: Union[str, Path],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    fund_code: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    ASC 230 Direct-Method Statement of Cash Flows using `account_tax_map.cash_flow_section`
    (`operating`, `investing`, `financing`, `cash`) with exact integer-cent tie-out:
      `opening_cash_cents + net_change_in_cash_cents == ending_cash_cents` (`variance_cents == 0`).

    Double-entry exactness:
      For every balanced journal entry in `[start_date, end_date]` touching any `cash` account,
      `sum_cash(debit - credit) == sum_noncash(credit - debit)` holds identically in exact cents.
      Pure cash-to-cash transfers (e.g., Checking <-> Savings) have `cash_delta == 0` and are
      excluded from section totals while reported in `internal_cash_transfers_excluded_count`.
    """
    con, _, resolved_slug = _open_ro(slug_or_db, data_dir=data_dir)
    try:
        if start_date is None or end_date is None:
            _, fy_start, fy_end = _resolve_report_fiscal_period(
                con, resolved_slug, data_dir=data_dir
            )
            s_date = validate_iso_date(start_date, "start_date") if start_date is not None else fy_start
            e_date = validate_iso_date(end_date, "end_date") if end_date is not None else fy_end
        else:
            s_date = validate_iso_date(start_date, "start_date")
            e_date = validate_iso_date(end_date, "end_date")
        if s_date > e_date:
            raise ValueError(f"start_date ({s_date}) cannot be after end_date ({e_date}).")

        smb = has_smb_schema(con)
        acct_rows = con.execute(
            "SELECT code, name, acct_type FROM accounts ORDER BY code ASC"
        ).fetchall()
        acct_info: Dict[str, Dict[str, str]] = {
            r["code"]: {"name": r["name"], "acct_type": r["acct_type"]} for r in acct_rows
        }

        cf_map: Dict[str, str] = {}
        for code, cfg in DEFAULT_SCHEDULE_C_TAX_MAP.items():
            cf_map[code] = str(cfg.get("cash_flow_section", "operating"))
        if "1000" in acct_info and acct_info["1000"]["acct_type"] == "ASSET":
            cf_map.setdefault("1000", "cash")
        if smb:
            for r in con.execute(
                "SELECT account_code, cash_flow_section FROM account_tax_map"
            ).fetchall():
                cf_map[r["account_code"]] = str(r["cash_flow_section"] or "operating")
            # Ensure every checking/savings bank_account is treated as 'cash'
            for r in con.execute(
                "SELECT account_code FROM bank_accounts WHERE kind IN ('checking', 'savings')"
            ).fetchall():
                cf_map[r["account_code"]] = "cash"

        cash_codes = sorted(
            code
            for code in acct_info
            if cf_map.get(code) == "cash"
        )
        cash_code_set = set(cash_codes)

        def _cash_balance_as_of(
            date_op: str, cutoff_date: str, *, include_rollfwd_on_date: bool = False
        ) -> Tuple[int, List[Dict[str, Any]]]:
            if not cash_codes:
                return 0, []
            placeholders = ",".join("?" for _ in cash_codes)
            fund_clause = "AND je.fund_code = ?" if fund_code else ""
            if include_rollfwd_on_date:
                date_clause = "(je.entry_date < ? OR (je.entry_date = ? AND je.reference LIKE 'ROLLFWD:%'))"
                params: List[Any] = [cutoff_date, cutoff_date]
            else:
                date_clause = f"je.entry_date {date_op} ?"
                params = [cutoff_date]
            if fund_code:
                params.append(fund_code)
            params.extend(cash_codes)
            rows = con.execute(
                f"""
                SELECT jl.account_code,
                       COALESCE(SUM(jl.debit_cents), 0) AS dr,
                       COALESCE(SUM(jl.credit_cents), 0) AS cr
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                WHERE {date_clause}
                  {fund_clause}
                  AND jl.account_code IN ({placeholders})
                GROUP BY jl.account_code
                ORDER BY jl.account_code ASC
                """,
                params,
            ).fetchall()
            bal_by_code = {r["account_code"]: int(r["dr"]) - int(r["cr"]) for r in rows}
            total = 0
            breakdown: List[Dict[str, Any]] = []
            for code in cash_codes:
                bal = bal_by_code.get(code, 0)
                total += bal
                breakdown.append(
                    {
                        "account_code": code,
                        "account_name": acct_info[code]["name"],
                        "balance_cents": bal,
                        "balance_formatted": _fmt_cents(bal),
                    }
                )
            return total, breakdown

        opening_cash_cents, opening_cash_accounts = _cash_balance_as_of(
            "<", s_date, include_rollfwd_on_date=True
        )
        ending_cash_cents, ending_cash_accounts = _cash_balance_as_of("<=", e_date)

        # Fetch all journal lines in [s_date, e_date], excluding ROLLFWD: opening entries on s_date
        # (their cash leg is already included in opening_cash_cents so carried-forward BS accounts
        # never fabricate fake Operating/Investing/Financing cash flows).
        period_sql = """
            SELECT je.id AS entry_id,
                   je.entry_date,
                   jl.account_code,
                   jl.debit_cents,
                   jl.credit_cents
            FROM journal_entries je
            JOIN journal_lines jl ON jl.entry_id = je.id
            WHERE je.entry_date >= ?
              AND je.entry_date <= ?
              AND NOT (je.entry_date = ? AND je.reference LIKE 'ROLLFWD:%')
        """
        period_params: List[Any] = [s_date, e_date, s_date]
        if fund_code:
            period_sql += " AND je.fund_code = ?"
            period_params.append(fund_code)
        period_sql += " ORDER BY je.id ASC, jl.id ASC"
        period_lines = con.execute(period_sql, period_params).fetchall()

        entries_map: Dict[int, List[sqlite3.Row]] = {}
        for row in period_lines:
            entries_map.setdefault(int(row["entry_id"]), []).append(row)

        # Aggregate non-cash counterpart cash effects by (section, account_code)
        section_buckets: Dict[str, Dict[str, Dict[str, int]]] = {
            "operating": {},
            "investing": {},
            "financing": {},
        }
        internal_cash_transfers_excluded_count = 0
        non_cash_activity_entry_count = 0
        cash_affecting_entry_count = 0
        non_cash_supplemental: List[Dict[str, Any]] = []

        for eid, lines in entries_map.items():
            has_cash_line = any(r["account_code"] in cash_code_set for r in lines)
            if not has_cash_line:
                non_cash_activity_entry_count += 1
                continue
            cash_delta = sum(
                int(r["debit_cents"]) - int(r["credit_cents"])
                for r in lines
                if r["account_code"] in cash_code_set
            )
            if cash_delta == 0:
                internal_cash_transfers_excluded_count += 1
                continue

            cash_affecting_entry_count += 1
            # Build non-cash counterpart legs: [account_code, section, effect_cents]
            non_cash_legs: List[List[Any]] = []
            for r in lines:
                code = r["account_code"]
                if code in cash_code_set:
                    continue
                # Non-cash counterpart cash effect = credit - debit
                effect = int(r["credit_cents"]) - int(r["debit_cents"])
                if effect == 0:
                    continue
                sec = cf_map.get(code, "operating")
                if sec not in section_buckets:
                    sec = "operating"
                non_cash_legs.append([code, sec, effect])

            # ASC 230-10-50-3: Detect compound entries containing both a cash leg AND
            # opposing non-cash investing/financing legs (e.g., DR Equipment $100k,
            # CR Cash $20k, CR Loan $80k). Cap Investing/Financing cash flows at the
            # actual cash leg and disclose the non-cash offset in `non_cash_supplemental`.
            inv_fin_same = [
                i for i, leg in enumerate(non_cash_legs)
                if leg[1] in ("investing", "financing") and (leg[2] > 0) == (cash_delta > 0)
            ]
            inv_fin_opp = [
                i for i, leg in enumerate(non_cash_legs)
                if leg[1] in ("investing", "financing") and (leg[2] > 0) != (cash_delta > 0)
            ]
            if inv_fin_same and inv_fin_opp:
                same_total = sum(abs(int(non_cash_legs[i][2])) for i in inv_fin_same)
                opp_total = sum(abs(int(non_cash_legs[i][2])) for i in inv_fin_opp)
                offset_cents = min(same_total, opp_total)
                if offset_cents > 0:
                    offset_details: List[Dict[str, Any]] = []
                    rem = offset_cents
                    for i in inv_fin_same:
                        if rem <= 0:
                            break
                        eff = int(non_cash_legs[i][2])
                        take = min(abs(eff), rem)
                        non_cash_legs[i][2] = eff - take if eff > 0 else eff + take
                        rem -= take
                        offset_details.append(
                            {
                                "account_code": str(non_cash_legs[i][0]),
                                "account_name": acct_info.get(str(non_cash_legs[i][0]), {}).get("name", str(non_cash_legs[i][0])),
                                "section": str(non_cash_legs[i][1]),
                                "non_cash_cents": take,
                                "non_cash_formatted": _fmt_cents(take),
                            }
                        )
                    rem = offset_cents
                    for i in inv_fin_opp:
                        if rem <= 0:
                            break
                        eff = int(non_cash_legs[i][2])
                        take = min(abs(eff), rem)
                        non_cash_legs[i][2] = eff - take if eff > 0 else eff + take
                        rem -= take
                        offset_details.append(
                            {
                                "account_code": str(non_cash_legs[i][0]),
                                "account_name": acct_info.get(str(non_cash_legs[i][0]), {}).get("name", str(non_cash_legs[i][0])),
                                "section": str(non_cash_legs[i][1]),
                                "non_cash_cents": take,
                                "non_cash_formatted": _fmt_cents(take),
                            }
                        )
                    non_cash_supplemental.append(
                        {
                            "entry_id": eid,
                            "entry_date": str(lines[0]["entry_date"]),
                            "standard": "ASC 230-10-50-3",
                            "amount_cents": offset_cents,
                            "amount": from_cents(offset_cents),
                            "amount_formatted": _fmt_cents(offset_cents),
                            "accounts": offset_details,
                        }
                    )

            for code, sec, effect in non_cash_legs:
                if effect == 0:
                    continue
                agg = section_buckets[sec].setdefault(
                    code, {"inflows_cents": 0, "outflows_cents": 0, "net_cents": 0, "entry_count": 0}
                )
                if effect > 0:
                    agg["inflows_cents"] += effect
                else:
                    agg["outflows_cents"] += -effect
                agg["net_cents"] += effect
                agg["entry_count"] += 1

        def _finalize_section(sec_name: str) -> Tuple[List[Dict[str, Any]], int, int, int]:
            items: List[Dict[str, Any]] = []
            tot_in = 0
            tot_out = 0
            tot_net = 0
            for code in sorted(section_buckets[sec_name].keys()):
                agg = section_buckets[sec_name][code]
                if agg["net_cents"] == 0 and agg["inflows_cents"] == 0 and agg["outflows_cents"] == 0:
                    continue
                tot_in += agg["inflows_cents"]
                tot_out += agg["outflows_cents"]
                tot_net += agg["net_cents"]
                items.append(
                    {
                        "account_code": code,
                        "account_name": acct_info.get(code, {}).get("name", code),
                        "acct_type": acct_info.get(code, {}).get("acct_type", ""),
                        "inflows_cents": agg["inflows_cents"],
                        "inflows_formatted": _fmt_cents(agg["inflows_cents"]),
                        "outflows_cents": agg["outflows_cents"],
                        "outflows_formatted": _fmt_cents(agg["outflows_cents"]),
                        "net_cents": agg["net_cents"],
                        "net_formatted": _fmt_cents(agg["net_cents"]),
                        "entry_count": agg["entry_count"],
                    }
                )
            return items, tot_in, tot_out, tot_net

        op_items, op_in, op_out, op_net = _finalize_section("operating")
        inv_items, inv_in, inv_out, inv_net = _finalize_section("investing")
        fin_items, fin_in, fin_out, fin_net = _finalize_section("financing")

        net_change_in_cash_cents = op_net + inv_net + fin_net
        computed_ending_cash_cents = opening_cash_cents + net_change_in_cash_cents
        variance_cents = ending_cash_cents - computed_ending_cash_cents
        reconciles = variance_cents == 0

        return {
            "standard": "ASC 230 (Direct Method)",
            "fund_code": fund_code or "ALL",
            "start_date": s_date,
            "end_date": e_date,
            "cash_account_codes": cash_codes,
            "operating_activities": op_items,
            "operating_inflows_cents": op_in,
            "operating_outflows_cents": op_out,
            "net_cash_operating_cents": op_net,
            "net_cash_operating_formatted": _fmt_cents(op_net),
            "investing_activities": inv_items,
            "investing_inflows_cents": inv_in,
            "investing_outflows_cents": inv_out,
            "net_cash_investing_cents": inv_net,
            "net_cash_investing_formatted": _fmt_cents(inv_net),
            "financing_activities": fin_items,
            "financing_inflows_cents": fin_in,
            "financing_outflows_cents": fin_out,
            "net_cash_financing_cents": fin_net,
            "net_cash_financing_formatted": _fmt_cents(fin_net),
            "net_change_in_cash_cents": net_change_in_cash_cents,
            "net_change_in_cash_formatted": _fmt_cents(net_change_in_cash_cents),
            "opening_cash_cents": opening_cash_cents,
            "opening_cash_formatted": _fmt_cents(opening_cash_cents),
            "opening_cash_accounts": opening_cash_accounts,
            "ending_cash_cents": ending_cash_cents,
            "ending_cash_formatted": _fmt_cents(ending_cash_cents),
            "ending_cash_accounts": ending_cash_accounts,
            "computed_ending_cash_cents": computed_ending_cash_cents,
            "computed_ending_cash_formatted": _fmt_cents(computed_ending_cash_cents),
            "variance_cents": variance_cents,
            "variance_formatted": _fmt_cents(variance_cents),
            "reconciles": reconciles,
            "cash_affecting_entry_count": cash_affecting_entry_count,
            "internal_cash_transfers_excluded_count": internal_cash_transfers_excluded_count,
            "non_cash_activity_entry_count": non_cash_activity_entry_count,
            "non_cash_supplemental": non_cash_supplemental,
        }
    finally:
        con.close()
