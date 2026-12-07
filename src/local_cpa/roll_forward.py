"""
Deterministic Year-Over-Year Workspace Roll-Forward for LocalCPA.

Creates a fresh target-year client workspace from a verified prior-year workspace:
  1. Verifies source ledger hash chain (`verify_chain`) and exact `$0.00` ending Balance Sheet
     (and optionally requires an active `period_locks` close through `source_fiscal_year_end`).
  2. Shifts custom non-calendar fiscal years cleanly by `(target_tax_year - source_tax_year)` years
     (e.g. `2025-05-01..2026-04-30` -> `2026-05-01..2027-04-30`).
  3. Carries forward custom funds, custom Chart of Accounts + `account_tax_map`, `bank_accounts`
     metadata, `vendors` + `payee_aliases`, active client `rules`, and prior-year `client_qa`
     history.
  4. Closes prior-year cumulative P&L (Net Income = Revenue - Expenses) into the template's
     Retained Earnings / Opening Equity account and posts a single balanced Opening Balance
     Journal Entry per fund on `target_fiscal_year_start` (exact integer cents, `$0.00` diff).
  5. Verifies `verify_chain` and opening Balance Sheet balance on the newly created target ledger.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import (
    _insert_entry_tx,
    _safe_rollback,
    _utc_now_iso,
    validate_iso_date,
    verify_chain,
)
from .primitives import D, fmt_money, r2, strict_int
from .reports import balance_sheet
from .schema_smb import (
    ensure_smb_schema,
    get_active_period_lock,
    has_client_qa_table,
    has_smb_schema,
)
from .tax_tables import canonical_template_name
from .workspaces import (
    _firm_db_for,
    _shift_iso_date_years,
    create_workspace,
    get_workspace,
    get_workspace_fiscal_period,
    open_firm_db,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
    validate_workspace_slug,
)

_BS_TYPES = frozenset(
    {
        "ASSET",
        "CONTRA_ASSET",
        "DEFERRED_OUTFLOW",
        "LIABILITY",
        "CONTRA_LIABILITY",
        "DEFERRED_INFLOW",
        "EQUITY",
        "FUND_BALANCE",
    }
)
_PNL_TYPES = frozenset(
    {
        "REVENUE",
        "CONTRA_REVENUE",
        "OFS",
        "EXPENSE",
        "EXPENDITURE",
        "OFU",
    }
)


def _select_closing_equity_account(
    template: str,
    target_accounts: Dict[str, Dict[str, str]],
) -> str:
    """
    Choose the appropriate Retained Earnings / Opening Equity account code in `target_accounts`
    for closing prior-year P&L on roll-forward.
    """
    canon = canonical_template_name(template or "schedule-c-cash")
    preferred: Tuple[str, ...]
    if canon == "s-corp-1120s":
        preferred = ("3100", "3000")
    elif canon == "gasb-municipal":
        preferred = ("3010", "3020", "3000")
    else:
        preferred = ("3000", "3100")

    for code in preferred:
        acct = target_accounts.get(code)
        if acct and acct["acct_type"] in ("EQUITY", "FUND_BALANCE"):
            return code

    for code in sorted(target_accounts.keys()):
        if target_accounts[code]["acct_type"] in ("EQUITY", "FUND_BALANCE"):
            return code

    raise ValueError(
        f"Target workspace (template={canon!r}) has no EQUITY or FUND_BALANCE account to close prior-year P&L."
    )


def _temporary_equity_accounts_for_template(template: str) -> frozenset[str]:
    """
    Return temporary period-activity equity accounts (draws, distributions, estimated taxes,
    and period owner/partner contributions) that should close on year-end roll-forward
    so next year's lead sheets start at $0.00.
    """
    canon = canonical_template_name(template or "schedule-c-cash")
    if canon == "s-corp-1120s":
        # 3000 Common Stock & Paid-In Capital stays permanent; 3100 is Retained Earnings / AAA.
        # 3200 Shareholder Distributions closes into 3100 (AAA);
        # 3300 Shareholder Capital Contributions closes into 3000 (APIC) per IRC § 1368(e)(1).
        return frozenset({"3200", "3300"})
    if canon in ("schedule-c-cash", "partnership-1065"):
        # 3000 Opening Balance Equity / Beginning Partner Capital is the permanent closing target.
        # 3100 Contributions, 3200 Draws/Distributions, 3300 Est. Taxes/Tax Distributions close into 3000.
        return frozenset({"3100", "3200", "3300"})
    if canon == "schedule-e-rental":
        # 3000 Opening Balance Equity is the permanent closing target.
        return frozenset({"3100", "3200"})
    return frozenset()


def _temporary_equity_closing_map(
    template: str,
    closing_equity_code: str,
    target_accounts: Dict[str, Dict[str, str]],
) -> Dict[str, str]:
    """
    Map each temporary equity account code to its permanent closing equity target account.
    For S-Corps (IRC § 1368(e)(1)), 3300 Shareholder Capital Contributions closes into
    3000 Common Stock & Paid-In Capital (not 3100 Retained Earnings / AAA), while
    3200 Shareholder Distributions closes into 3100 Retained Earnings / AAA.
    """
    canon = canonical_template_name(template or "schedule-c-cash")
    temp_codes = _temporary_equity_accounts_for_template(canon)
    mapping = {code: closing_equity_code for code in temp_codes}
    if canon == "s-corp-1120s" and "3300" in mapping:
        apic = target_accounts.get("3000")
        if apic and apic["acct_type"] in ("EQUITY", "FUND_BALANCE"):
            mapping["3300"] = "3000"
    return mapping


def _default_target_slug(source_slug: str, target_tax_year: int) -> str:
    base = re.sub(r"-ty\d{4}$", "", source_slug)
    if not base:
        base = source_slug
    candidate = f"{base}-ty{target_tax_year}"
    if len(candidate) > 63:
        suffix = f"-ty{target_tax_year}"
        candidate = base[: 63 - len(suffix)].rstrip("-_") + suffix
    return validate_workspace_slug(candidate)


def roll_forward_workspace(
    source_slug: str,
    *,
    target_slug: Optional[str] = None,
    target_tax_year: Optional[int] = None,
    fiscal_year_start: Optional[str] = None,
    fiscal_year_end: Optional[str] = None,
    actor: str = "cpa",
    require_closed: bool = False,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Deterministically roll forward `source_slug` into a new target-year workspace.
    """
    clean_src_slug = validate_workspace_slug(source_slug)
    actor_clean = str(actor or "").strip() or "cpa"

    src_ws = get_workspace(clean_src_slug, data_dir=data_dir)
    src_paths = resolve_workspace_paths(clean_src_slug, data_dir=data_dir)
    if not src_paths.books_db.is_file():
        raise FileNotFoundError(
            f"Source workspace '{clean_src_slug}' ledger not found: {src_paths.books_db}"
        )

    src_tax_year = int(src_ws["tax_year"]) if src_ws.get("tax_year") is not None else 2026
    src_fy_start, src_fy_end = get_workspace_fiscal_period(src_ws, tax_year=src_tax_year)

    if target_tax_year is not None:
        if (
            isinstance(target_tax_year, bool)
            or not isinstance(target_tax_year, int)
            or not (2000 <= target_tax_year <= 2100)
        ):
            raise ValueError(f"Invalid target_tax_year: {target_tax_year!r}")
        tgt_tax_year = target_tax_year
    else:
        tgt_tax_year = src_tax_year + 1

    fy_start_raw = str(fiscal_year_start).strip() if fiscal_year_start is not None else ""
    fy_end_raw = str(fiscal_year_end).strip() if fiscal_year_end is not None else ""
    if bool(fy_start_raw) != bool(fy_end_raw):
        raise ValueError(
            "Both fiscal_year_start and fiscal_year_end must be provided together (or omit both to shift source fiscal year)."
        )
    if fy_start_raw and fy_end_raw:
        tgt_fy_start = validate_iso_date(fy_start_raw, "fiscal_year_start")
        tgt_fy_end = validate_iso_date(fy_end_raw, "fiscal_year_end")
        if tgt_fy_start >= tgt_fy_end:
            raise ValueError(
                f"fiscal_year_start ({tgt_fy_start}) must be strictly before fiscal_year_end ({tgt_fy_end})."
            )
    else:
        year_delta = tgt_tax_year - src_tax_year
        tgt_fy_start = _shift_iso_date_years(src_fy_start, year_delta)
        tgt_fy_end = _shift_iso_date_years(src_fy_end, year_delta, preserve_month_end=True)

    tgt_slug = (
        validate_workspace_slug(target_slug)
        if target_slug is not None and str(target_slug).strip()
        else _default_target_slug(clean_src_slug, tgt_tax_year)
    )
    if tgt_slug == clean_src_slug:
        raise ValueError(
            f"target_slug ({tgt_slug!r}) must differ from source_slug ({clean_src_slug!r})."
        )

    tgt_paths = resolve_workspace_paths(tgt_slug, data_dir=data_dir)
    if tgt_paths.books_db.exists():
        raise ValueError(f"Target workspace '{tgt_slug}' already exists at {tgt_paths.books_db}")

    # 1. Verify source hash chain and ending Balance Sheet
    src_chain = verify_chain(src_paths.books_db)
    if not src_chain.get("valid"):
        raise ValueError(
            f"Source ledger '{clean_src_slug}' failed hash-chain verification: "
            f"{src_chain.get('error', 'invalid chain')}"
        )

    src_bs = balance_sheet(
        clean_src_slug,
        as_of=src_fy_end,
        fiscal_year_start=src_fy_start,
        data_dir=data_dir,
    )
    if not src_bs.get("balanced") or int(src_bs.get("difference_cents", 0)) != 0:
        raise ValueError(
            f"Source Balance Sheet as of {src_fy_end} is out of balance "
            f"(difference_cents={src_bs.get('difference_cents')})."
        )

    # 2. Read all source metadata, carry-forward rows, and ending balances (strictly read-only)
    src_con = open_workspace_ledger_ro(clean_src_slug, data_dir=data_dir)
    try:
        src_smb = has_smb_schema(src_con)
        if require_closed:
            lock = get_active_period_lock(src_con)
            if (
                lock is None
                or lock["event_type"] not in ("soft_lock", "hard_lock")
                or str(lock["lock_through_date"]) < src_fy_end
            ):
                raise ValueError(
                    f"Source workspace '{clean_src_slug}' is not locked through {src_fy_end} "
                    "(require_closed=True requires an active soft_lock or hard_lock through fiscal_year_end)."
                )

        src_funds = [
            dict(r)
            for r in src_con.execute(
                "SELECT code, name, fund_type, basis FROM funds ORDER BY code ASC"
            ).fetchall()
        ]
        src_accounts = [
            dict(r)
            for r in src_con.execute(
                "SELECT code, name, acct_type, normal_side, gasb34_class FROM accounts ORDER BY code ASC"
            ).fetchall()
        ]
        src_tax_map: Dict[str, Dict[str, Any]] = {}
        src_tax_profile: Optional[Dict[str, Any]] = None
        src_policy_meta: Dict[str, str] = {}
        src_bank_accounts: List[Dict[str, Any]] = []
        src_vendors: List[Dict[str, Any]] = []
        src_payee_aliases: List[Dict[str, Any]] = []
        src_rules: List[Dict[str, Any]] = []
        src_qa_rows: List[Dict[str, Any]] = []

        if src_smb:
            tp_row = src_con.execute(
                """
                SELECT entity_type, filing_status, accounting_basis,
                       prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents, is_sstb
                FROM tax_profile
                WHERE tax_year <= ?
                ORDER BY tax_year DESC
                LIMIT 1
                """,
                (src_tax_year,),
            ).fetchone()
            if tp_row is not None:
                src_tax_profile = dict(tp_row)

            _policy_keys = (
                "require_two_step_signoff",
                "de_minimis_threshold_cents",
                "de_minimis_safe_harbor_cents",
                "capitalization_threshold_cents",
                "accounting_basis",
            )
            _p_placeholders = ",".join("?" for _ in _policy_keys)
            src_policy_meta = {
                str(r["key"]): str(r["value"])
                for r in src_con.execute(
                    f"SELECT key, value FROM ext_meta WHERE key IN ({_p_placeholders})",
                    _policy_keys,
                ).fetchall()
            }
            src_tax_map = {
                r["account_code"]: dict(r)
                for r in src_con.execute(
                    """
                    SELECT account_code, tax_form, tax_line, report_section,
                           cash_flow_section, deductibility_bps, track_1099
                    FROM account_tax_map
                    """
                ).fetchall()
            }
            src_bank_accounts = [
                dict(r)
                for r in src_con.execute(
                    """
                    SELECT account_code, institution, last4, kind, sign_convention, column_map_json
                    FROM bank_accounts
                    ORDER BY id ASC
                    """
                ).fetchall()
            ]
            src_vendors = [
                dict(r)
                for r in src_con.execute(
                    """
                    SELECT id, name, tax_classification, w9_status, tin_last4,
                           is_legal_or_medical, default_account_code, notes
                    FROM vendors
                    ORDER BY id ASC
                    """
                ).fetchall()
            ]
            src_payee_aliases = [
                dict(r)
                for r in src_con.execute(
                    "SELECT norm_payee, vendor_id FROM payee_aliases ORDER BY norm_payee ASC"
                ).fetchall()
            ]
            src_rules = [
                dict(r)
                for r in src_con.execute(
                    """
                    SELECT id, pattern, match_type, target_account_code, vendor_id,
                           auto_approve, priority, active
                    FROM rules
                    WHERE active = 1
                    ORDER BY priority ASC, id ASC
                    """
                ).fetchall()
            ]
            if has_client_qa_table(src_con):
                src_qa_rows = [
                    dict(r)
                    for r in src_con.execute(
                        """
                        SELECT id, payee_key, question, client_answer,
                               suggested_account_code, promoted_rule_id,
                               source_filename, tax_year, imported_by, created_at
                        FROM client_qa
                        ORDER BY id ASC
                        """
                    ).fetchall()
                ]

        # Query cumulative ending balances by (fund_code, account_code) through src_fy_end
        bal_rows = [
            dict(r)
            for r in src_con.execute(
                """
                SELECT je.fund_code,
                       a.code AS account_code,
                       a.name AS account_name,
                       a.acct_type,
                       COALESCE(SUM(jl.debit_cents), 0) AS dr_cents,
                       COALESCE(SUM(jl.credit_cents), 0) AS cr_cents
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                JOIN accounts a ON a.code = jl.account_code
                WHERE je.entry_date <= ?
                  AND a.acct_type NOT IN ('BUDGET_DR', 'BUDGET_CR')
                GROUP BY je.fund_code, a.code, a.name, a.acct_type
                ORDER BY je.fund_code ASC, a.code ASC
                """,
                (src_fy_end,),
            ).fetchall()
        ]
    finally:
        src_con.close()

    # 3. Create target workspace with inherited entity metadata and shifted fiscal year
    template = str(src_ws.get("template") or "schedule-c-cash")
    create_workspace(
        tgt_slug,
        str(src_ws.get("display_name") or tgt_slug),
        template=template,
        tax_year=tgt_tax_year,
        filing_status=str(src_ws.get("filing_status") or "single"),
        industry=str(src_ws.get("industry") or ""),
        ein_last4=str(src_ws.get("ein_last4") or ""),
        fiscal_year_start=tgt_fy_start,
        fiscal_year_end=tgt_fy_end,
        data_dir=data_dir,
    )

    # 4. Carry forward COA, bank accounts, vendors, aliases, rules, client_qa, and post opening entry
    now = _utc_now_iso()
    carried_accounts = 0
    carried_bank_accounts = 0
    carried_vendors = 0
    carried_payee_aliases = 0
    carried_rules = 0
    carried_qa_count = 0
    net_income_closed_cents = 0
    temporary_equity_closed_cents = 0
    opening_entry_ids: List[int] = []
    closing_equity_code = ""

    tgt_con = open_workspace_ledger(tgt_slug, data_dir=data_dir)
    in_tx = False
    try:
        tgt_con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(tgt_con)

        # 4a. Carry forward any custom funds
        existing_funds = {
            r["code"] for r in tgt_con.execute("SELECT code FROM funds").fetchall()
        }
        for f in src_funds:
            if f["code"] not in existing_funds:
                tgt_con.execute(
                    "INSERT INTO funds(code, name, fund_type, basis) VALUES (?, ?, ?, ?)",
                    (f["code"], f["name"], f["fund_type"], f["basis"]),
                )
                existing_funds.add(f["code"])

        # 4b. Carry forward any custom Chart of Accounts rows (and their account_tax_map)
        tgt_accts: Dict[str, Dict[str, str]] = {
            r["code"]: {"name": r["name"], "acct_type": r["acct_type"]}
            for r in tgt_con.execute("SELECT code, name, acct_type FROM accounts").fetchall()
        }
        for a in src_accounts:
            code = a["code"]
            if code not in tgt_accts:
                tgt_con.execute(
                    """
                    INSERT INTO accounts(code, name, acct_type, normal_side, gasb34_class)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (code, a["name"], a["acct_type"], a["normal_side"], a["gasb34_class"]),
                )
                tgt_accts[code] = {"name": a["name"], "acct_type": a["acct_type"]}
                carried_accounts += 1

        # Preserve all source account_tax_map rows (including customized template accounts)
        for code, tmap in src_tax_map.items():
            if code in tgt_accts:
                tgt_con.execute(
                    """
                    INSERT OR REPLACE INTO account_tax_map(
                        account_code, tax_form, tax_line, report_section,
                        cash_flow_section, deductibility_bps, track_1099
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        code,
                        tmap["tax_form"],
                        tmap["tax_line"],
                        tmap["report_section"],
                        tmap["cash_flow_section"],
                        int(tmap["deductibility_bps"]),
                        int(tmap["track_1099"]),
                    ),
                )

        # Preserve source tax_profile (resetting prior-year safe-harbor figures so
        # 2-year-stale tax/AGI are never silently copied into TY+1) and policy keys
        if src_tax_profile is not None:
            tgt_con.execute(
                """
                INSERT OR REPLACE INTO tax_profile(
                    tax_year, entity_type, filing_status, accounting_basis,
                    prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents,
                    is_sstb, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tgt_tax_year,
                    src_tax_profile["entity_type"],
                    src_tax_profile["filing_status"],
                    src_tax_profile["accounting_basis"],
                    0,
                    0,
                    int(src_tax_profile["w2_wages_cents"]),
                    src_tax_profile["is_sstb"],
                    now,
                ),
            )
        for k, v in src_policy_meta.items():
            tgt_con.execute(
                "INSERT OR REPLACE INTO ext_meta(key, value) VALUES (?, ?)",
                (k, v),
            )

        # 4c. Carry forward bank_accounts metadata
        existing_bank_codes = {
            r["account_code"]
            for r in tgt_con.execute("SELECT account_code FROM bank_accounts").fetchall()
        }
        for ba in src_bank_accounts:
            acode = ba["account_code"]
            if acode in tgt_accts and acode not in existing_bank_codes:
                tgt_con.execute(
                    """
                    INSERT INTO bank_accounts(
                        account_code, institution, last4, kind, sign_convention, column_map_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        acode,
                        ba["institution"],
                        ba["last4"],
                        ba["kind"],
                        ba["sign_convention"],
                        ba["column_map_json"] or "{}",
                        now,
                    ),
                )
                existing_bank_codes.add(acode)
                carried_bank_accounts += 1

        # 4d. Carry forward vendors and payee_aliases
        vendor_id_map: Dict[int, int] = {}
        for v in src_vendors:
            def_acct = v["default_account_code"]
            if def_acct and def_acct not in tgt_accts:
                def_acct = None
            cur = tgt_con.execute(
                """
                INSERT INTO vendors(
                    name, tax_classification, w9_status, w9_document_id, tin_last4,
                    is_legal_or_medical, default_account_code, notes, created_at
                ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    v["name"],
                    v["tax_classification"],
                    v["w9_status"],
                    v["tin_last4"],
                    int(v["is_legal_or_medical"]),
                    def_acct,
                    v["notes"],
                    now,
                ),
            )
            vendor_id_map[int(v["id"])] = int(cur.lastrowid)
            carried_vendors += 1

        for pa in src_payee_aliases:
            new_vid = vendor_id_map.get(int(pa["vendor_id"]))
            if new_vid is not None:
                tgt_con.execute(
                    "INSERT OR REPLACE INTO payee_aliases(norm_payee, vendor_id) VALUES (?, ?)",
                    (pa["norm_payee"], new_vid),
                )
                carried_payee_aliases += 1

        # 4e. Carry forward active client rules
        rule_id_map: Dict[int, int] = {}
        for rl in src_rules:
            tcode = rl["target_account_code"]
            if tcode not in tgt_accts:
                continue
            mapped_vid = vendor_id_map.get(int(rl["vendor_id"])) if rl["vendor_id"] is not None else None
            cur = tgt_con.execute(
                """
                INSERT INTO rules(
                    pattern, match_type, target_account_code, vendor_id,
                    auto_approve, priority, active, hit_count, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, 1, ?, ?)
                """,
                (
                    rl["pattern"],
                    rl["match_type"],
                    tcode,
                    mapped_vid,
                    int(rl["auto_approve"]),
                    int(rl["priority"]),
                    now,
                    now,
                ),
            )
            rule_id_map[int(rl["id"])] = int(cur.lastrowid)
            carried_rules += 1

        # 4f. Carry forward prior-year client_qa history
        for qa in src_qa_rows:
            mapped_rid = (
                rule_id_map.get(int(qa["promoted_rule_id"]))
                if qa["promoted_rule_id"] is not None
                else None
            )
            tgt_con.execute(
                """
                INSERT INTO client_qa(
                    bank_txn_id, payee_key, question, client_answer,
                    suggested_account_code, promoted_rule_id, source_filename,
                    tax_year, imported_by, created_at
                ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    qa["payee_key"],
                    qa["question"],
                    qa["client_answer"],
                    qa["suggested_account_code"],
                    mapped_rid,
                    qa["source_filename"],
                    qa["tax_year"],
                    qa["imported_by"],
                    qa["created_at"],
                ),
            )
            carried_qa_count += 1

        # 4g. Compute and post Opening Balance Journal Entry per fund
        closing_equity_code = _select_closing_equity_account(template, tgt_accts)
        temp_equity_map = _temporary_equity_closing_map(
            template, closing_equity_code, tgt_accts
        )

        # Group source balances by fund_code
        by_fund: Dict[str, List[Dict[str, Any]]] = {}
        for r in bal_rows:
            by_fund.setdefault(str(r["fund_code"]), []).append(r)

        for fcode in sorted(by_fund.keys()):
            fund_rows = by_fund[fcode]
            net_dr_by_acct: Dict[str, int] = {}
            fund_pnl_cr = 0
            fund_temp_eq_cr = 0

            for r in fund_rows:
                acode = str(r["account_code"])
                atype = str(r["acct_type"])
                dr = int(r["dr_cents"])
                cr = int(r["cr_cents"])
                if atype in _BS_TYPES:
                    target_close_code = temp_equity_map.get(acode)
                    if target_close_code and acode != target_close_code:
                        net_dr = dr - cr
                        if net_dr != 0:
                            net_dr_by_acct[target_close_code] = (
                                net_dr_by_acct.get(target_close_code, 0) + net_dr
                            )
                            fund_temp_eq_cr += cr - dr
                    else:
                        net_dr_by_acct[acode] = net_dr_by_acct.get(acode, 0) + (dr - cr)
                elif atype in _PNL_TYPES:
                    fund_pnl_cr += cr - dr

            # Close prior-year P&L (credit net income -> negative in net_dr convention)
            net_income_closed_cents += fund_pnl_cr
            temporary_equity_closed_cents += fund_temp_eq_cr
            if fund_pnl_cr != 0:
                net_dr_by_acct[closing_equity_code] = (
                    net_dr_by_acct.get(closing_equity_code, 0) - fund_pnl_cr
                )

            norm_lines: List[Dict[str, Any]] = []
            dr_sum = 0
            cr_sum = 0
            for acode in sorted(net_dr_by_acct.keys()):
                net_dr = net_dr_by_acct[acode]
                if net_dr == 0:
                    continue
                acct_label = tgt_accts.get(acode, {}).get("name", acode)
                memo = (
                    f"Opening balance roll-forward (includes TY{src_tax_year} net income & temporary equity close)"
                    if acode == closing_equity_code and (fund_pnl_cr != 0 or fund_temp_eq_cr != 0)
                    else f"Opening balance roll-forward: {acct_label}"
                )
                if net_dr > 0:
                    norm_lines.append(
                        {
                            "account_code": acode,
                            "debit_cents": net_dr,
                            "credit_cents": 0,
                            "memo": memo,
                        }
                    )
                    dr_sum += net_dr
                else:
                    amt = -net_dr
                    norm_lines.append(
                        {
                            "account_code": acode,
                            "debit_cents": 0,
                            "credit_cents": amt,
                            "memo": memo,
                        }
                    )
                    cr_sum += amt

            if norm_lines:
                if dr_sum != cr_sum:
                    raise RuntimeError(
                        f"Roll-forward opening entry for fund '{fcode}' is out of balance: "
                        f"debit_cents={dr_sum} != credit_cents={cr_sum}"
                    )
                entry = _insert_entry_tx(
                    tgt_con,
                    entry_date=tgt_fy_start,
                    fund_code=fcode,
                    description=f"Opening Balance Roll-Forward from {clean_src_slug} (TY{src_tax_year})",
                    norm_lines=norm_lines,
                    dr_sum=dr_sum,
                    reference=f"ROLLFWD:{clean_src_slug}:{src_tax_year}",
                )
                opening_entry_ids.append(int(entry["entry_id"]))

        # Record roll-forward provenance in ext_meta
        provenance = [
            ("rolled_forward_from_slug", clean_src_slug),
            ("rolled_forward_from_tax_year", str(src_tax_year)),
            ("rolled_forward_from_head_hash", str(src_chain.get("head_hash", ""))),
            ("rolled_forward_at", now),
            ("rolled_forward_by", actor_clean),
        ]
        # Auto-record prior-year K-1 ending equity tie-out benchmark for pass-through entities
        if canonical_template_name(template) in ("s-corp-1120s", "partnership-1065"):
            prior_end_eq_cents = int(src_bs.get("total_equity_cents", 0))
            provenance.extend(
                [
                    ("prior_year_k1_ending_equity_cents", str(prior_end_eq_cents)),
                    ("prior_year_k1_tax_year", str(src_tax_year)),
                    ("prior_year_k1_reference", f"ROLLFWD:{clean_src_slug}:{src_tax_year}"),
                    ("prior_year_k1_recorded_at", now),
                    ("prior_year_k1_recorded_by", actor_clean),
                ]
            )
        for k, v in provenance:
            tgt_con.execute(
                "INSERT OR REPLACE INTO ext_meta(key, value) VALUES (?, ?)",
                (k, v),
            )

        tgt_con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(tgt_con, in_tx)
        tgt_con.close()
        # Atomic cleanup: remove newly created target workspace directory and registry row
        shutil.rmtree(tgt_paths.root_dir, ignore_errors=True)
        try:
            fcon = open_firm_db(_firm_db_for(data_dir))
            try:
                fcon.execute("BEGIN IMMEDIATE")
                fcon.execute("DELETE FROM workspaces_registry WHERE slug = ?", (tgt_slug,))
                fcon.execute("COMMIT")
            finally:
                fcon.close()
        except Exception:
            pass
        raise
    else:
        tgt_con.close()

    # 5. Verify target ledger hash chain and opening Balance Sheet
    tgt_chain = verify_chain(tgt_paths.books_db)
    if not tgt_chain.get("valid"):
        raise RuntimeError(
            f"Target ledger '{tgt_slug}' failed post-roll-forward hash-chain verification: "
            f"{tgt_chain.get('error', 'unknown error')}"
        )

    tgt_bs = balance_sheet(
        tgt_slug,
        as_of=tgt_fy_start,
        fiscal_year_start=tgt_fy_start,
        data_dir=data_dir,
    )

    return {
        "source_slug": clean_src_slug,
        "target_slug": tgt_slug,
        "source_tax_year": src_tax_year,
        "target_tax_year": tgt_tax_year,
        "source_fiscal_year_start": src_fy_start,
        "source_fiscal_year_end": src_fy_end,
        "fiscal_year_start": tgt_fy_start,
        "fiscal_year_end": tgt_fy_end,
        "opening_entry_id": opening_entry_ids[0] if opening_entry_ids else None,
        "opening_entry_ids": opening_entry_ids,
        "closing_equity_account": closing_equity_code,
        "net_income_closed_cents": net_income_closed_cents,
        "temporary_equity_closed_cents": temporary_equity_closed_cents,
        "carried_accounts": carried_accounts,
        "carried_bank_accounts": carried_bank_accounts,
        "carried_vendors": carried_vendors,
        "carried_payee_aliases": carried_payee_aliases,
        "carried_rules": carried_rules,
        "carried_qa_count": carried_qa_count,
        "balance_sheet_balanced": bool(tgt_bs.get("balanced")),
        "opening_total_assets_cents": int(tgt_bs.get("total_assets_cents", 0)),
        "opening_total_liabilities_and_equity_cents": int(
            tgt_bs.get("total_liabilities_and_equity_cents", 0)
        ),
        "chain_valid": bool(tgt_chain.get("valid")),
        "head_hash": str(tgt_chain.get("head_hash", "")),
        "actor": actor_clean,
    }


