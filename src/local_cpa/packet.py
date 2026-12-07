"""
Deterministic Year-End CPA Workpaper Packet Builder (`.zip`) for LocalCPA v0.3+.

Assembles a complete, audit-ready CPA binder under
`books/<slug>/exports/<slug>_ty<tax_year>_cpa_packet.zip` (0600 permissions)
containing all Schedule C, financial statement, general ledger, reconciliation,
1099-NEC, open-question, and Beancount artifacts plus a SHA-256 `MANIFEST.json`
bound to the verified ledger `head_hash`.
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import (
    _csv_safe_cell,
    export_beancount,
    export_csv,
    export_trial_balance_md,
    from_cents,
    verify_chain,
)
from .primitives import fmt_money, strict_int
from .reconcile import adjusted_statement_closing_cents
from .reports import (
    balance_sheet,
    cash_flow_direct,
    entity_lead_sheet,
    general_ledger_detail,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from .tax_tables import SUPPORTED_TAX_YEARS, canonical_template_name
from .schema_smb import (
    get_active_period_lock,
    has_receipt_attachments_table,
    has_recon_timing_columns,
    has_smb_schema,
)
from .tax_1099 import compute_1099_nec_worksheet, export_ask_client_sheet
from .workspaces import (
    get_workspace,
    get_workspace_fiscal_period,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
)


def _chmod_0600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _fmt_cents(cents: int) -> str:
    return fmt_money(Decimal(cents) / Decimal("100"))


def _md_escape(val: Any) -> str:
    s = str(val if val is not None else "")
    return s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "\\|").strip()


def _evaluate_packet_readiness(
    chain: Dict[str, Any],
    bs: Dict[str, Any],
    lead: Dict[str, Any],
    blockers: Dict[str, Any],
) -> Tuple[str, List[str]]:
    """
    Deterministically evaluate whether a Year-End CPA Workpaper Packet is `READY`
    or `EXCEPTIONS_OPEN`, returning `(verdict, reasons)`.
    """
    bridge = lead["book_to_tax_bridge"]
    reasons: List[str] = []
    if not chain.get("valid"):
        reasons.append("hash_chain_invalid")
    if not bs.get("balanced"):
        reasons.append("balance_sheet_out_of_balance")
    if not bridge.get("reconciles"):
        reasons.append("m1_bridge_discrepancy")
    if int(blockers.get("needs_review_count", 0)) > 0:
        reasons.append(f"needs_review_txns:{blockers['needs_review_count']}")
    if int(blockers.get("ready_unposted_count", 0)) > 0:
        reasons.append(f"ready_unposted_txns:{blockers['ready_unposted_count']}")
    if int(blockers.get("ask_client_count", 0)) > 0:
        reasons.append(f"open_ask_client:{blockers['ask_client_count']}")
    if int(blockers.get("unreconciled_batches_count", 0)) > 0:
        reasons.append(f"unreconciled_batches:{blockers['unreconciled_batches_count']}")
    if int(blockers.get("stale_reconciliations_count", 0)) > 0:
        reasons.append(f"stale_reconciliations:{blockers['stale_reconciliations_count']}")
    if int(blockers.get("missing_w9_1099_count", 0)) > 0:
        reasons.append(f"missing_w9_1099:{blockers['missing_w9_1099_count']}")
    if int(blockers.get("unmapped_1099_action_count", 0)) > 0:
        reasons.append(f"unmapped_1099_payees:{blockers['unmapped_1099_action_count']}")
    if int(blockers.get("transfers_clearing_balance_cents", 0)) != 0:
        reasons.append(
            f"transfers_clearing_nonzero:{blockers.get('transfers_clearing_balance_formatted', '$0.00')}"
        )
    if int(blockers.get("unmapped_accounts_count", 0)) > 0:
        reasons.append(f"unmapped_tax_accounts:{blockers['unmapped_accounts_count']}")
    k1_var_cents = blockers.get("k1_opening_equity_variance_cents")
    if k1_var_cents is not None and int(k1_var_cents) != 0:
        reasons.append(
            f"k1_opening_equity_variance:{blockers.get('k1_opening_equity_variance_formatted', '$0.00')}"
        )
    if blockers.get("k1_partner_breakdown_mismatch"):
        reasons.append("k1_partner_capital_breakdown_mismatch")
    verdict = "READY" if not reasons else "EXCEPTIONS_OPEN"
    return verdict, reasons


def _next_steps_for_blockers(blockers: List[str]) -> List[str]:
    """Derive concise, actionable deterministic next steps from readiness blocker codes."""
    steps: List[str] = []
    for item in blockers:
        if item == "hash_chain_invalid":
            steps.append(
                "Verify ledger hash-chain integrity and resolve any tampered or invalid journal entries."
            )
        elif item == "balance_sheet_out_of_balance":
            steps.append(
                "Investigate and correct the out-of-balance Balance Sheet (Assets != Liabilities + Equity)."
            )
        elif item == "m1_bridge_discrepancy":
            steps.append(
                "Reconcile the Book-to-Tax M-1 bridge discrepancy on the tax lead sheet."
            )
        elif item.startswith("needs_review_txns:"):
            cnt = item.split(":", 1)[1]
            steps.append(f"Triage and categorize {cnt} transaction(s) in needs_review.")
        elif item.startswith("ready_unposted_txns:"):
            cnt = item.split(":", 1)[1]
            steps.append(f"Post {cnt} ready draft transaction(s) to the general ledger.")
        elif item.startswith("open_ask_client:"):
            cnt = item.split(":", 1)[1]
            steps.append(f"Resolve {cnt} open ask_client item(s) with the client.")
        elif item.startswith("unreconciled_batches:"):
            cnt = item.split(":", 1)[1]
            steps.append(f"Finalize reconciliation for {cnt} unreconciled statement batch(es).")
        elif item.startswith("missing_w9_1099:"):
            cnt = item.split(":", 1)[1]
            steps.append(f"Collect missing W-9 form(s) for {cnt} reportable 1099-NEC vendor(s).")
        elif item.startswith("unmapped_1099_payees:"):
            cnt = item.split(":", 1)[1]
            steps.append(
                f"Map {cnt} unmapped 1099-tracked payee(s) to vendor records with tax classification and W-9 status."
            )
        elif item.startswith("transfers_clearing_nonzero:"):
            bal = item.split(":", 1)[1]
            steps.append(
                f"Clear the {bal} balance in account 1099 (Transfers Clearing) by matching or correcting transfer legs."
            )
        elif item.startswith("unmapped_tax_accounts:"):
            cnt = item.split(":", 1)[1]
            steps.append(f"Assign tax-line mappings to {cnt} unmapped P&L account(s).")
        elif item.startswith("k1_opening_equity_variance:"):
            var_fmt = item.split(":", 1)[1]
            steps.append(
                f"Reconcile the {var_fmt} variance between opening ledger equity and filed prior-year Schedule K-1 / Schedule L ending capital before year-end close."
            )
        elif item == "k1_partner_capital_breakdown_mismatch":
            steps.append(
                "Reconcile partner/shareholder capital breakdown totals to the prior-year K-1 ending equity benchmark."
            )
        else:
            steps.append(f"Resolve open readiness exception: {item}.")
    return steps


def _evaluate_workspace_close_readiness(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Shared strictly read-only evaluation of close/packet readiness for a workspace
    and tax year. Used by both `get_close_readiness` and `build_year_end_packet`.
    """
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    if not paths.books_db.is_file():
        raise FileNotFoundError(f"Workspace '{paths.slug}' ledger not found: {paths.books_db}")

    ws = get_workspace(paths.slug, data_dir=data_dir)
    if tax_year is None:
        raw_ws_year = ws.get("tax_year")
        if raw_ws_year is not None and not isinstance(raw_ws_year, bool):
            yr = strict_int(raw_ws_year, "tax_year")
        else:
            yr = datetime.date.today().year
    else:
        yr = strict_int(tax_year, "tax_year")
    effective_1099_year = yr if yr in SUPPORTED_TAX_YEARS else (2025 if yr < min(SUPPORTED_TAX_YEARS) else max(SUPPORTED_TAX_YEARS))
    ws_1099 = compute_1099_nec_worksheet(paths.slug, tax_year=effective_1099_year, data_dir=data_dir)
    start_date, end_date = get_workspace_fiscal_period(ws, tax_year=yr)

    chain = verify_chain(paths.books_db)
    ws_tpl = canonical_template_name(ws.get("template") or "schedule-c-cash")
    if ws_tpl == "schedule-c-cash":
        lead = schedule_c_lead_sheet(paths.slug, tax_year=yr, data_dir=data_dir)
    else:
        lead = entity_lead_sheet(paths.slug, tax_year=yr, template=ws_tpl, data_dir=data_dir)
    bs = balance_sheet(
        paths.slug,
        as_of=end_date,
        fiscal_year_start=start_date,
        data_dir=data_dir,
    )

    con = open_workspace_ledger_ro(paths.slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        active_lock = get_active_period_lock(con) if smb else None

        needs_review_count = 0
        ready_unposted_count = 0
        ask_client_count = 0
        unreconciled_batches_count = 0
        reconciled_statements_count = 0
        stale_reconciliations_count = 0
        transfers_clearing_balance_cents = int(
            con.execute(
                """
                SELECT COALESCE(SUM(jl.debit_cents - jl.credit_cents), 0)
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.entry_id
                WHERE jl.account_code = '1099'
                  AND je.entry_date <= ?
                """,
                (end_date,),
            ).fetchone()[0]
        )

        if smb:
            needs_review_count = int(
                con.execute(
                    """
                    SELECT COUNT(*)
                    FROM txn_review tr
                    JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                    WHERE tr.status = 'needs_review'
                      AND bt.txn_date >= ?
                      AND bt.txn_date <= ?
                    """,
                    (start_date, end_date),
                ).fetchone()[0]
            )
            ready_unposted_count = int(
                con.execute(
                    """
                    SELECT COUNT(*)
                    FROM txn_review tr
                    JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                    WHERE tr.status = 'ready'
                      AND bt.txn_date >= ?
                      AND bt.txn_date <= ?
                    """,
                    (start_date, end_date),
                ).fetchone()[0]
            )
            ask_client_count = int(
                con.execute(
                    """
                    SELECT COUNT(*)
                    FROM txn_review tr
                    JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                    WHERE tr.status = 'ask_client'
                      AND bt.txn_date >= ?
                      AND bt.txn_date <= ?
                    """,
                    (start_date, end_date),
                ).fetchone()[0]
            )
            unreconciled_batches_count = int(
                con.execute(
                    """
                    SELECT COUNT(*)
                    FROM import_batches ib
                    WHERE ib.period_end >= ?
                      AND ib.period_start <= ?
                      AND NOT EXISTS (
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
                    """,
                    (start_date, end_date),
                ).fetchone()[0]
            )
            reconciled_statements_count = int(
                con.execute(
                    """
                    SELECT COUNT(*)
                    FROM recon_statements rs
                    WHERE rs.status = 'reconciled'
                      AND rs.period_end >= ?
                      AND rs.period_start <= ?
                    """,
                    (start_date, end_date),
                ).fetchone()[0]
            )
            timing_cols = has_recon_timing_columns(con)
            timing_sql = (
                "rs.deposits_in_transit_cents, rs.outstanding_checks_cents"
                if timing_cols
                else "0 AS deposits_in_transit_cents, 0 AS outstanding_checks_cents"
            )
            recon_check_rows = con.execute(
                f"""
                SELECT rs.closing_cents, {timing_sql}, rs.period_end, ba.account_code, ba.kind
                FROM recon_statements rs
                JOIN bank_accounts ba ON ba.id = rs.bank_account_id
                WHERE rs.status = 'reconciled'
                  AND rs.period_end >= ?
                  AND rs.period_start <= ?
                """,
                (start_date, end_date),
            ).fetchall()
            for rcr in recon_check_rows:
                bal_row = con.execute(
                    """
                    SELECT COALESCE(SUM(jl.debit_cents), 0) AS dr,
                           COALESCE(SUM(jl.credit_cents), 0) AS cr
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.entry_id
                    WHERE jl.account_code = ? AND je.entry_date <= ?
                    """,
                    (rcr["account_code"], rcr["period_end"]),
                ).fetchone()
                live_gl = (
                    int(bal_row["cr"]) - int(bal_row["dr"])
                    if rcr["kind"] == "credit_card"
                    else int(bal_row["dr"]) - int(bal_row["cr"])
                )
                expected_gl = adjusted_statement_closing_cents(
                    str(rcr["kind"] or ""),
                    int(rcr["closing_cents"]),
                    int(rcr["deposits_in_transit_cents"] or 0),
                    int(rcr["outstanding_checks_cents"] or 0),
                )
                if live_gl != expected_gl:
                    stale_reconciliations_count += 1
    finally:
        con.close()

    unmapped_1099_action_count = sum(
        1
        for u in (ws_1099.get("unmapped_payees") or [])
        if u.get("exceeds_threshold") or u.get("approaching_threshold")
    )
    unmapped_accounts_count = len(lead.get("unmapped_accounts") or [])

    from .roll_forward import verify_prior_year_k1_tieout

    k1_tieout = verify_prior_year_k1_tieout(paths.slug, tax_year=yr, data_dir=data_dir)
    k1_var_cents = k1_tieout.get("variance_cents")
    k1_breakdown_mismatch = k1_tieout.get("partner_capital_breakdown_reconciles") is False
    advisory_warnings: List[str] = []
    if k1_tieout.get("status") == "UNCONFIGURED_PASSTHROUGH":
        advisory_warnings.append(
            f"Prior-year K-1 / Schedule L opening equity tie-out has not been recorded for this {ws_tpl} workspace. "
            "Run `localcpa smb k1-tieout --slug <slug> --set-ending-equity <dollars>` before year-end close."
        )

    counts: Dict[str, int] = {
        "needs_review_count": needs_review_count,
        "ready_unposted_count": ready_unposted_count,
        "ask_client_count": ask_client_count,
        "unreconciled_batches_count": unreconciled_batches_count,
        "reconciled_statements_count": reconciled_statements_count,
        "stale_reconciliations_count": stale_reconciliations_count,
        "missing_w9_1099_count": len(ws_1099["w9_chase_list"]),
        "unmapped_1099_payees_count": len(ws_1099["unmapped_payees"]),
        "unmapped_1099_action_count": unmapped_1099_action_count,
        "transfers_clearing_balance_cents": transfers_clearing_balance_cents,
        "unmapped_accounts_count": unmapped_accounts_count,
    }
    blockers: Dict[str, Any] = {
        **counts,
        "transfers_clearing_balance_formatted": _fmt_cents(transfers_clearing_balance_cents),
        "k1_opening_equity_variance_cents": k1_var_cents,
        "k1_opening_equity_variance_formatted": k1_tieout.get("variance_formatted"),
        "k1_partner_breakdown_mismatch": k1_breakdown_mismatch,
        "k1_tieout": k1_tieout,
    }
    readiness_verdict, readiness_reasons = _evaluate_packet_readiness(chain, bs, lead, blockers)
    return {
        "paths": paths,
        "tax_year": yr,
        "start_date": start_date,
        "end_date": end_date,
        "ws": ws,
        "ws_tpl": ws_tpl,
        "ws_1099": ws_1099,
        "chain": chain,
        "lead": lead,
        "bs": bs,
        "smb": smb,
        "active_lock": active_lock,
        "counts": counts,
        "blockers": blockers,
        "k1_tieout": k1_tieout,
        "warnings": advisory_warnings,
        "readiness_verdict": readiness_verdict,
        "readiness_reasons": readiness_reasons,
    }


def get_close_readiness(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Evaluate year-end close and CPA workpaper packet readiness strictly read-only,
    reusing the exact checks enforced by `build_year_end_packet` without writing
    any files to disk.
    """
    ctx = _evaluate_workspace_close_readiness(slug, tax_year=tax_year, data_dir=data_dir)
    reasons: List[str] = list(ctx["readiness_reasons"])
    verdict: str = ctx["readiness_verdict"]
    active_lock = ctx["active_lock"]
    return {
        "slug": ctx["paths"].slug,
        "tax_year": int(ctx["tax_year"]),
        "verdict": verdict,
        "ready": verdict == "READY",
        "blockers": reasons,
        "warnings": list(ctx.get("warnings") or []),
        "k1_tieout": ctx.get("k1_tieout"),
        "counts": dict(ctx["counts"]),
        "chain_valid": bool(ctx["chain"].get("valid")),
        "active_period_lock": dict(active_lock) if active_lock is not None else None,
        "next_steps": _next_steps_for_blockers(reasons),
    }


def _render_cover_md(
    ws: Dict[str, Any],
    tax_year: int,
    chain: Dict[str, Any],
    active_lock: Optional[Dict[str, Any]],
    blockers: Dict[str, Any],
    lead: Dict[str, Any],
    bs: Dict[str, Any],
    ws_1099: Dict[str, Any],
    readiness_verdict: str = "EXCEPTIONS_OPEN",
    readiness_reasons: Optional[List[str]] = None,
) -> str:
    display_name = ws.get("display_name") or ws.get("slug") or "Client"
    ein_last4 = ws.get("ein_last4") or "N/A"
    industry = ws.get("industry") or "N/A"
    filing_status = ws.get("filing_status") or "single"
    template = ws.get("template") or "schedule-c-cash"

    lock_summary = "NONE"
    if active_lock:
        lock_summary = (
            f"`{active_lock['event_type']}` through `{active_lock['lock_through_date']}` "
            f"(by `{active_lock['actor']}`, reason: {_md_escape(active_lock['reason'])}, "
            f"tb_digest: `{active_lock['tb_digest'][:16]}`)"
        )

    bridge = lead["book_to_tax_bridge"]
    tpl_canon = canonical_template_name(lead.get("template") or template)
    equity_memo = (
        lead.get("owner_equity_memo")
        or lead.get("shareholder_equity_memo")
        or lead.get("partner_capital_memo")
        or {}
    )

    readiness = (
        "READY FOR TAX PREP"
        if readiness_verdict == "READY"
        else "OPEN ITEMS REQUIRE CPA REVIEW"
    )

    cover_start = str(lead.get("start_date") or f"{tax_year}-01-01")
    cover_end = str(lead.get("end_date") or f"{tax_year}-12-31")
    lines = [
        f"# Year-End CPA Workpaper Packet — {_md_escape(display_name)} (TY{tax_year})",
        "",
        f"- **Packet Status:** `{readiness}` (`{readiness_verdict}`)",
        f"- **Workspace Slug:** `{ws.get('slug', '')}`",
        f"- **Tax Year:** `{tax_year}` (`{cover_start}` to `{cover_end}`)",
        f"- **Template / Filing Status:** `{template}` / `{filing_status}`",
        f"- **Industry:** {_md_escape(industry)}",
        f"- **EIN (Last 4):** `{ein_last4}`",
        "",
        "## 1. Ledger Cryptographic Integrity & Period Lock",
        "",
        f"- **Hash Chain Status:** `{'VERIFIED' if chain.get('valid') else 'INVALID'}`",
        f"- **Head Hash:** `{chain.get('head_hash', 'GENESIS')}`",
        f"- **Entries Verified:** `{chain.get('entries_verified', 0)}`",
        f"- **Core Schema Version:** `{chain.get('schema_version', 2)}` (`{chain.get('mode', 'sha256')}`)",
        f"- **Active Period Lock:** {lock_summary}",
        f"- **Balance Sheet Tie-Out:** `{'BALANCED' if bs['balanced'] else 'OUT OF BALANCE'}` "
        f"(Assets {bs['total_assets_formatted']} == L+E {bs['total_liabilities_and_equity_formatted']})",
        f"- **Book-to-Tax M-1 Bridge ({lead.get('form', 'Schedule C')}):** `{'RECONCILED' if bridge['reconciles'] else 'DISCREPANCY'}`",
        "",
        "## 2. Open Review & Compliance Blockers",
        "",
        "| Check | Count / Status |",
        "|---|---:|",
        f"| Transactions Needs Review (`needs_review`) | {blockers['needs_review_count']} |",
        f"| Transactions Ready but Unposted (`ready`) | {blockers['ready_unposted_count']} |",
        f"| Open Client Questions (`ask_client`) | {blockers['ask_client_count']} |",
        f"| Unreconciled Statement Batches | {blockers['unreconciled_batches_count']} |",
        f"| Reconciled Statements Signed Off | {blockers['reconciled_statements_count']} |",
        f"| 1099-NEC Vendors Missing W-9 (`w9_chase_list`) | {blockers['missing_w9_1099_count']} |",
        f"| Unmapped Payees on 1099-Tracked Accounts (Actionable / Total) | {blockers.get('unmapped_1099_action_count', 0)} / {blockers['unmapped_1099_payees_count']} |",
        f"| Transfers Clearing (`1099`) Year-End Balance | {blockers.get('transfers_clearing_balance_formatted', '$0.00')} |",
        f"| Unmapped P&L Accounts Missing Tax-Line Map | {blockers.get('unmapped_accounts_count', 0)} |",
        "",
    ]
    if readiness_reasons:
        lines.append(f"**Open Exception Reasons:** `{'`, `'.join(readiness_reasons)}`")
        lines.append("")
    if tpl_canon == "s-corp-1120s":
        lines.extend(
            [
                "## 3. Form 1120-S & 1099-NEC Executive Summary",
                "",
                "| Metric | Amount |",
                "|---|---:|",
                f"| Form 1120-S Line 1a — Gross Receipts | {lead['line_1a_gross_receipts_formatted']} |",
                f"| Form 1120-S Line 2 — Cost of Goods Sold | {lead['line_2_cogs_formatted']} |",
                f"| Form 1120-S Line 6 — Total Income | {lead['line_6_total_income_formatted']} |",
                f"| Form 1120-S Line 7 — Compensation of Officers | {lead['line_7_officer_comp_formatted']} |",
                f"| Form 1120-S Line 20 — Total Deductions | {lead['line_20_total_deductions_formatted']} |",
                f"| **Form 1120-S Line 21 — Ordinary Business Income (Loss)** | **{lead['line_21_ordinary_income_formatted']}** |",
                f"| Book Net Income (Pre-Tax Adjustments) | {bridge['book_net_income_formatted']} |",
                f"| M-1 Add-Back: 50% Meals Disallowed (`IRC § 274(n)`) | {bridge['meals_50pct_disallowed_formatted']} |",
                f"| M-1 Add-Back: Nondeductible Penalties (`IRC § 162(f)`) | {bridge['nondeductible_penalties_formatted']} |",
                f"| Memo: Shareholder Distributions (`3200`, M-2 / AAA) | {equity_memo.get('shareholder_distributions_formatted', '$0.00')} |",
                f"| 1099-NEC Reportable Vendors (>= {ws_1099['threshold_formatted']}) | {ws_1099['summary']['requires_1099_nec_count']} |",
                "",
            ]
        )
    elif tpl_canon == "partnership-1065":
        lines.extend(
            [
                "## 3. Form 1065 & 1099-NEC Executive Summary",
                "",
                "| Metric | Amount |",
                "|---|---:|",
                f"| Form 1065 Line 1a — Gross Receipts | {lead['line_1a_gross_receipts_formatted']} |",
                f"| Form 1065 Line 2 — Cost of Goods Sold | {lead['line_2_cogs_formatted']} |",
                f"| Form 1065 Line 8 — Total Income | {lead['line_8_total_income_formatted']} |",
                f"| Form 1065 Line 10 — Guaranteed Payments to Partners | {lead['line_10_guaranteed_payments_formatted']} |",
                f"| Form 1065 Line 21 — Total Deductions | {lead['line_21_total_deductions_formatted']} |",
                f"| **Form 1065 Line 22 — Ordinary Business Income (Loss)** | **{lead['line_22_ordinary_income_formatted']}** |",
                f"| Book Net Income (Pre-Tax Adjustments) | {bridge['book_net_income_formatted']} |",
                f"| M-1 Add-Back: 50% Meals Disallowed (`IRC § 274(n)`) | {bridge['meals_50pct_disallowed_formatted']} |",
                f"| M-1 Add-Back: Nondeductible Penalties (`IRC § 162(f)`) | {bridge['nondeductible_penalties_formatted']} |",
                f"| Memo: Partner Distributions (`3200`, M-2) | {equity_memo.get('partner_distributions_formatted', '$0.00')} |",
                f"| 1099-NEC Reportable Vendors (>= {ws_1099['threshold_formatted']}) | {ws_1099['summary']['requires_1099_nec_count']} |",
                "",
            ]
        )
    elif tpl_canon == "schedule-e-rental":
        lines.extend(
            [
                "## 3. Schedule E (Rental Real Estate) & 1099-NEC Executive Summary",
                "",
                "| Metric | Amount |",
                "|---|---:|",
                f"| Properties Reported | {lead['property_count']} |",
                f"| Schedule E Line 3 — Rents Received | {lead['line_3_rents_received_formatted']} |",
                f"| Schedule E Line 18 — Depreciation Expense | {lead['line_18_depreciation_formatted']} |",
                f"| Schedule E Line 20 — Total Expenses | {lead['line_20_total_expenses_formatted']} |",
                f"| **Schedule E Line 21 — Net Rental Income (Loss)** | **{lead['line_21_net_rental_income_formatted']}** |",
                f"| Book Net Income (Pre-Tax Adjustments) | {bridge['book_net_income_formatted']} |",
                f"| Add-Back: 50% Meals Disallowed (`IRC § 274(n)`) | {bridge['meals_50pct_disallowed_formatted']} |",
                f"| Add-Back: Nondeductible Penalties (`IRC § 162(f)`) | {bridge['nondeductible_penalties_formatted']} |",
                f"| 1099-NEC Reportable Vendors (>= {ws_1099['threshold_formatted']}) | {ws_1099['summary']['requires_1099_nec_count']} |",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "## 3. Schedule C & 1099-NEC Executive Summary",
                "",
                "| Metric | Amount |",
                "|---|---:|",
                f"| Schedule C Line 1 — Gross Receipts | {lead['line_1_gross_receipts_formatted']} |",
                f"| Schedule C Line 2 — Returns & Allowances | {lead['line_2_returns_allowances_formatted']} |",
                f"| Schedule C Line 4 — Cost of Goods Sold | {lead['line_4_cogs_formatted']} |",
                f"| Schedule C Line 7 — Gross Income | {lead['line_7_gross_income_formatted']} |",
                f"| Schedule C Line 28 — Total Deductible Expenses | {lead['line_28_total_expenses_formatted']} |",
                f"| **Schedule C Line 31 — Tentative Net Profit (Loss)** | **{lead['line_31_tentative_profit_formatted']}** |",
                f"| Book Net Income (Pre-Tax Adjustments) | {bridge['book_net_income_formatted']} |",
                f"| Add-Back: 50% Meals Disallowed (`IRC § 274(n)`) | {bridge['meals_50pct_disallowed_formatted']} |",
                f"| Add-Back: Nondeductible Penalties (`IRC § 162(f)`) | {bridge['nondeductible_penalties_formatted']} |",
                f"| Memo: Owner Contributions (`3100`, Balance Sheet) | {equity_memo['owner_contributions_formatted']} |",
                f"| Memo: Owner Draws & Personal (`3200`, Balance Sheet) | {equity_memo['owner_draws_formatted']} |",
                f"| Memo: Owner Est. Taxes Paid (`3300`, Balance Sheet) | {equity_memo['owner_est_taxes_paid_formatted']} |",
                f"| 1099-NEC Reportable Vendors (>= {ws_1099['threshold_formatted']}) | {ws_1099['summary']['requires_1099_nec_count']} |",
                "",
            ]
        )
    return "\n".join(lines)


def _resolve_de_minimis_threshold_cents(
    ext_meta: Dict[str, str],
    policy: Optional[Dict[str, Any]] = None,
) -> Tuple[int, str]:
    """
    Resolve the de minimis safe harbor capitalization threshold in exact cents.
    Defaults to $2,500.00 (250_000 cents, Treas. Reg. § 1.263(a)-1(f) non-AFS limit).
    """
    if policy is not None and policy.get("de_minimis_threshold_cents") is not None:
        val = strict_int(policy["de_minimis_threshold_cents"], "de_minimis_threshold_cents")
        if val > 0:
            src = str(policy.get("de_minimis_source") or "workspace policy")
            return val, src
    for key in (
        "de_minimis_threshold_cents",
        "de_minimis_safe_harbor_cents",
        "capitalization_threshold_cents",
    ):
        raw = ext_meta.get(key)
        if raw is not None and str(raw).strip() != "":
            try:
                val = strict_int(str(raw).strip(), key)
                if val > 0:
                    return val, f"workspace policy (`ext_meta.{key}`)"
            except ValueError:
                pass
    return 250_000, "default non-AFS safe harbor"


def _render_positions_md(
    ws: Dict[str, Any],
    tax_year: int,
    chain: Dict[str, Any],
    active_lock: Optional[Dict[str, Any]],
    blockers: Dict[str, Any],
    lead: Dict[str, Any],
    bs: Dict[str, Any],
    ws_1099: Dict[str, Any],
    *,
    recon_payload: Optional[Dict[str, Any]] = None,
    policy: Optional[Dict[str, Any]] = None,
    readiness_verdict: str = "EXCEPTIONS_OPEN",
    readiness_reasons: Optional[List[str]] = None,
) -> str:
    """
    Deterministically render `POSITIONS.md` ("Positions Taken — CPA Workpaper Summary")
    for inclusion in the immutable year-end CPA `.zip` binder and `MANIFEST.json`.
    """
    pol = policy or {}
    ext_meta: Dict[str, str] = dict(pol.get("ext_meta") or {})
    display_name = ws.get("display_name") or ws.get("slug") or "Client"
    ein_last4 = ws.get("ein_last4") or "N/A"
    industry = ws.get("industry") or "N/A"
    filing_status = ws.get("filing_status") or "single"
    template = ws.get("template") or "schedule-c-cash"
    tpl_canon = canonical_template_name(lead.get("template") or template)
    form_name = str(lead.get("form") or "Schedule C")

    start_date = str(lead.get("start_date") or f"{tax_year}-01-01")
    end_date = str(lead.get("end_date") or f"{tax_year}-12-31")

    raw_basis = str(pol.get("accounting_basis") or "").strip().lower()
    if raw_basis in {"cash", "accrual", "modified_cash", "hybrid"}:
        accounting_basis = raw_basis
        basis_source = str(pol.get("accounting_basis_source") or "workspace policy")
    elif "accrual" in tpl_canon.lower():
        accounting_basis = "accrual"
        basis_source = f"template (`{tpl_canon}`)"
    else:
        accounting_basis = "cash"
        basis_source = f"template (`{tpl_canon}`)"
    basis_label = accounting_basis.replace("_", " ").title()

    de_minimis_cents, de_minimis_source = _resolve_de_minimis_threshold_cents(ext_meta, pol)
    de_minimis_fmt = _fmt_cents(de_minimis_cents)
    de_minimis_flagged_count = int(pol.get("de_minimis_flagged_count", 0))
    two_step_signoff = bool(pol.get("require_two_step_signoff", False))

    bridge = lead["book_to_tax_bridge"]
    tax_net_fmt = (
        lead.get("line_31_tentative_profit_formatted")
        or lead.get("line_21_ordinary_income_formatted")
        or lead.get("line_22_ordinary_income_formatted")
        or lead.get("line_21_net_rental_income_formatted")
        or lead.get("tax_net_income_formatted")
        or "$0.00"
    )

    lock_summary = "NONE (Unlocked)"
    if active_lock:
        lock_summary = (
            f"`{active_lock['event_type']}` through `{active_lock['lock_through_date']}` "
            f"(by `{active_lock['actor']}`, reason: {_md_escape(active_lock['reason'])}, "
            f"tb_digest: `{active_lock['tb_digest'][:16]}`)"
        )

    readiness_label = (
        "READY FOR TAX PREP"
        if readiness_verdict == "READY"
        else "OPEN ITEMS REQUIRE CPA REVIEW"
    )

    lines: List[str] = [
        f"# Positions Taken — CPA Workpaper Summary ({_md_escape(display_name)}, TY{tax_year})",
        "",
        "> Deterministic workpaper summary of accounting methods, tax-return positions, compliance screening rules,",
        "> statement tie-outs, and cryptographic close controls reflected in this year-end CPA binder.",
        "",
        "## 1. Entity Metadata, Accounting Basis & Fiscal Period",
        "",
        f"- **Entity / Client Name:** {_md_escape(display_name)}",
        f"- **Workspace Slug:** `{ws.get('slug', '')}`",
        f"- **Tax Return Form / Template:** `{form_name}` (`{tpl_canon}`)",
        f"- **Filing Status:** `{filing_status}`",
        f"- **Industry:** {_md_escape(industry)}",
        f"- **EIN (Last 4):** `{ein_last4}`",
        f"- **Accounting Basis:** `{basis_label}` (`{accounting_basis}`, sourced from {basis_source}; `IRC § 446`)",
        f"- **Fiscal Period:** `{start_date}` through `{end_date}` (`TY{tax_year}`)",
        f"- **Binder Readiness Status:** `{readiness_label}` (`{readiness_verdict}`)",
        "",
        "## 2. Capitalization Policy — De Minimis Safe Harbor",
        "",
        f"- **Capitalization Threshold:** `{de_minimis_fmt}` per invoice or item ({de_minimis_source})",
        "- **Statutory Authority:** `Treas. Reg. § 1.263(a)-1(f)` (Tangible Property Regulations — De Minimis Safe Harbor Election)",
        "- **Policy Treatment:** Tangible property outlays below the safe harbor threshold are expensed as incurred;",
        f"  outlays at or above `{de_minimis_fmt}` are flagged for fixed-asset capitalization review vs. immediate expensing.",
        "- **Election Note:** Attach the annual `Treas. Reg. § 1.263(a)-1(f)` de minimis safe harbor election statement to the timely filed federal return.",
        f"- **Transactions Flagged for De Minimis Review in TY{tax_year}:** `{de_minimis_flagged_count}`",
        "",
        f"## 3. Book-to-Tax M-1 Adjustments ({form_name})",
        "",
        "| Book-to-Tax Reconciliation Item | Authority | Amount |",
        "|---|---|---:|",
        f"| Book Net Income (Pre-Tax Adjustments) | GAAP / Cash-Basis Ledger | {bridge['book_net_income_formatted']} |",
        f"| + 50% Business Meals Disallowed | `IRC § 274(n)` | {bridge['meals_50pct_disallowed_formatted']} |",
        f"| + Nondeductible Penalties & Fines | `IRC § 162(f)` | {bridge['nondeductible_penalties_formatted']} |",
        f"| + Other Book-to-Tax Disallowed Differences | Statutory / M-1 | {bridge.get('other_disallowed_formatted', '$0.00')} |",
        f"| Total M-1 Add-Backs | | {bridge['total_addbacks_formatted']} |",
        f"| **Reconciled Tax Net Income ({form_name})** | `reconciles={bridge['reconciles']}` | **{tax_net_fmt}** |",
        "",
    ]

    # Non-P&L equity / distribution treatment
    if tpl_canon == "s-corp-1120s":
        eq = lead.get("shareholder_equity_memo") or {}
        lines.extend(
            [
                "### Shareholder Distributions & Equity Treatment (Excluded from Ordinary Income)",
                "",
                f"- **Shareholder Distributions (`3200`, Schedule M-2 / AAA):** `{eq.get('shareholder_distributions_formatted', '$0.00')}`",
                "- **Position:** Shareholder distributions are recorded directly to equity/AAA and excluded from Form 1120-S ordinary deductions (`IRC § 1368`).",
                "",
            ]
        )
    elif tpl_canon == "partnership-1065":
        eq = lead.get("partner_capital_memo") or {}
        lines.extend(
            [
                "### Partner Distributions & Capital Treatment (Excluded from Ordinary Income)",
                "",
                f"- **Partner Distributions (`3200`, Schedule M-2):** `{eq.get('partner_distributions_formatted', '$0.00')}`",
                "- **Position:** Partner draws/distributions are recorded to partner capital accounts and excluded from Form 1065 ordinary deductions (`IRC § 731`).",
                "",
            ]
        )
    if tpl_canon in ("s-corp-1120s", "partnership-1065"):
        k1_to = blockers.get("k1_tieout") or {}
        if k1_to.get("configured"):
            lines.extend(
                [
                    "### Prior-Year Schedule K-1 / Opening Equity Tie-Out",
                    "",
                    f"- **Status:** `{k1_to.get('status')}` (Prior Year: `TY{k1_to.get('prior_year_k1_tax_year')}` | Ref: `{_md_escape(k1_to.get('prior_year_k1_reference') or 'manual')}`)",
                    f"- **Prior-Year Filed K-1 / Schedule L Ending Equity:** `{k1_to.get('prior_year_k1_ending_equity_formatted')}`",
                    f"- **Current-Year Opening Ledger Equity (`{k1_to.get('fiscal_year_start')}`):** `{k1_to.get('opening_ledger_equity_formatted')}`",
                    f"- **Tie-Out Variance:** `{k1_to.get('variance_formatted')}`",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "### Prior-Year Schedule K-1 / Opening Equity Tie-Out",
                    "",
                    "- **Status:** `UNCONFIGURED_PASSTHROUGH` — Prior-year filed Schedule K-1 / Schedule L ending equity has not yet been recorded for tie-out verification.",
                    "- **What Fact Would Change This:** Confirm ending capital/AAA/retained earnings from the prior-year filed return and run `localcpa smb k1-tieout` so opening balances tie out to `$0.00` before March 15.",
                    "",
                ]
            )
    elif tpl_canon == "schedule-e-rental":
        lines.extend(
            [
                "### Rental Property & Depreciation Memo",
                "",
                f"- **Properties Reported:** `{lead.get('property_count', 0)}`",
                f"- **Schedule E Line 18 — Depreciation Expense:** `{lead.get('line_18_depreciation_formatted', '$0.00')}`",
                "",
            ]
        )
    else:
        eq = lead.get("owner_equity_memo") or {}
        lines.extend(
            [
                "### Owner Draws & Equity Activity (Balance Sheet Only — Excluded from Schedule C)",
                "",
                "| Equity Account | Balance Sheet Activity |",
                "|---|---:|",
                f"| Owner Contributions (`3100`) | {eq.get('owner_contributions_formatted', '$0.00')} |",
                f"| Owner Draws & Personal (`3200`) | {eq.get('owner_draws_formatted', '$0.00')} |",
                f"| Owner Estimated Taxes Paid (`3300`) | {eq.get('owner_est_taxes_paid_formatted', '$0.00')} |",
                "",
            ]
        )

    # Section 4: 1099-NEC Screening Policy
    summary_1099 = ws_1099.get("summary") or {}
    w9_chase = ws_1099.get("w9_chase_list") or []
    unmapped_1099 = ws_1099.get("unmapped_payees") or []
    eff_1099_yr = int(ws_1099.get("tax_year", tax_year))
    threshold_fmt = str(ws_1099.get("threshold_formatted", "$2,000.00"))
    authority_1099 = str(ws_1099.get("authority") or "")
    if eff_1099_yr <= 2025:
        threshold_regime = "TY2025 `$600.00` statutory threshold (`IRC § 6041A`; TY2026+ increases to `$2,000.00` under OBBBA)"
    else:
        threshold_regime = "TY2026+ `$2,000.00` OBBBA threshold (`P.L. 119-21`, raised from TY2025 `$600.00`)"

    lines.extend(
        [
            "## 4. Form 1099-NEC Screening & Payment Rail Policy",
            "",
            f"- **Active TY{eff_1099_yr} Reporting Threshold:** `{threshold_fmt}` — {threshold_regime}",
            f"- **Statutory Authority:** `{_md_escape(authority_1099)}`" if authority_1099 else "- **Statutory Authority:** `IRC § 6041A`",
            "- **Payment Rail Exclusions (`IRC § 6050W`):** Credit card, debit card, and Third-Party Settlement Organization (TPSO / PayPal / Stripe) payments are excluded from Form 1099-NEC and reported on Form 1099-K by the payment processor.",
            "- **Entity Exemptions:** C-Corporations, S-Corporations, and tax-exempt/government entities are excluded, except legal and medical service payments (`IRC § 6045(f)` / `IRC § 6041`).",
            "",
            "| 1099-NEC Screening Metric | Value |",
            "|---|---:|",
            f"| Reportable Vendors (`>= {threshold_fmt}`) | {summary_1099.get('requires_1099_nec_count', 0)} |",
            f"| Total Reportable Rail Payments (ACH / Check / Wire / Zelle / Cash) | {summary_1099.get('total_reportable_rail_formatted', '$0.00')} |",
            f"| Total Excluded Card / TPSO Payments (`IRC § 6050W` / 1099-K rail) | {summary_1099.get('total_excluded_card_or_tpso_formatted', '$0.00')} |",
            f"| Reportable / Approaching Vendors Missing W-9 (`w9_chase_list`) | {len(w9_chase)} |",
            f"| Unmapped Payees on 1099-Tracked Accounts | {len(unmapped_1099)} |",
            "",
        ]
    )
    if w9_chase:
        lines.extend(
            [
                "### Missing W-9 Action Items",
                "",
                "| Vendor | Classification | W-9 Status | Reportable Rail Paid |",
                "|---|---|---|---:|",
            ]
        )
        for item in sorted(w9_chase, key=lambda x: str(x.get("vendor_name") or "").lower()):
            lines.append(
                f"| {_md_escape(item.get('vendor_name'))} "
                f"| `{_md_escape(item.get('tax_classification'))}` "
                f"| `{_md_escape(item.get('w9_status'))}` "
                f"| {item.get('reportable_rail_formatted', '$0.00')} |"
            )
        lines.append("")

    # Section 5: Statement Tie-Out Summary
    recons = list((recon_payload or {}).get("reconciliations") or [])
    batches = list((recon_payload or {}).get("import_batches") or [])
    # Scope to statements overlapping [start_date, end_date]
    yr_recons = [
        r for r in recons
        if str(r.get("period_end") or "") >= start_date and str(r.get("period_start") or "") <= end_date
    ]
    yr_batches = [
        b for b in batches
        if str(b.get("period_end") or "") >= start_date and str(b.get("period_start") or "") <= end_date
    ]

    acct_summary: Dict[str, Dict[str, Any]] = {}
    for b in yr_batches:
        code = str(b.get("account_code") or "")
        entry = acct_summary.setdefault(
            code,
            {
                "account_code": code,
                "institution": "",
                "last4": "",
                "kind": "",
                "batch_count": 0,
                "recon_count": 0,
                "stmt_variance_abs_cents": 0,
                "gl_variance_abs_cents": 0,
            },
        )
        entry["batch_count"] += 1
        entry["stmt_variance_abs_cents"] += abs(int(b.get("variance_cents") or 0))

    for r in yr_recons:
        code = str(r.get("account_code") or "")
        entry = acct_summary.setdefault(
            code,
            {
                "account_code": code,
                "institution": "",
                "last4": "",
                "kind": "",
                "batch_count": 0,
                "recon_count": 0,
                "stmt_variance_abs_cents": 0,
                "gl_variance_abs_cents": 0,
            },
        )
        if r.get("institution"):
            entry["institution"] = str(r["institution"])
        if r.get("last4"):
            entry["last4"] = str(r["last4"])
        if r.get("kind"):
            entry["kind"] = str(r["kind"])
        if str(r.get("status") or "") == "reconciled":
            entry["recon_count"] += 1
        entry["gl_variance_abs_cents"] += abs(int(r.get("variance_cents") or 0))

    lines.extend(
        [
            "## 5. Statement Tie-Out & Reconciliation Summary",
            "",
            f"- **Balance Sheet Tie-Out:** `{'BALANCED' if bs.get('balanced') else 'OUT OF BALANCE'}` "
            f"(Assets {bs['total_assets_formatted']} == Liabilities + Equity {bs['total_liabilities_and_equity_formatted']})",
            f"- **Transfers Clearing (`1099`) Year-End Balance:** `{blockers.get('transfers_clearing_balance_formatted', '$0.00')}`",
            "",
        ]
    )
    if acct_summary:
        lines.extend(
            [
                "| Account | Institution / Last 4 | Type | Statements Imported | Reconciled | Statement Tie-Out Variance | GL Recon Variance | Status |",
                "|---|---|---|---:|---:|---:|---:|---|",
            ]
        )
        for code in sorted(acct_summary.keys()):
            a = acct_summary[code]
            inst_label = _md_escape(a["institution"]) if a["institution"] else "Bank/Card"
            if a["last4"]:
                inst_label = f"{inst_label} (••••{a['last4']})"
            kind_label = a["kind"] or "bank"
            stmt_var_fmt = _fmt_cents(a["stmt_variance_abs_cents"])
            gl_var_fmt = _fmt_cents(a["gl_variance_abs_cents"])
            if a["stmt_variance_abs_cents"] == 0 and a["gl_variance_abs_cents"] == 0 and a["recon_count"] >= a["batch_count"] and a["recon_count"] > 0:
                status_label = "`RECONCILED ($0.00)`"
            elif a["stmt_variance_abs_cents"] != 0 or a["gl_variance_abs_cents"] != 0:
                status_label = "`VARIANCE`"
            else:
                status_label = "`PENDING_RECON`"
            lines.append(
                f"| `{code}` | {inst_label} | `{kind_label}` | {a['batch_count']} | {a['recon_count']} "
                f"| {stmt_var_fmt} | {gl_var_fmt} | {status_label} |"
            )
        lines.append("")
    else:
        lines.extend(
            [
                f"No bank or credit card statement batches imported for TY{tax_year}.",
                "",
            ]
        )

    # Section 6: Cryptographic Integrity & Close Controls
    lines.extend(
        [
            "## 6. Cryptographic Integrity, Period Lock & Open Review Controls",
            "",
            f"- **Ledger Hash-Chain Verification (`verify_chain`):** `{'VERIFIED' if chain.get('valid') else 'INVALID'}`",
            f"- **Ledger Head Hash:** `{chain.get('head_hash', 'GENESIS')}`",
            f"- **Journal Entries Verified:** `{chain.get('entries_verified', 0)}` (Core Schema v`{chain.get('schema_version', 2)}`, `{chain.get('mode', 'sha256')}`)",
            f"- **Active Period Lock:** {lock_summary}",
            f"- **Two-Step Sign-Off Policy (`require_two_step_signoff`):** `{'ENABLED' if two_step_signoff else 'DISABLED'}`",
            "",
            "| Close Control Check | Open Count |",
            "|---|---:|",
            f"| Transactions Needs Review (`needs_review`) | {blockers.get('needs_review_count', 0)} |",
            f"| Ready but Unposted Drafts (`ready`) | {blockers.get('ready_unposted_count', 0)} |",
            f"| Unresolved Client Questions (`ask_client`) | {blockers.get('ask_client_count', 0)} |",
            f"| Unreconciled Statement Batches | {blockers.get('unreconciled_batches_count', 0)} |",
            f"| Stale Reconciliations | {blockers.get('stale_reconciliations_count', 0)} |",
            f"| 1099-NEC Vendors Missing W-9 | {blockers.get('missing_w9_1099_count', 0)} |",
            f"| Unmapped P&L Accounts Missing Tax-Line Map | {blockers.get('unmapped_accounts_count', 0)} |",
            "",
        ]
    )
    if readiness_reasons:
        lines.append(f"**Open Readiness Exceptions:** `{'`, `'.join(readiness_reasons)}`")
        lines.append("")
    else:
        lines.append("**Close Control Verdict:** No open exceptions; ledger and workpapers are `READY` for tax preparation.")
        lines.append("")

    return "\n".join(lines)


def _render_entity_lead_sheet_md(lead: Dict[str, Any]) -> str:
    """Render Markdown lead sheet for Form 1120-S, Form 1065, or Schedule E."""
    tpl = canonical_template_name(lead.get("template") or "")
    if tpl == "schedule-c-cash":
        return _render_schedule_c_md(lead)
    bridge = lead["book_to_tax_bridge"]
    lines = [
        f"# {lead.get('form', 'Tax Lead Sheet')} — {_md_escape(lead['display_name'])} (TY{lead['tax_year']})",
        "",
        f"- **Period:** `{lead['start_date']}` through `{lead['end_date']}`",
        f"- **Template:** `{tpl}` | **Fund:** `{lead['fund_code']}`",
        "",
        "## Tax-Line Summary",
        "",
        "| Line | Part | Description | Book | Disallowed | Tax Return | Entries |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for ln in lead.get("lines", []):
        lines.append(
            f"| Line {ln['form_line']} | {_md_escape(ln['part'])} | {_md_escape(ln['label'])} "
            f"| {ln['book_formatted']} | {ln['disallowed_formatted']} | {ln['tax_formatted']} | {ln['entry_count']} |"
        )
    lines.extend(
        [
            "",
            f"**Net Tax Income / (Loss):** `{lead.get('tax_net_income_formatted', '$0.00')}`",
            "",
            "## Book-to-Tax M-1 Bridge",
            "",
            "| Item | Amount |",
            "|---|---:|",
            f"| Book Net Income | {bridge['book_net_income_formatted']} |",
            f"| Add-Back: 50% Meals Disallowed (`IRC § 274(n)`) | {bridge['meals_50pct_disallowed_formatted']} |",
            f"| Add-Back: Nondeductible Penalties (`IRC § 162(f)`) | {bridge['nondeductible_penalties_formatted']} |",
            f"| Add-Back: Other Nondeductible / M-1 Adjustments | {bridge.get('other_disallowed_formatted', '$0.00')} |",
            f"| Total Adjustments | {bridge['total_addbacks_formatted']} |",
            f"| **Reconciled Tax Net Income** (`reconciles={bridge['reconciles']}`) | **{lead.get('tax_net_income_formatted', '$0.00')}** |",
            "",
        ]
    )
    if tpl == "schedule-e-rental" and lead.get("properties"):
        lines.extend(
            [
                "## Per-Property Schedule E Breakdown",
                "",
                "| Property | Rents Received | Depreciation (L18) | Total Expenses (L20) | Net Rental Income (L21) |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for prop in lead["properties"]:
            lines.append(
                f"| {_md_escape(prop['fund_code'])} ({_md_escape(prop['property_name'])}) "
                f"| {prop['line_3_rents_received_formatted']} | {prop['line_18_depreciation_formatted']} "
                f"| {prop['line_20_total_expenses_formatted']} | {prop['line_21_net_rental_income_formatted']} |"
            )
        lines.append("")
    return "\n".join(lines)


def _render_entity_lead_sheet_csv(lead: Dict[str, Any]) -> str:
    """Render formula-safe CSV lead sheet for Form 1120-S, Form 1065, or Schedule E."""
    tpl = canonical_template_name(lead.get("template") or "")
    if tpl == "schedule-c-cash":
        return _render_schedule_c_csv(lead)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        ["Template", "Part", "FormLine", "TaxLine", "Label", "Book", "Disallowed", "TaxReturn", "EntryCount"]
    )
    for ln in lead.get("lines", []):
        writer.writerow(
            [
                _csv_safe_cell(tpl),
                _csv_safe_cell(ln["part"]),
                _csv_safe_cell(ln["form_line"]),
                _csv_safe_cell(ln["tax_line"]),
                _csv_safe_cell(ln["label"]),
                f"{from_cents(ln['book_cents']):.2f}",
                f"{from_cents(ln['disallowed_cents']):.2f}",
                f"{from_cents(ln['tax_cents']):.2f}",
                str(ln["entry_count"]),
            ]
        )
    return buf.getvalue()


def _lead_sheet_filenames(template: str) -> Tuple[str, str]:
    canon = canonical_template_name(template)
    if canon == "s-corp-1120s":
        return "01_FORM_1120S_LEAD_SHEET.md", "01_FORM_1120S_LEAD_SHEET.csv"
    if canon == "partnership-1065":
        return "01_FORM_1065_LEAD_SHEET.md", "01_FORM_1065_LEAD_SHEET.csv"
    if canon == "schedule-e-rental":
        return "01_SCHEDULE_E_LEAD_SHEET.md", "01_SCHEDULE_E_LEAD_SHEET.csv"
    return "01_SCHEDULE_C_LEAD_SHEET.md", "01_SCHEDULE_C_LEAD_SHEET.csv"


def _render_schedule_c_md(lead: Dict[str, Any]) -> str:
    bridge = lead["book_to_tax_bridge"]
    eq = lead["owner_equity_memo"]

    lines = [
        f"# Schedule C Tax-Line Lead Sheet — {_md_escape(lead['display_name'])} (TY{lead['tax_year']})",
        "",
        f"- **Period:** `{lead['start_date']}` through `{lead['end_date']}`",
        f"- **Fund:** `{lead['fund_code']}`",
        "",
        "## Part I — Income & Part III — Cost of Goods Sold",
        "",
        "| Line | Description | Book | Disallowed | Tax Return | Entries |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for ln in lead["part_i_income"] + lead["part_iii_cogs"]:
        if ln["book_cents"] == 0 and ln["entry_count"] == 0:
            continue
        lines.append(
            f"| Line {ln['form_line']} | {_md_escape(ln['label'])} | {ln['book_formatted']} "
            f"| {ln['disallowed_formatted']} | {ln['tax_formatted']} | {ln['entry_count']} |"
        )
    lines.extend(
        [
            f"| **Line 3** | **Net receipts (Line 1 - Line 2)** | | | **{lead['line_3_net_receipts_formatted']}** | |",
            f"| **Line 4** | **Cost of goods sold (Part III Line 42)** | | | **{lead['line_4_cogs_formatted']}** | |",
            f"| **Line 5** | **Gross profit (Line 3 - Line 4)** | | | **{lead['line_5_gross_profit_formatted']}** | |",
            f"| **Line 7** | **Gross income (Line 5 + Line 6)** | | | **{lead['line_7_gross_income_formatted']}** | |",
            "",
            "## Part II — Expenses (Lines 8–26 & Line 27a)",
            "",
            "| Line | Description | Book | Disallowed | Tax Return | Entries |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for ln in lead["part_ii_expenses"]:
        if ln["book_cents"] == 0 and ln["entry_count"] == 0:
            continue
        lines.append(
            f"| Line {ln['form_line']} | {_md_escape(ln['label'])} | {ln['book_formatted']} "
            f"| {ln['disallowed_formatted']} | {ln['tax_formatted']} | {ln['entry_count']} |"
        )
    l27 = lead["part_v_line_27a"]
    if l27["book_cents"] != 0 or l27["entry_count"] > 0:
        lines.append(
            f"| Line 27a | {_md_escape(l27['label'])} | {l27['book_formatted']} "
            f"| {l27['disallowed_formatted']} | {l27['tax_formatted']} | {l27['entry_count']} |"
        )
    lines.extend(
        [
            f"| **Line 28** | **Total expenses** | | | **{lead['line_28_total_expenses_formatted']}** | |",
            f"| **Line 31** | **Tentative net profit or (loss)** | | | **{lead['line_31_tentative_profit_formatted']}** | |",
            "",
            "## Part V — Other Expenses (Line 27a Itemized)",
            "",
        ]
    )
    if lead["part_v_other_expenses"]:
        lines.extend(
            [
                "| Account | Description | Book | Disallowed | Tax Return | Entries |",
                "|---|---|---:|---:|---:|---:|",
            ]
        )
        for a in lead["part_v_other_expenses"]:
            lines.append(
                f"| {a['account_code']} | {_md_escape(a['account_name'])} | {a['book_formatted']} "
                f"| {a['disallowed_formatted']} | {a['tax_formatted']} | {a['entry_count']} |"
            )
    else:
        lines.append("No Part V Other Expenses activity.")

    lines.extend(
        [
            "",
            "## Book-to-Tax Bridge (Schedule M-1 Equivalent)",
            "",
            "| Bridge Item | Amount |",
            "|---|---:|",
            f"| Book Net Income | {bridge['book_net_income_formatted']} |",
            f"| + 50% Meals Disallowed (`IRC § 274(n)`) | {bridge['meals_50pct_disallowed_formatted']} |",
            f"| + Nondeductible Penalties & Fines (`IRC § 162(f)`) | {bridge['nondeductible_penalties_formatted']} |",
            f"| + Other Disallowed Book-to-Tax Differences | {bridge['other_disallowed_formatted']} |",
            f"| **= Schedule C Line 31 Tentative Profit** | **{bridge['line_31_tentative_profit_formatted']}** |",
            f"| Bridge Reconciliation Check | `{'RECONCILED' if bridge['reconciles'] else 'DISCREPANCY'}` |",
            "",
            "## Owner Equity Activity Memo (Balance Sheet — Excluded from Schedule C)",
            "",
            "| Equity Item | Amount |",
            "|---|---:|",
            f"| Owner Contributions (`3100`) | {eq['owner_contributions_formatted']} |",
            f"| Owner Draws & Personal (`3200`) | {eq['owner_draws_formatted']} |",
            f"| Owner Estimated Taxes Paid (`3300`) | {eq['owner_est_taxes_paid_formatted']} |",
            "",
        ]
    )
    return "\n".join(lines)


def _render_schedule_c_csv(lead: Dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "part",
            "form_line",
            "tax_line",
            "label",
            "account_code",
            "account_name",
            "deductibility_bps",
            "book_amount",
            "disallowed_amount",
            "tax_amount",
            "entry_count",
        ]
    )
    for ln in lead["part_i_income"] + lead["part_iii_cogs"] + lead["part_ii_expenses"] + [lead["part_v_line_27a"]]:
        for a in ln["accounts"]:
            writer.writerow(
                [
                    _csv_safe_cell(ln["part"]),
                    _csv_safe_cell(ln["form_line"]),
                    _csv_safe_cell(ln["tax_line"]),
                    _csv_safe_cell(ln["label"]),
                    _csv_safe_cell(a["account_code"]),
                    _csv_safe_cell(a["account_name"]),
                    int(a["deductibility_bps"]),
                    f"{from_cents(int(a['book_cents'])):.2f}",
                    f"{from_cents(int(a['disallowed_cents'])):.2f}",
                    f"{from_cents(int(a['tax_cents'])):.2f}",
                    int(a["entry_count"]),
                ]
            )
    for a in lead["nondeductible_items"]:
        writer.writerow(
            [
                _csv_safe_cell("Reconciliation"),
                _csv_safe_cell("N/A"),
                _csv_safe_cell("NONE_nondeductible"),
                _csv_safe_cell("Nondeductible items (Book only)"),
                _csv_safe_cell(a["account_code"]),
                _csv_safe_cell(a["account_name"]),
                int(a["deductibility_bps"]),
                f"{from_cents(int(a['book_cents'])):.2f}",
                f"{from_cents(int(a['disallowed_cents'])):.2f}",
                f"{from_cents(int(a['tax_cents'])):.2f}",
                int(a["entry_count"]),
            ]
        )
    # Summary rows
    bridge = lead["book_to_tax_bridge"]
    writer.writerow(
        [
            _csv_safe_cell("Summary"),
            _csv_safe_cell("7"),
            _csv_safe_cell("LINE_7_GROSS_INCOME"),
            _csv_safe_cell("Gross income"),
            "",
            "",
            10000,
            f"{from_cents(int(lead['line_7_gross_income_cents'])):.2f}",
            "0.00",
            f"{from_cents(int(lead['line_7_gross_income_cents'])):.2f}",
            0,
        ]
    )
    writer.writerow(
        [
            _csv_safe_cell("Summary"),
            _csv_safe_cell("28"),
            _csv_safe_cell("LINE_28_TOTAL_EXPENSES"),
            _csv_safe_cell("Total expenses"),
            "",
            "",
            10000,
            f"{from_cents(int(lead['line_28_total_expenses_cents']) + int(bridge['total_addbacks_cents'])):.2f}",
            f"{from_cents(int(bridge['total_addbacks_cents'])):.2f}",
            f"{from_cents(int(lead['line_28_total_expenses_cents'])):.2f}",
            0,
        ]
    )
    writer.writerow(
        [
            _csv_safe_cell("Summary"),
            _csv_safe_cell("31"),
            _csv_safe_cell("LINE_31_TENTATIVE_PROFIT"),
            _csv_safe_cell("Tentative net profit or (loss)"),
            "",
            "",
            10000,
            f"{from_cents(int(bridge['book_net_income_cents'])):.2f}",
            f"{from_cents(int(bridge['total_addbacks_cents'])):.2f}",
            f"{from_cents(int(lead['line_31_tentative_profit_cents'])):.2f}",
            0,
        ]
    )
    return buf.getvalue()


def _render_pnl_md(pnl: Dict[str, Any]) -> str:
    lines = [
        f"# Profit & Loss Statement ({pnl['start_date']} to {pnl['end_date']})",
        "",
        f"- **Fund:** `{pnl['fund_code']}`",
        "",
        "| Section | Code | Account | Book | Disallowed | Tax-Deductible |",
        "|---|---|---|---:|---:|---:|",
    ]
    for sec, rows in (
        ("Income", pnl["income"]),
        ("COGS", pnl["cogs"]),
        ("Operating Expense", pnl["operating_expenses"]),
        ("Nondeductible", pnl["nondeductible_expenses"]),
    ):
        for r in rows:
            lines.append(
                f"| {sec} | {r['account_code']} | {_md_escape(r['account_name'])} "
                f"| {r['book_formatted']} | {r['disallowed_formatted']} | {r['tax_deductible_formatted']} |"
            )

    lines.extend(
        [
            "",
            "## Summary",
            "",
            "| Line | Book | Tax |",
            "|---|---:|---:|",
            f"| Total Income | {pnl['total_income_formatted']} | {pnl['tax_total_income_formatted']} |",
            f"| Total COGS | {pnl['total_cogs_formatted']} | {pnl['tax_total_cogs_formatted']} |",
            f"| **Gross Profit** | **{pnl['gross_profit_formatted']}** | **{pnl['tax_gross_profit_formatted']}** |",
            f"| Operating Expenses | {pnl['total_operating_expenses_formatted']} | {pnl['tax_total_operating_expenses_formatted']} |",
            f"| Nondeductible Expenses | {pnl['total_nondeductible_expenses_formatted']} | $0.00 |",
            f"| Non-Deductible Add-Back | {pnl['non_deductible_addback_formatted']} | |",
            f"| **Net Income / Tax Net Profit** | **{pnl['book_net_income_formatted']}** | **{pnl['tax_net_profit_formatted']}** |",
            "",
        ]
    )
    return "\n".join(lines)


def _render_balance_sheet_md(bs: Dict[str, Any]) -> str:
    lines = [
        f"# Balance Sheet (As of {bs['as_of']})",
        "",
        f"- **Fund:** `{bs['fund_code']}`",
        f"- **Fiscal Year Start:** `{bs['fiscal_year_start']}`",
        f"- **Status:** `{'BALANCED' if bs['balanced'] else 'OUT OF BALANCE'}` (Diff: {bs['difference_formatted']})",
        "",
        "## Assets",
        "",
        "| Code | Account | Type | Balance |",
        "|---|---|---|---:|",
    ]
    for a in bs["assets"]:
        lines.append(f"| {a['account_code']} | {_md_escape(a['account_name'])} | {a['acct_type']} | {a['balance_formatted']} |")
    lines.append(f"| **TOTAL ASSETS** | | | **{bs['total_assets_formatted']}** |")

    lines.extend(
        [
            "",
            "## Liabilities",
            "",
            "| Code | Account | Type | Balance |",
            "|---|---|---|---:|",
        ]
    )
    for l in bs["liabilities"]:
        lines.append(f"| {l['account_code']} | {_md_escape(l['account_name'])} | {l['acct_type']} | {l['balance_formatted']} |")
    lines.append(f"| **TOTAL LIABILITIES** | | | **{bs['total_liabilities_formatted']}** |")

    lines.extend(
        [
            "",
            "## Equity & Virtual Retained Earnings",
            "",
            "| Code | Account | Balance |",
            "|---|---|---:|",
        ]
    )
    for eq in bs["posted_equity"]:
        lines.append(f"| {eq['account_code']} | {_md_escape(eq['account_name'])} | {eq['balance_formatted']} |")
    lines.append(
        f"| *Virtual* | Prior-Years Retained Earnings (< {bs['fiscal_year_start']}) | {bs['prior_years_retained_earnings_formatted']} |"
    )
    lines.append(
        f"| *Virtual* | Current-Year Net Income ({bs['fiscal_year_start']}..{bs['as_of']}) | {bs['current_year_net_income_formatted']} |"
    )
    lines.append(f"| **TOTAL EQUITY** | | **{bs['total_equity_formatted']}** |")
    lines.append(
        f"| **TOTAL LIABILITIES & EQUITY** | | **{bs['total_liabilities_and_equity_formatted']}** |"
    )
    lines.append("")
    return "\n".join(lines)


def _render_cash_flow_md(cf: Dict[str, Any]) -> str:
    lines = [
        f"# Statement of Cash Flows — Direct Method ({cf['start_date']} to {cf['end_date']})",
        "",
        f"- **Standard:** `{cf['standard']}`",
        f"- **Fund:** `{cf['fund_code']}`",
        f"- **Cash Tie-Out:** `{'RECONCILED' if cf['reconciles'] else 'DISCREPANCY'}` (Variance: {cf['variance_formatted']})",
        "",
    ]
    for title, rows, net_fmt in (
        ("Operating Activities", cf["operating_activities"], cf["net_cash_operating_formatted"]),
        ("Investing Activities", cf["investing_activities"], cf["net_cash_investing_formatted"]),
        ("Financing Activities", cf["financing_activities"], cf["net_cash_financing_formatted"]),
    ):
        lines.extend(
            [
                f"## {title}",
                "",
                "| Code | Account | Cash Inflows | Cash Outflows | Net Cash |",
                "|---|---|---:|---:|---:|",
            ]
        )
        if rows:
            for r in rows:
                lines.append(
                    f"| {r['account_code']} | {_md_escape(r['account_name'])} "
                    f"| {r['inflows_formatted']} | {r['outflows_formatted']} | {r['net_formatted']} |"
                )
        else:
            lines.append("| — | *No cash activity in period* | $0.00 | $0.00 | $0.00 |")
        lines.append(f"| **Net Cash from {title}** | | | | **{net_fmt}** |")
        lines.append("")

    lines.extend(
        [
            "## Cash Reconciliation (ASC 230)",
            "",
            "| Line | Amount |",
            "|---|---:|",
            f"| Opening Cash (`< {cf['start_date']}`) | {cf['opening_cash_formatted']} |",
            f"| Net Change in Cash (`Operating + Investing + Financing`) | {cf['net_change_in_cash_formatted']} |",
            f"| **Ending Cash (`<= {cf['end_date']}`)** | **{cf['ending_cash_formatted']}** |",
            f"| Tie-Out Variance | {cf['variance_formatted']} |",
            "",
        ]
    )
    return "\n".join(lines)


def _render_1099_csv(ws_1099: Dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "vendor_name",
            "tax_classification",
            "is_legal_or_medical",
            "w9_status",
            "tin_last4",
            "is_exempt",
            "exempt_reason",
            "reportable_rail_amount",
            "excluded_card_or_tpso_amount",
            "total_paid_amount",
            "requires_1099_nec",
            "w9_action_needed",
            "entry_count",
            "accounts",
        ]
    )
    for v in ws_1099["vendors"]:
        writer.writerow(
            [
                _csv_safe_cell(v["vendor_name"]),
                _csv_safe_cell(v["tax_classification"]),
                "yes" if v["is_legal_or_medical"] else "no",
                _csv_safe_cell(v["w9_status"]),
                _csv_safe_cell(v["tin_last4"]),
                "yes" if v["is_exempt"] else "no",
                _csv_safe_cell(v["exempt_reason"]),
                f"{from_cents(int(v['reportable_rail_cents'])):.2f}",
                f"{from_cents(int(v['excluded_card_or_tpso_cents'])):.2f}",
                f"{from_cents(int(v['total_paid_cents'])):.2f}",
                "yes" if v["requires_1099_nec"] else "no",
                "yes" if v["w9_action_needed"] else "no",
                int(v["entry_count"]),
                _csv_safe_cell(";".join(v["accounts"])),
            ]
        )
    for u in ws_1099["unmapped_payees"]:
        writer.writerow(
            [
                _csv_safe_cell(u["payee"]),
                _csv_safe_cell("UNMAPPED_PAYEE"),
                "no",
                _csv_safe_cell("missing"),
                "",
                "no",
                _csv_safe_cell(u["note"]),
                f"{from_cents(int(u['reportable_rail_cents'])):.2f}",
                f"{from_cents(int(u['excluded_card_or_tpso_cents'])):.2f}",
                f"{from_cents(int(u['total_paid_cents'])):.2f}",
                "yes" if u["exceeds_threshold"] else "no",
                "yes" if (u["exceeds_threshold"] or u["approaching_threshold"]) else "no",
                int(u["entry_count"]),
                _csv_safe_cell(";".join(u["accounts"])),
            ]
        )
    return buf.getvalue()


def build_year_end_packet(
    slug: str,
    *,
    tax_year: int = 2026,
    output_path: Optional[Path] = None,
    require_ready: bool = False,
    include_qb_export: bool = False,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Build a deterministic, audit-ready Year-End CPA Workpaper Packet (`.zip`)
    with `0600` permissions and a SHA-256 `MANIFEST.json`.
    """
    ctx = _evaluate_workspace_close_readiness(slug, tax_year=tax_year, data_dir=data_dir)
    paths = ctx["paths"]
    yr = ctx["tax_year"]
    start_date = ctx["start_date"]
    end_date = ctx["end_date"]
    ws = ctx["ws"]
    ws_tpl = ctx["ws_tpl"]
    ws_1099 = ctx["ws_1099"]
    chain = ctx["chain"]
    lead = ctx["lead"]
    bs = ctx["bs"]
    smb = ctx["smb"]
    active_lock = ctx["active_lock"]
    blockers = ctx["blockers"]
    readiness_verdict = ctx["readiness_verdict"]
    readiness_reasons = ctx["readiness_reasons"]

    if require_ready and readiness_verdict != "READY":
        raise ValueError(
            f"Year-end packet for '{paths.slug}' TY{yr} is {readiness_verdict}: "
            f"{', '.join(readiness_reasons)}"
        )

    pnl = profit_and_loss(paths.slug, start_date=start_date, end_date=end_date, data_dir=data_dir)
    cf = cash_flow_direct(
        paths.slug,
        start_date=start_date,
        end_date=end_date,
        data_dir=data_dir,
    )
    tb_md = export_trial_balance_md(paths.books_db, as_of=end_date)
    gl_detail = general_ledger_detail(
        paths.slug,
        start_date=start_date,
        end_date=end_date,
        data_dir=data_dir,
    )
    gl_lines = gl_detail.get("lines", [])
    citation_by_entry: Dict[str, str] = {}
    for gl_row in gl_lines:
        eid = str(gl_row.get("entry_id") or "")
        cit = str(gl_row.get("source_citation") or "")
        if eid and cit and eid not in citation_by_entry:
            citation_by_entry[eid] = cit

    raw_gl_csv = export_csv(paths.books_db)
    gl_in = io.StringIO(raw_gl_csv)
    gl_reader = csv.reader(gl_in)
    gl_rows = list(gl_reader)
    if gl_rows:
        header = gl_rows[0]
        if "source_citation" not in header:
            eid_idx = header.index("entry_id") if "entry_id" in header else -1
            gl_out = io.StringIO()
            gl_writer = csv.writer(gl_out)
            gl_writer.writerow(header + ["source_citation"])
            for row in gl_rows[1:]:
                eid_val = row[eid_idx] if 0 <= eid_idx < len(row) else ""
                gl_writer.writerow(row + [_csv_safe_cell(citation_by_entry.get(eid_val, ""))])
            gl_csv = gl_out.getvalue()
        else:
            gl_csv = raw_gl_csv
    else:
        gl_csv = raw_gl_csv
    ask_client_md = export_ask_client_sheet(paths.slug, fmt="markdown", data_dir=data_dir)
    beancount_txt = export_beancount(paths.books_db)

    con = open_workspace_ledger_ro(paths.slug, data_dir=data_dir)
    try:
        smb_schema_version = None
        positions_policy: Dict[str, Any] = {
            "ext_meta": {},
            "accounting_basis": "",
            "accounting_basis_source": "",
            "de_minimis_flagged_count": 0,
            "require_two_step_signoff": False,
        }
        recon_payload: Dict[str, Any] = {
            "slug": paths.slug,
            "tax_year": yr,
            "has_smb_schema": smb,
            "reconciliations": [],
            "import_batches": [],
        }

        if smb:
            ext_meta_map: Dict[str, str] = {
                str(r["key"]): str(r["value"])
                for r in con.execute("SELECT key, value FROM ext_meta").fetchall()
            }
            positions_policy["ext_meta"] = ext_meta_map
            smb_schema_version = ext_meta_map.get("smb_schema_version")
            positions_policy["require_two_step_signoff"] = (
                ext_meta_map.get("require_two_step_signoff") == "1"
            )

            tp_row = con.execute(
                "SELECT accounting_basis FROM tax_profile WHERE tax_year = ?",
                (yr,),
            ).fetchone()
            if tp_row is None:
                tp_row = con.execute(
                    "SELECT accounting_basis FROM tax_profile ORDER BY tax_year DESC LIMIT 1"
                ).fetchone()
            if tp_row is not None and str(tp_row["accounting_basis"] or "").strip():
                positions_policy["accounting_basis"] = str(tp_row["accounting_basis"]).strip().lower()
                positions_policy["accounting_basis_source"] = "workspace `tax_profile`"
            elif ext_meta_map.get("accounting_basis", "").strip():
                positions_policy["accounting_basis"] = ext_meta_map["accounting_basis"].strip().lower()
                positions_policy["accounting_basis_source"] = "workspace `ext_meta`"

            positions_policy["de_minimis_flagged_count"] = int(
                con.execute(
                    """
                    SELECT COUNT(*)
                    FROM txn_review tr
                    JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                    WHERE tr.de_minimis_flag = 1
                      AND bt.txn_date >= ?
                      AND bt.txn_date <= ?
                    """,
                    (start_date, end_date),
                ).fetchone()[0]
            )

            timing_cols = has_recon_timing_columns(con)
            timing_select = (
                ", rs.deposits_in_transit_cents, rs.outstanding_checks_cents, rs.timing_items_json"
                if timing_cols
                else ", 0 AS deposits_in_transit_cents, 0 AS outstanding_checks_cents, '[]' AS timing_items_json"
            )
            recon_rows = con.execute(
                f"""
                SELECT rs.id, rs.bank_account_id, ba.account_code, ba.institution, ba.last4, ba.kind,
                       rs.batch_id, rs.period_start, rs.period_end,
                       rs.opening_cents, rs.closing_cents, rs.gl_closing_cents, rs.variance_cents,
                       rs.status, rs.head_hash, rs.reconciled_by, rs.note, rs.reconciled_at{timing_select}
                FROM recon_statements rs
                JOIN bank_accounts ba ON ba.id = rs.bank_account_id
                WHERE rs.period_end >= ?
                  AND rs.period_start <= ?
                ORDER BY ba.account_code ASC, rs.period_start ASC, rs.id ASC
                """,
                (start_date, end_date),
            ).fetchall()
            recon_list: List[Dict[str, Any]] = []
            for r in recon_rows:
                rd = dict(r)
                dit_c = int(rd.get("deposits_in_transit_cents") or 0)
                oc_c = int(rd.get("outstanding_checks_cents") or 0)
                rd["deposits_in_transit_cents"] = dit_c
                rd["outstanding_checks_cents"] = oc_c
                rd["adjusted_bank_closing_cents"] = adjusted_statement_closing_cents(
                    str(rd.get("kind") or ""),
                    int(rd["closing_cents"]),
                    dit_c,
                    oc_c,
                )
                recon_list.append(rd)
            recon_payload["reconciliations"] = recon_list

            batch_rows = con.execute(
                """
                SELECT ib.id, ib.bank_account_id, ba.account_code, ib.source_document_id,
                       ib.period_start, ib.period_end, ib.opening_cents, ib.closing_cents,
                       ib.computed_closing_cents, ib.variance_cents, ib.reconciled_tie_out,
                       ib.continuity_status, ib.continuity_note, ib.row_count, ib.created_at
                FROM import_batches ib
                JOIN bank_accounts ba ON ba.id = ib.bank_account_id
                WHERE ib.period_end >= ?
                  AND ib.period_start <= ?
                ORDER BY ba.account_code ASC, ib.period_start ASC, ib.id ASC
                """,
                (start_date, end_date),
            ).fetchall()
            recon_payload["import_batches"] = [dict(r) for r in batch_rows]

        # Collect attached receipts scoped to [start_date, end_date]
        receipt_index_rows: List[Dict[str, Any]] = []
        receipt_zip_entries: Dict[str, bytes] = {}

        def _safe_zip_receipt_name(raw_filename: Any, doc_id: int) -> str:
            leaf = Path(str(raw_filename or "").replace("\\", "/")).name
            cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", leaf).strip("._")
            return cleaned or f"receipt_{doc_id}"

        if smb:
            seen_doc_ids: set[int] = set()
            el_rows = con.execute(
                """
                SELECT el.id AS link_id, el.entry_id, el.bank_txn_id, el.source_document_id,
                       sd.sha256, sd.filename, sd.mime_type, sd.byte_size, sd.rel_path,
                       je.entry_date
                FROM entry_links el
                JOIN source_documents sd ON sd.id = el.source_document_id
                JOIN journal_entries je ON je.id = el.entry_id
                WHERE el.link_type = 'receipt'
                  AND je.entry_date >= ?
                  AND je.entry_date <= ?
                ORDER BY el.source_document_id ASC, el.id ASC
                """,
                (start_date, end_date),
            ).fetchall()
            for r in el_rows:
                doc_id = int(r["source_document_id"])
                safe_name = _safe_zip_receipt_name(r["filename"], doc_id)
                arc_name = f"receipts/{doc_id:04d}_{safe_name}"
                receipt_index_rows.append(
                    {
                        "archive_path": arc_name,
                        "source_document_id": doc_id,
                        "sha256": r["sha256"],
                        "filename": r["filename"],
                        "mime_type": r["mime_type"],
                        "byte_size": int(r["byte_size"]),
                        "entry_id": int(r["entry_id"]),
                        "bank_txn_id": int(r["bank_txn_id"]) if r["bank_txn_id"] is not None else None,
                        "entry_date": r["entry_date"],
                        "source": "entry_links",
                    }
                )
                if doc_id not in seen_doc_ids:
                    src_file = (paths.documents_dir / str(r["rel_path"])).resolve()
                    if src_file.is_file():
                        src_file.relative_to(paths.documents_dir.resolve())
                        receipt_zip_entries[arc_name] = src_file.read_bytes()
                        seen_doc_ids.add(doc_id)

            if has_receipt_attachments_table(con):
                ra_rows = con.execute(
                    """
                    SELECT ra.id AS receipt_id, ra.source_document_id, ra.bank_txn_id, ra.entry_id,
                           ra.receipt_date, ra.amount_cents, ra.vendor_hint, ra.note,
                           sd.sha256, sd.filename, sd.mime_type, sd.byte_size, sd.rel_path,
                           COALESCE(je.entry_date, bt.txn_date, ra.receipt_date, '') AS eff_date
                    FROM receipt_attachments ra
                    JOIN source_documents sd ON sd.id = ra.source_document_id
                    LEFT JOIN journal_entries je ON je.id = ra.entry_id
                    LEFT JOIN bank_txns bt ON bt.id = ra.bank_txn_id
                    WHERE (ra.bank_txn_id IS NOT NULL OR ra.entry_id IS NOT NULL)
                      AND (
                          COALESCE(je.entry_date, bt.txn_date, ra.receipt_date, '') = ''
                          OR (
                              COALESCE(je.entry_date, bt.txn_date, ra.receipt_date, '') >= ?
                              AND COALESCE(je.entry_date, bt.txn_date, ra.receipt_date, '') <= ?
                          )
                      )
                    ORDER BY ra.source_document_id ASC, ra.id ASC
                    """,
                    (start_date, end_date),
                ).fetchall()
                for r in ra_rows:
                    doc_id = int(r["source_document_id"])
                    if doc_id in seen_doc_ids:
                        continue
                    safe_name = _safe_zip_receipt_name(r["filename"], doc_id)
                    arc_name = f"receipts/{doc_id:04d}_{safe_name}"
                    src_file = (paths.documents_dir / str(r["rel_path"])).resolve()
                    if src_file.is_file():
                        src_file.relative_to(paths.documents_dir.resolve())
                        receipt_zip_entries[arc_name] = src_file.read_bytes()
                        seen_doc_ids.add(doc_id)
                        receipt_index_rows.append(
                            {
                                "archive_path": arc_name,
                                "source_document_id": doc_id,
                                "sha256": r["sha256"],
                                "filename": r["filename"],
                                "mime_type": r["mime_type"],
                                "byte_size": int(r["byte_size"]),
                                "entry_id": int(r["entry_id"]) if r["entry_id"] is not None else None,
                                "bank_txn_id": int(r["bank_txn_id"]) if r["bank_txn_id"] is not None else None,
                                "receipt_date": r["receipt_date"],
                                "amount_cents": r["amount_cents"],
                                "vendor_hint": r["vendor_hint"],
                                "note": r["note"],
                                "source": "receipt_attachments",
                            }
                        )
    finally:
        con.close()

    lead_md_name, lead_csv_name = _lead_sheet_filenames(ws_tpl)
    from .xlsx_export import render_workpapers_xlsx_bytes

    workpapers_xlsx = render_workpapers_xlsx_bytes(
        ws=ws,
        tax_year=yr,
        chain=chain,
        readiness_verdict=readiness_verdict,
        readiness_reasons=readiness_reasons,
        lead=lead,
        pnl=pnl,
        bs=bs,
        cf=cf,
        ws_1099=ws_1099,
        reconciliations=recon_payload["reconciliations"],
        gl_lines=gl_lines,
    )
    workpaper_files: List[Tuple[str, bytes]] = [
        (
            "00_COVER_AND_INTEGRITY.md",
            _render_cover_md(
                ws,
                yr,
                chain,
                active_lock,
                blockers,
                lead,
                bs,
                ws_1099,
                readiness_verdict=readiness_verdict,
                readiness_reasons=readiness_reasons,
            ).encode("utf-8"),
        ),
        (lead_md_name, _render_entity_lead_sheet_md(lead).encode("utf-8")),
        (lead_csv_name, _render_entity_lead_sheet_csv(lead).encode("utf-8")),
        ("02_PROFIT_AND_LOSS.md", _render_pnl_md(pnl).encode("utf-8")),
        ("03_BALANCE_SHEET.md", _render_balance_sheet_md(bs).encode("utf-8")),
        ("03b_CASH_FLOW_DIRECT.md", _render_cash_flow_md(cf).encode("utf-8")),
        ("04_TRIAL_BALANCE.md", tb_md.encode("utf-8")),
        ("05_GENERAL_LEDGER.csv", gl_csv.encode("utf-8")),
        (
            "06_RECONCILIATIONS.json",
            (json.dumps(recon_payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        ),
        ("07_1099_NEC_WORKSHEET.csv", _render_1099_csv(ws_1099).encode("utf-8")),
        ("08_OPEN_CLIENT_QUESTIONS.md", ask_client_md.encode("utf-8")),
        ("09_LEDGER.beancount", beancount_txt.encode("utf-8")),
        ("10_WORKPAPERS.xlsx", workpapers_xlsx),
        (
            "POSITIONS.md",
            _render_positions_md(
                ws,
                yr,
                chain,
                active_lock,
                blockers,
                lead,
                bs,
                ws_1099,
                recon_payload=recon_payload,
                policy=positions_policy,
                readiness_verdict=readiness_verdict,
                readiness_reasons=readiness_reasons,
            ).encode("utf-8"),
        ),
    ]
    if include_qb_export:
        from .qb_export import export_qbd_iif, export_qbo_journal_csv

        qbd_iif = export_qbd_iif(
            paths.slug,
            start_date=start_date,
            end_date=end_date,
            data_dir=data_dir,
        )
        qbo_csv = export_qbo_journal_csv(
            paths.slug,
            start_date=start_date,
            end_date=end_date,
            data_dir=data_dir,
        )
        workpaper_files.append(("11_QUICKBOOKS_DESKTOP.iif", qbd_iif.encode("utf-8")))
        workpaper_files.append(("12_QBO_JOURNAL_BATCH.csv", qbo_csv.encode("utf-8")))
    if receipt_zip_entries:
        workpaper_files.append(
            (
                "receipts/INDEX.json",
                (
                    json.dumps(
                        {
                            "slug": paths.slug,
                            "tax_year": yr,
                            "receipt_count": len(receipt_zip_entries),
                            "receipts": receipt_index_rows,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n"
                ).encode("utf-8"),
            )
        )
        for arc_name, raw_rcpt in sorted(receipt_zip_entries.items()):
            workpaper_files.append((arc_name, raw_rcpt))
    workpaper_files.sort(key=lambda item: item[0])

    manifest_files = [
        {
            "filename": fname,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "byte_size": len(raw),
        }
        for fname, raw in workpaper_files
    ]

    manifest: Dict[str, Any] = {
        "slug": paths.slug,
        "tax_year": yr,
        "schema_version": chain.get("schema_version", 2),
        "smb_schema_version": smb_schema_version,
        "chain_mode": chain.get("mode", "sha256"),
        "chain_valid": bool(chain.get("valid")),
        "entries_verified": int(chain.get("entries_verified", 0)),
        "ledger_head_hash": str(chain.get("head_hash", "GENESIS")),
        "readiness_verdict": readiness_verdict,
        "readiness_reasons": readiness_reasons,
        "blockers": blockers,
        "files": manifest_files,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    dest_path = (
        Path(output_path)
        if output_path is not None
        else paths.exports_dir / f"{paths.slug}_ty{yr}_cpa_packet.zip"
    )
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    fixed_dt = (yr, 12, 31, 0, 0, 0)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(dir=dest_path.parent, suffix=".tmp", delete=False) as tf:
            tmp_path = Path(tf.name)
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname, raw in workpaper_files + [("MANIFEST.json", manifest_bytes)]:
                zi = zipfile.ZipInfo(filename=fname, date_time=fixed_dt)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o600 << 16
                zf.writestr(zi, raw)
        _chmod_0600(tmp_path)
        os.replace(tmp_path, dest_path)
        _chmod_0600(dest_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    zip_bytes = dest_path.read_bytes()
    return {
        "slug": paths.slug,
        "tax_year": yr,
        "output_path": str(dest_path),
        "packet_sha256": hashlib.sha256(zip_bytes).hexdigest(),
        "byte_size": len(zip_bytes),
        "file_count": len(workpaper_files) + 1,
        "chain_valid": bool(chain.get("valid")),
        "ledger_head_hash": str(chain.get("head_hash", "GENESIS")),
        "readiness_verdict": readiness_verdict,
        "readiness_reasons": readiness_reasons,
        "blockers": blockers,
        "manifest": manifest,
    }