# ---------------- Prior-Year K-1 / Opening Capital Account Tie-Out ----------------

_PASSTHROUGH_TEMPLATES = frozenset({"s-corp-1120s", "partnership-1065"})


def _fmt_cents_local(cents: int) -> str:
    return fmt_money(Decimal(int(cents)) / Decimal("100"))


def set_prior_year_k1_tieout(
    slug: str,
    *,
    ending_equity_cents: Optional[int] = None,
    ending_equity_dollars: Optional[Any] = None,
    prior_tax_year: Optional[int] = None,
    partner_capital_breakdown: Optional[Dict[str, Any]] = None,
    k1_reference: str = "",
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Record the filed prior-year Schedule K-1 / Schedule L ending equity/capital figure
    in `ext_meta` for a workspace and immediately return the deterministic opening-equity
    tie-out verification result (`$0.00` variance check).
    """
    clean_slug = validate_workspace_slug(slug)
    ws = get_workspace(clean_slug, data_dir=data_dir)
    actor_clean = str(actor or "").strip() or "cpa"

    if ending_equity_cents is not None and ending_equity_dollars is not None:
        raise ValueError("Provide either ending_equity_cents or ending_equity_dollars, not both.")
    if ending_equity_cents is not None:
        if isinstance(ending_equity_cents, bool) or not isinstance(ending_equity_cents, int):
            raise ValueError("ending_equity_cents must be an integer.")
        eq_cents = int(ending_equity_cents)
    elif ending_equity_dollars is not None:
        eq_cents = int((r2(D(ending_equity_dollars)) * Decimal("100")).to_integral_value())
    else:
        raise ValueError("Provide either ending_equity_cents or ending_equity_dollars.")

    ws_ty = int(ws["tax_year"]) if ws.get("tax_year") is not None else 2026
    py = strict_int(prior_tax_year, "prior_tax_year") if prior_tax_year is not None else (ws_ty - 1)

    breakdown_clean: Optional[Dict[str, int]] = None
    if partner_capital_breakdown is not None:
        if not isinstance(partner_capital_breakdown, dict) or not partner_capital_breakdown:
            raise ValueError("partner_capital_breakdown must be a non-empty mapping of partner/shareholder -> dollar amount.")
        breakdown_clean = {}
        for k, v in partner_capital_breakdown.items():
            name = str(k or "").strip()
            if not name:
                raise ValueError("Partner/shareholder name in partner_capital_breakdown cannot be empty.")
            breakdown_clean[name] = int((r2(D(v)) * Decimal("100")).to_integral_value())

    now = _utc_now_iso()
    con = open_workspace_ledger(clean_slug, data_dir=data_dir)
    in_tx = False
    try:
        ensure_smb_schema(con)
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        kv = [
            ("prior_year_k1_ending_equity_cents", str(eq_cents)),
            ("prior_year_k1_tax_year", str(py)),
            ("prior_year_k1_reference", str(k1_reference or "").strip()),
            ("prior_year_k1_recorded_at", now),
            ("prior_year_k1_recorded_by", actor_clean),
        ]
        if breakdown_clean is not None:
            kv.append(("prior_year_k1_breakdown_json", json.dumps(breakdown_clean, sort_keys=True)))
        else:
            con.execute("DELETE FROM ext_meta WHERE key = 'prior_year_k1_breakdown_json'")
        for k, v in kv:
            con.execute("INSERT OR REPLACE INTO ext_meta(key, value) VALUES (?, ?)", (k, v))
        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    return verify_prior_year_k1_tieout(clean_slug, data_dir=data_dir)


def verify_prior_year_k1_tieout(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Strictly read-only verification that a workspace's opening ledger equity (as of fiscal_year_start)
    ties out to `$0.00` against the recorded prior-year Schedule K-1 / Schedule L ending capital.
    """
    clean_slug = validate_workspace_slug(slug)
    ws = get_workspace(clean_slug, data_dir=data_dir)
    tpl = canonical_template_name(ws.get("template") or "schedule-c-cash")
    applicable = tpl in _PASSTHROUGH_TEMPLATES
    yr = strict_int(tax_year, "tax_year") if tax_year is not None else int(ws.get("tax_year") or 2026)
    fy_start, _fy_end = get_workspace_fiscal_period(ws, tax_year=yr)

    con = open_workspace_ledger_ro(clean_slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        meta: Dict[str, str] = {}
        if smb:
            rows = con.execute(
                """
                SELECT key, value FROM ext_meta
                WHERE key IN (
                    'prior_year_k1_ending_equity_cents',
                    'prior_year_k1_tax_year',
                    'prior_year_k1_reference',
                    'prior_year_k1_breakdown_json',
                    'prior_year_k1_recorded_at',
                    'prior_year_k1_recorded_by'
                )
                """
            ).fetchall()
            meta = {str(r["key"]): str(r["value"]) for r in rows}

        # Opening equity on fiscal_year_start: net credit balance across all EQUITY / FUND_BALANCE accounts
        # from prior-year entries (< fiscal_year_start) or explicit ROLLFWD:/OPENING: entries on fiscal_year_start
        # (so genuine Jan 1 owner contributions/distributions do not trigger false close blockers).
        opening_eq_cents = int(
            con.execute(
                """
                SELECT COALESCE(SUM(jl.credit_cents - jl.debit_cents), 0)
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                JOIN accounts a ON a.code = jl.account_code
                WHERE a.acct_type IN ('EQUITY', 'FUND_BALANCE')
                  AND (
                      je.entry_date < ?
                      OR (
                          je.entry_date = ?
                          AND (je.reference LIKE 'ROLLFWD:%' OR je.reference LIKE 'OPENING:%')
                      )
                  )
                """,
                (fy_start, fy_start),
            ).fetchone()[0]
        )
    finally:
        con.close()

    raw_k1_cents = meta.get("prior_year_k1_ending_equity_cents")
    configured = raw_k1_cents is not None and raw_k1_cents.strip() != ""
    k1_cents: Optional[int] = int(raw_k1_cents) if configured else None

    breakdown_cents: Optional[Dict[str, int]] = None
    breakdown_sum_cents: Optional[int] = None
    breakdown_reconciles: Optional[bool] = None
    if meta.get("prior_year_k1_breakdown_json"):
        try:
            parsed = json.loads(meta["prior_year_k1_breakdown_json"])
            if isinstance(parsed, dict):
                breakdown_cents = {str(k): int(v) for k, v in parsed.items()}
                breakdown_sum_cents = sum(breakdown_cents.values())
                if k1_cents is not None:
                    breakdown_reconciles = breakdown_sum_cents == k1_cents
        except Exception:
            breakdown_cents = None

    variance_cents: Optional[int] = None
    tied_out: Optional[bool] = None
    if configured and k1_cents is not None:
        variance_cents = opening_eq_cents - k1_cents
        tied_out = (variance_cents == 0) and (breakdown_reconciles is not False)
        status = "TIED_OUT" if tied_out else "VARIANCE_DETECTED"
    elif applicable:
        status = "UNCONFIGURED_PASSTHROUGH"
    else:
        status = "NOT_APPLICABLE"

    return {
        "slug": clean_slug,
        "entity_template": tpl,
        "applicable": applicable,
        "configured": configured,
        "tax_year": yr,
        "fiscal_year_start": fy_start,
        "prior_year_k1_tax_year": int(meta["prior_year_k1_tax_year"]) if meta.get("prior_year_k1_tax_year") else None,
        "prior_year_k1_reference": meta.get("prior_year_k1_reference", ""),
        "prior_year_k1_ending_equity_cents": k1_cents,
        "prior_year_k1_ending_equity_formatted": _fmt_cents_local(k1_cents) if k1_cents is not None else None,
        "opening_ledger_equity_cents": opening_eq_cents,
        "opening_ledger_equity_formatted": _fmt_cents_local(opening_eq_cents),
        "variance_cents": variance_cents,
        "variance_formatted": _fmt_cents_local(variance_cents) if variance_cents is not None else None,
        "tied_out": tied_out,
        "partner_capital_breakdown_cents": breakdown_cents,
        "partner_capital_breakdown_sum_cents": breakdown_sum_cents,
        "partner_capital_breakdown_reconciles": breakdown_reconciles,
        "status": status,
    }
