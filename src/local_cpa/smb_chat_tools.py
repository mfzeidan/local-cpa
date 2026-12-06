"""
Scoped Small-Model (4B–8B) SMB Ask Toolbelt & 1-Click Demo Client Seeder for LocalCPA v0.3+.

Design goals:
  - Compact read-only toolbelt (`SMB_ASK_TOOLS`): 8 focused tool schemas (<900 tokens total)
    so 4B–8B local models (Qwen3 4B/8B, Llama 3 8B, etc.) keep their context clean and
    call exact deterministic Python tools instead of doing mental math.
  - Strict server-side confinement: the active `slug` and `data_dir` are ALWAYS bound by
    the server; any model-supplied `slug` or `db_path` argument is stripped before dispatch.
  - Self-contained 1-click realistic demo client (`seed_demo_workspace`): creates
    "Apex Plumbing & Drain LLC" with 12-month Q1–Q4 Checking + Amex Card CSV statements
    ($0.00 exact tie-outs, continuous balances), posted core Schedule C / 1099-NEC / 1040-ES
    workpaper figures, finalized Q1 reconciliation, AND uncovered trade payees / guardrails /
    Ask-Client items ready on Tab 2 for immediate CPA & Local AI Classifier exploration.
"""
from __future__ import annotations

import csv
import datetime
import io
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ledger import _safe_rollback, _utc_now_iso, from_cents
from .primitives import fmt_money
from .rag import search_index
from .reconcile import finalize_reconciliation, list_reconciliations
from .reports import (
    balance_sheet,
    cash_flow_direct,
    entity_lead_sheet,
    estimate_1040_es_safe_harbor,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from .review import (
    approve_transactions,
    flag_ask_client,
    get_review_queue,
    mark_owner_draw,
    mark_transfer,
    post_ready_transactions,
    split_transaction,
    upsert_vendor,
)
from .schema_smb import ensure_smb_schema
from .smb_intake import import_bank_csv, pair_transfers
from .tax_1099 import compute_1099_nec_worksheet
from .workspaces import (
    _books_root_for,
    _firm_db_for,
    add_bank_account,
    create_workspace,
    get_workspace,
    open_firm_db,
    open_workspace_ledger,
    resolve_workspace_paths,
    validate_workspace_slug,
)

# 8 compact read-only OpenAI function-calling tool schemas (<900 tokens total).
# Note: `slug` and `db_path` are NEVER exposed to the LLM; they are injected server-side.
SMB_ASK_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "smb_schedule_c_lead_sheet",
            "description": "Get the workspace's Tax-Line Lead Sheet (Schedule C, Form 1120-S, Form 1065, or Schedule E), net tax income, M-1 book-to-tax bridge (50% meals IRC § 274(n)), and equity memo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tax_year": {"type": "integer", "description": "Tax year (e.g. 2026)"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smb_profit_and_loss",
            "description": "Get Book vs. Tax Profit & Loss statement for a date range.",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "description": "Start YYYY-MM-DD"},
                    "end_date": {"type": "string", "description": "End YYYY-MM-DD"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smb_balance_sheet",
            "description": "Get virtual-close Balance Sheet (Assets = Liabilities + Equity) as of a date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "as_of": {"type": "string", "description": "As-of YYYY-MM-DD"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smb_cash_flow_direct",
            "description": "Get ASC 230 Direct-Method Cash Flow Statement (Operating, Investing, Financing, Opening/Ending Cash tie-out).",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "description": "Start YYYY-MM-DD"},
                    "end_date": {"type": "string", "description": "End YYYY-MM-DD"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smb_1099_nec_worksheet",
            "description": "Get Form 1099-NEC prep worksheet: statutory threshold ($2,000 TY2026 OBBBA / $600 TY2025), reportable vendors, card/1099-K exclusions, W-9 chase list, and unmapped payees.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tax_year": {"type": "integer", "description": "Tax year (e.g. 2026)"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smb_1040_es_safe_harbor",
            "description": "Get Form 1040-ES estimated tax safe-harbor worksheet (SE tax, § 199A QBI, 90% current-year vs 100%/110% prior-year IRC § 6654, quarterly payment, remaining due).",
            "parameters": {
                "type": "object",
                "properties": {
                    "tax_year": {"type": "integer", "description": "Tax year (e.g. 2026)"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smb_review_and_exceptions",
            "description": "Get review queue counts, top needs_review / ask_client payee groups (guardrails, $2,500 de minimis flags), and bank reconciliation status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Optional status filter: needs_review, ask_client, ready, posted, or all",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rag_search",
            "description": "Search local public-domain IRS, FASB, GASB, and OMB Single Audit standards index.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Standards or tax rule search query"},
                    "domain": {
                        "type": "string",
                        "description": "Optional domain: all, tax, fasb, gasb, audit",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
]

SMB_ASK_TOOL_NAMES = frozenset(t["function"]["name"] for t in SMB_ASK_TOOLS)

SMB_SMALL_MODEL_SYSTEM_PROMPT = (
    "You are LocalCPA, a private offline Small Business CPA assistant operating in READ-ONLY mode.\n"
    "Rules:\n"
    "1. ZERO mental math. ALWAYS call the relevant tool (`smb_schedule_c_lead_sheet`, `smb_profit_and_loss`, "
    "`smb_balance_sheet`, `smb_cash_flow_direct`, `smb_1099_nec_worksheet`, `smb_1040_es_safe_harbor`, `smb_review_and_exceptions`, "
    "or `rag_search`) before answering any question about balances, cash flow, profit, vendors, 1099s, estimated taxes, or open items.\n"
    "2. Report ONLY exact dollar amounts, counts, vendor names, and statutory rules returned by the tool "
    "(such as IRC § 274(n) 50% meals add-back, OBBBA $2,000 TY2026 1099-NEC threshold, IRC § 6050W 1099-K card exclusion, "
    "IRC § 6045(f) legal/medical override, and IRC § 6654 1040-ES safe harbor). NEVER fabricate numbers.\n"
    "3. Tools are already bound to the active client workspace; never ask for or guess file paths or slugs.\n"
    "4. Keep answers concise, bulleted, and clearly distinguish planning/write-up workpapers from filed tax returns."
)


def _fmt_cents(cents: int) -> str:
    return fmt_money(Decimal(int(cents)) / Decimal("100"))


def _coerce_tax_year(raw: Any, default_year: int) -> int:
    if raw is None or raw == "":
        return default_year
    if isinstance(raw, bool):
        raise ValueError("tax_year must be an integer")
    if isinstance(raw, int):
        yr = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        yr = int(raw.strip())
    else:
        raise ValueError(f"Invalid tax_year: {raw!r}")
    if not (2000 <= yr <= 2100):
        raise ValueError(f"tax_year out of range: {yr}")
    return yr


def _compact_schedule_c(raw: Dict[str, Any]) -> Dict[str, Any]:
    def _compact_lines(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        for ln in items:
            if ln.get("book_cents", 0) == 0 and ln.get("tax_cents", 0) == 0:
                continue
            out.append(
                {
                    "line": ln["form_line"],
                    "label": ln["label"],
                    "book": ln["book_formatted"],
                    "disallowed": ln["disallowed_formatted"],
                    "tax": ln["tax_formatted"],
                }
            )
        return out

    part_v = [
        {
            "account_code": a["account_code"],
            "account_name": a["account_name"],
            "book": a["book_formatted"],
            "disallowed": a["disallowed_formatted"],
            "tax": a["tax_formatted"],
        }
        for a in (raw.get("part_v_other_expenses") or [])
    ]
    bridge = raw.get("book_to_tax_bridge") or {}
    eq = raw.get("owner_equity_memo") or {}

    return {
        "slug": raw.get("slug"),
        "display_name": raw.get("display_name"),
        "tax_year": raw.get("tax_year"),
        "form": raw.get("form"),
        "part_i_income": _compact_lines(raw.get("part_i_income") or []),
        "part_iii_cogs": _compact_lines(raw.get("part_iii_cogs") or []),
        "line_1_gross_receipts": raw.get("line_1_gross_receipts_formatted"),
        "line_4_cogs": raw.get("line_4_cogs_formatted"),
        "line_7_gross_income": raw.get("line_7_gross_income_formatted"),
        "part_ii_expenses": _compact_lines(raw.get("part_ii_expenses") or []),
        "part_v_other_expenses": part_v,
        "line_27a_other_expenses": raw.get("line_27a_other_expenses_formatted"),
        "line_28_total_expenses": raw.get("line_28_total_expenses_formatted"),
        "line_31_net_profit": raw.get("line_31_tentative_profit_formatted"),
        "line_31_net_profit_cents": raw.get("line_31_tentative_profit_cents"),
        "book_to_tax_m1_bridge": {
            "book_net_income": bridge.get("book_net_income_formatted"),
            "meals_50pct_disallowed": bridge.get("meals_50pct_disallowed_formatted"),
            "nondeductible_penalties": bridge.get("nondeductible_penalties_formatted"),
            "other_disallowed": bridge.get("other_disallowed_formatted"),
            "total_addbacks": bridge.get("total_addbacks_formatted"),
            "line_31_net_profit": bridge.get("line_31_tentative_profit_formatted"),
            "reconciles": bridge.get("reconciles"),
            "authorities": bridge.get("authorities"),
        },
        "owner_equity_memo": {
            "owner_contributions": eq.get("owner_contributions_formatted"),
            "owner_draws": eq.get("owner_draws_formatted"),
            "owner_est_taxes_paid": eq.get("owner_est_taxes_paid_formatted"),
            "note": eq.get("note"),
        },
    }


def _compact_entity_lead_sheet(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Return a compact, exact-dollar summary for any entity lead sheet template."""
    tpl = str(raw.get("template") or "schedule-c-cash").strip().lower()
    if tpl in ("", "schedule-c-cash"):
        return _compact_schedule_c(raw)

    def _compact_lines(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        for ln in items:
            if ln.get("book_cents", 0) == 0 and ln.get("tax_cents", 0) == 0:
                continue
            out.append(
                {
                    "line": ln.get("form_line"),
                    "label": ln.get("label"),
                    "book": ln.get("book_formatted"),
                    "disallowed": ln.get("disallowed_formatted"),
                    "tax": ln.get("tax_formatted"),
                }
            )
        return out

    bridge = raw.get("book_to_tax_bridge") or {}
    compact_bridge = {
        "book_net_income": bridge.get("book_net_income_formatted"),
        "meals_50pct_disallowed": bridge.get("meals_50pct_disallowed_formatted"),
        "nondeductible_penalties": bridge.get("nondeductible_penalties_formatted"),
        "other_disallowed": bridge.get("other_disallowed_formatted"),
        "total_addbacks": bridge.get("total_addbacks_formatted"),
        "tax_net_income": raw.get("tax_net_income_formatted"),
        "reconciles": bridge.get("reconciles"),
        "authorities": bridge.get("authorities"),
    }

    if tpl == "s-corp-1120s":
        eq = raw.get("shareholder_equity_memo") or {}
        return {
            "slug": raw.get("slug"),
            "display_name": raw.get("display_name"),
            "tax_year": raw.get("tax_year"),
            "template": tpl,
            "form": raw.get("form"),
            "lines": _compact_lines(raw.get("lines") or []),
            "line_1a_gross_receipts": raw.get("line_1a_gross_receipts_formatted"),
            "line_2_cogs": raw.get("line_2_cogs_formatted"),
            "line_6_total_income": raw.get("line_6_total_income_formatted"),
            "line_7_officer_comp": raw.get("line_7_officer_comp_formatted"),
            "line_20_total_deductions": raw.get("line_20_total_deductions_formatted"),
            "line_21_ordinary_income": raw.get("line_21_ordinary_income_formatted"),
            "line_21_ordinary_income_cents": raw.get("line_21_ordinary_income_cents"),
            "book_to_tax_m1_bridge": compact_bridge,
            "shareholder_equity_memo": {
                "aaa_retained_earnings": eq.get("aaa_retained_earnings_formatted"),
                "shareholder_distributions": eq.get("shareholder_distributions_formatted"),
                "shareholder_contributions": eq.get("shareholder_contributions_formatted"),
                "officer_compensation": eq.get("officer_compensation_formatted"),
                "reasonable_compensation_review_flag": eq.get("reasonable_compensation_review_flag"),
                "note": eq.get("note"),
            },
        }

    if tpl == "partnership-1065":
        eq = raw.get("partner_capital_memo") or {}
        return {
            "slug": raw.get("slug"),
            "display_name": raw.get("display_name"),
            "tax_year": raw.get("tax_year"),
            "template": tpl,
            "form": raw.get("form"),
            "lines": _compact_lines(raw.get("lines") or []),
            "line_1a_gross_receipts": raw.get("line_1a_gross_receipts_formatted"),
            "line_2_cogs": raw.get("line_2_cogs_formatted"),
            "line_8_total_income": raw.get("line_8_total_income_formatted"),
            "line_10_guaranteed_payments": raw.get("line_10_guaranteed_payments_formatted"),
            "line_21_total_deductions": raw.get("line_21_total_deductions_formatted"),
            "line_22_ordinary_income": raw.get("line_22_ordinary_income_formatted"),
            "line_22_ordinary_income_cents": raw.get("line_22_ordinary_income_cents"),
            "book_to_tax_m1_bridge": compact_bridge,
            "partner_capital_memo": {
                "partner_contributions": eq.get("partner_contributions_formatted"),
                "partner_distributions": eq.get("partner_distributions_formatted"),
                "partner_tax_distributions": eq.get("partner_tax_distributions_formatted"),
                "guaranteed_payments": eq.get("guaranteed_payments_formatted"),
                "note": eq.get("note"),
            },
        }

    # schedule-e-rental
    eq = raw.get("owner_equity_memo") or {}
    props = [
        {
            "fund_code": p.get("fund_code"),
            "property_name": p.get("property_name"),
            "rents_received": p.get("line_3_rents_received_formatted"),
            "total_expenses": p.get("line_20_total_expenses_formatted"),
            "net_rental_income": p.get("line_21_net_rental_income_formatted"),
            "lines": _compact_lines(p.get("lines") or []),
        }
        for p in (raw.get("properties") or [])
    ]
    return {
        "slug": raw.get("slug"),
        "display_name": raw.get("display_name"),
        "tax_year": raw.get("tax_year"),
        "template": tpl,
        "form": raw.get("form"),
        "properties": props,
        "line_3_rents_received": raw.get("line_3_rents_received_formatted"),
        "line_4_royalties_received": raw.get("line_4_royalties_received_formatted"),
        "total_income": raw.get("total_income_formatted"),
        "line_18_depreciation": raw.get("line_18_depreciation_formatted"),
        "line_20_total_expenses": raw.get("line_20_total_expenses_formatted"),
        "line_21_net_rental_income": raw.get("line_21_net_rental_income_formatted"),
        "line_21_net_rental_income_cents": raw.get("line_21_net_rental_income_cents"),
        "book_to_tax_m1_bridge": compact_bridge,
        "owner_equity_memo": {
            "owner_contributions": eq.get("owner_contributions_formatted"),
            "owner_draws": eq.get("owner_draws_formatted"),
            "note": eq.get("note"),
        },
    }


def _compact_pnl(raw: Dict[str, Any]) -> Dict[str, Any]:
    def _sec(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "code": a["account_code"],
                "name": a["account_name"],
                "book": a["book_formatted"],
                "disallowed": a["disallowed_formatted"],
                "tax": a["tax_deductible_formatted"],
            }
            for a in items
        ]

    return {
        "slug": raw.get("slug"),
        "start_date": raw.get("start_date"),
        "end_date": raw.get("end_date"),
        "income": _sec(raw.get("income") or []),
        "cogs": _sec(raw.get("cogs") or []),
        "operating_expenses": _sec(raw.get("operating_expenses") or []),
        "nondeductible_expenses": _sec(raw.get("nondeductible_expenses") or []),
        "total_income": raw.get("total_income_formatted"),
        "total_cogs": raw.get("total_cogs_formatted"),
        "gross_profit": raw.get("gross_profit_formatted"),
        "total_expenses_book": raw.get("total_expenses_formatted"),
        "total_expenses_tax": raw.get("tax_total_expenses_formatted"),
        "book_net_income": raw.get("book_net_income_formatted"),
        "non_deductible_addback": raw.get("non_deductible_addback_formatted"),
        "tax_net_profit": raw.get("tax_net_profit_formatted"),
    }


def _compact_balance_sheet(raw: Dict[str, Any]) -> Dict[str, Any]:
    def _rows(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {"code": a["account_code"], "name": a["account_name"], "balance": a["balance_formatted"]}
            for a in items
        ]

    return {
        "slug": raw.get("slug"),
        "as_of": raw.get("as_of"),
        "fiscal_year_start": raw.get("fiscal_year_start"),
        "balanced": raw.get("balanced"),
        "assets": _rows(raw.get("assets") or []),
        "total_assets": raw.get("total_assets_formatted"),
        "liabilities": _rows(raw.get("liabilities") or []),
        "total_liabilities": raw.get("total_liabilities_formatted"),
        "posted_equity": _rows(raw.get("posted_equity") or []),
        "prior_years_retained_earnings": raw.get("prior_years_retained_earnings_formatted"),
        "current_year_net_income": raw.get("current_year_net_income_formatted"),
        "total_equity": raw.get("total_equity_formatted"),
        "total_liabilities_and_equity": raw.get("total_liabilities_and_equity_formatted"),
    }


def _compact_1099_nec(raw: Dict[str, Any]) -> Dict[str, Any]:
    vendors = raw.get("vendors") or []
    reportable = [
        {
            "vendor_name": v["vendor_name"],
            "tax_classification": v["tax_classification"],
            "is_legal_or_medical": v["is_legal_or_medical"],
            "w9_status": v["w9_status"],
            "reportable_amount": v["reportable_rail_formatted"],
            "excluded_card_tpso": v["excluded_card_or_tpso_formatted"],
            "note": v["exempt_reason"] or "Reportable on Form 1099-NEC",
        }
        for v in vendors
        if v.get("requires_1099_nec")
    ]
    excluded_card = [
        {
            "vendor_name": v["vendor_name"],
            "tax_classification": v["tax_classification"],
            "excluded_card_tpso": v["excluded_card_or_tpso_formatted"],
            "reportable_amount": v["reportable_rail_formatted"],
            "rule": "Excluded from 1099-NEC because paid via credit card / TPSO (IRC § 6050W Form 1099-K rail).",
        }
        for v in vendors
        if int(v.get("excluded_card_or_tpso_cents") or 0) > 0
    ]
    w9_chase = [
        {
            "vendor_name": w["vendor_name"],
            "priority": w["priority"],
            "w9_status": w["w9_status"],
            "reportable_amount": w["reportable_rail_formatted"],
            "reason": w["reason"],
        }
        for w in (raw.get("w9_chase_list") or [])
    ]
    unmapped = [
        {
            "payee": u["payee"],
            "reportable_amount": u["reportable_rail_formatted"],
            "exceeds_threshold": u["exceeds_threshold"],
            "note": u["note"],
        }
        for u in (raw.get("unmapped_payees") or [])
    ]

    summary = raw.get("summary") or {}
    return {
        "notice": raw.get("notice"),
        "slug": raw.get("slug"),
        "tax_year": raw.get("tax_year"),
        "threshold": raw.get("threshold_formatted"),
        "threshold_cents": raw.get("threshold_cents"),
        "authority": raw.get("authority"),
        "k_1099_authority": raw.get("k_1099_authority"),
        "summary": {
            "total_vendors_paid": summary.get("total_vendors_paid", 0),
            "requires_1099_nec_count": summary.get("requires_1099_nec_count", 0),
            "w9_chase_count": summary.get("w9_chase_count", 0),
            "unmapped_payees_count": summary.get("unmapped_payees_count", 0),
            "total_reportable_rail": summary.get("total_reportable_rail_formatted", "$0.00"),
            "total_excluded_card_tpso": summary.get("total_excluded_card_or_tpso_formatted", "$0.00"),
        },
        "reportable_vendors": reportable,
        "excluded_card_tpso_vendors": excluded_card,
        "w9_chase_list": w9_chase,
        "unmapped_payees": unmapped,
    }


def _compact_1040_es(raw: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "banner": raw.get("banner"),
        "slug": raw.get("slug"),
        "tax_year": raw.get("tax_year"),
        "entity_type": raw.get("entity_type"),
        "tax_form": raw.get("tax_form"),
        "filing_status": raw.get("filing_status"),
        "authority": raw.get("authority"),
        "ytd_schedule_c_profit": raw.get("ytd_schedule_c_profit_formatted"),
        "projected_schedule_c_profit": raw.get("projected_schedule_c_profit_formatted"),
        "se_tax": raw.get("se_tax_formatted"),
        "deductible_half_se": raw.get("deductible_half_se_formatted"),
        "qbi_deduction_199a": raw.get("qbi_deduction_formatted"),
        "ordinary_income_tax": raw.get("ordinary_income_tax_formatted"),
        "projected_total_federal_tax": raw.get("projected_total_federal_tax_formatted"),
        "current_year_90pct_target": raw.get("current_year_90pct_target_formatted"),
        "prior_year_tax": raw.get("prior_year_tax_formatted"),
        "prior_year_agi": raw.get("prior_year_agi_formatted"),
        "prior_year_safe_harbor_pct": raw.get("prior_year_safe_harbor_pct"),
        "prior_year_safe_harbor": raw.get("prior_year_safe_harbor_formatted"),
        "binding_safe_harbor": raw.get("binding_safe_harbor"),
        "required_annual_payment": raw.get("required_annual_payment_formatted"),
        "quarterly_installment": raw.get("quarterly_installment_formatted"),
        "payments_made": raw.get("payments_made_formatted"),
        "remaining_due": raw.get("remaining_due_formatted"),
        "overpayment": raw.get("overpayment_formatted"),
        "advisories": raw.get("advisories") or [],
        "scope_limitations": raw.get("scope_limitations"),
    }


def _compact_review_and_exceptions(
    slug: str,
    status: Optional[str],
    *,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    sfilter = None if (not status or str(status).strip().lower() == "all") else str(status).strip().lower()
    queue = get_review_queue(slug, status_filter=sfilter, data_dir=data_dir)
    recons = list_reconciliations(slug, data_dir=data_dir)

    groups = queue.get("groups") or []
    needs_review_groups = [g for g in groups if g.get("status") == "needs_review"]
    ask_client_groups = [g for g in groups if g.get("status") == "ask_client"]

    # Sort needs_review by total_abs_cents descending and cap to top 15 for small-model context
    needs_review_groups.sort(key=lambda g: (-int(g.get("total_abs_cents") or 0), g.get("norm_payee", "")))
    top_needs_review = [
        {
            "payee": g["norm_payee"],
            "txn_count": g["txn_count"],
            "net_amount": _fmt_cents(g["net_cents"]),
            "suggestion_source": g.get("suggestion_source"),
            "suggested_account": g.get("suggested_account_code"),
            "de_minimis_flag": bool(g.get("has_de_minimis_flag")),
            "guardrail_flags": g.get("guardrail_flags") or [],
        }
        for g in needs_review_groups[:15]
    ]

    top_ask_client = []
    for g in ask_client_groups[:15]:
        questions = sorted(
            {t["client_question"] for t in (g.get("transactions") or []) if t.get("client_question")}
        )
        top_ask_client.append(
            {
                "payee": g["norm_payee"],
                "txn_count": g["txn_count"],
                "net_amount": _fmt_cents(g["net_cents"]),
                "questions": questions,
            }
        )

    recon_summary = [
        {
            "account_code": r["account_code"],
            "period": f"{r['period_start']} to {r['period_end']}",
            "closing": _fmt_cents(r["closing_cents"]),
            "variance": _fmt_cents(r["variance_cents"]),
            "status": r["status"],
        }
        for r in recons[:12]
    ]

    return {
        "slug": slug,
        "counts_by_status": queue.get("counts_by_status") or {},
        "total_matching_groups": queue.get("total_groups", 0),
        "top_needs_review_groups": top_needs_review,
        "ask_client_groups": top_ask_client,
        "reconciliations": {
            "total": len(recons),
            "finalized_count": sum(1 for r in recons if r.get("status") == "reconciled"),
            "draft_count": sum(1 for r in recons if r.get("status") != "reconciled"),
            "recent": recon_summary,
        },
    }


def dispatch_smb_ask_tool(
    name: str,
    args: Dict[str, Any],
    *,
    slug: str,
    data_dir: Optional[Path] = None,
    rag_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Execute one of the 8 read-only `SMB_ASK_TOOLS` strictly bound to `slug` and `data_dir`.
    Any model-supplied `slug` or `db_path` inside `args` is unconditionally ignored/stripped.
    """
    clean_slug = validate_workspace_slug(slug)
    if name not in SMB_ASK_TOOL_NAMES:
        return {
            "error": (
                f"Tool '{name}' is not permitted in read-only SMB Ask mode. "
                f"Allowed tools: {sorted(SMB_ASK_TOOL_NAMES)}"
            )
        }

    safe_args = dict(args) if isinstance(args, dict) else {}
    safe_args.pop("slug", None)
    safe_args.pop("db_path", None)

    ws = get_workspace(clean_slug, data_dir=data_dir)
    default_year = int(ws.get("tax_year") or 2026)

    if name == "smb_schedule_c_lead_sheet":
        ty = _coerce_tax_year(safe_args.get("tax_year"), default_year)
        raw = entity_lead_sheet(clean_slug, tax_year=ty, data_dir=data_dir)
        return _compact_entity_lead_sheet(raw)

    if name == "smb_profit_and_loss":
        sdate = str(safe_args.get("start_date") or f"{default_year}-01-01").strip()
        edate = str(safe_args.get("end_date") or f"{default_year}-12-31").strip()
        raw = profit_and_loss(clean_slug, start_date=sdate, end_date=edate, data_dir=data_dir)
        return _compact_pnl(raw)

    if name == "smb_balance_sheet":
        as_of = str(safe_args.get("as_of") or f"{default_year}-12-31").strip()
        raw = balance_sheet(clean_slug, as_of=as_of, data_dir=data_dir)
        return _compact_balance_sheet(raw)

    if name == "smb_cash_flow_direct":
        sdate = str(safe_args.get("start_date") or f"{default_year}-01-01").strip()
        edate = str(safe_args.get("end_date") or f"{default_year}-12-31").strip()
        raw = cash_flow_direct(clean_slug, start_date=sdate, end_date=edate, data_dir=data_dir)
        return {
            "standard": raw["standard"],
            "start_date": raw["start_date"],
            "end_date": raw["end_date"],
            "opening_cash": raw["opening_cash_formatted"],
            "net_cash_operating": raw["net_cash_operating_formatted"],
            "net_cash_investing": raw["net_cash_investing_formatted"],
            "net_cash_financing": raw["net_cash_financing_formatted"],
            "net_change_in_cash": raw["net_change_in_cash_formatted"],
            "ending_cash": raw["ending_cash_formatted"],
            "reconciles": raw["reconciles"],
            "variance": raw["variance_formatted"],
            "operating_items": [
                {"code": r["account_code"], "name": r["account_name"], "net": r["net_formatted"]}
                for r in raw["operating_activities"]
            ],
            "investing_items": [
                {"code": r["account_code"], "name": r["account_name"], "net": r["net_formatted"]}
                for r in raw["investing_activities"]
            ],
            "financing_items": [
                {"code": r["account_code"], "name": r["account_name"], "net": r["net_formatted"]}
                for r in raw["financing_activities"]
            ],
        }

    if name == "smb_1099_nec_worksheet":
        ty = _coerce_tax_year(safe_args.get("tax_year"), default_year)
        raw = compute_1099_nec_worksheet(clean_slug, tax_year=ty, data_dir=data_dir)
        return _compact_1099_nec(raw)

    if name == "smb_1040_es_safe_harbor":
        ty = _coerce_tax_year(safe_args.get("tax_year"), default_year)
        raw = estimate_1040_es_safe_harbor(clean_slug, tax_year=ty, data_dir=data_dir)
        return _compact_1040_es(raw)

    if name == "smb_review_and_exceptions":
        status = safe_args.get("status")
        return _compact_review_and_exceptions(clean_slug, status, data_dir=data_dir)

    if name == "rag_search":
        query = str(safe_args.get("query") or "").strip()
        if not query:
            return {"error": "query is required for rag_search."}
        domain = str(safe_args.get("domain") or "all").strip().lower() or "all"
        hits = search_index(query, db_path=rag_path, top_k=5, domain=domain)
        return {
            "query": query,
            "domain": domain,
            "count": len(hits),
            "hits": [
                {
                    "title": h.get("title"),
                    "domain": h.get("domain"),
                    "page": h.get("page"),
                    "citations": h.get("citations"),
                    "snippet": str(h.get("content") or "")[:600],
                }
                for h in hits
            ],
        }

    return {"error": f"Unhandled tool: {name}"}


# =============================================================================
# 1-Click Sample Shoebox Client Seeder ("Apex Plumbing & Drain LLC", TY2026)
# =============================================================================

_DEMO_TAX_YEAR = 2026
_DEMO_CHECKING_OPEN_CENTS = 1_850_000   # +$18,500.00 asset balance
_DEMO_CARD_OPEN_CENTS = 145_000         # $1,450.00 liability balance owed

# 8 unfamiliar local trade payees intentionally left in `needs_review` with
# `suggestion_source == 'none'` so clicking "Run Local AI Classifier" immediately
# showcases 4B–8B model classification alongside deterministic guardrails.
DEMO_UNCOVERED_TRADE_PAYEES: Tuple[str, ...] = (
    "METRO PIPE & SUPPLY",
    "VALLEY DIESEL REPAIR",
    "TRI-COUNTY PERMIT OFFICE",
    "CASCADE BACKFLOW TESTING",
    "RIVERBEND PROPANE CO",
    "NORTHSIDE TOOL SHARPENING",
    "EASTSIDE PENNYSAVER ADS",
    "HARBOR DRAIN JETTING SUPPLY",
)


def _cents_to_csv_str(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    a = abs(cents)
    return f"{sign}{a // 100}.{a % 100:02d}"


def _build_quarter_csv(rows: List[Tuple[str, str, int]], *, flip_sign: bool = False) -> bytes:
    """
    Render `(iso_date, raw_description, signed_cents)` rows into CSV bytes.
    If `flip_sign=True` (credit card `positive_outflow` CSV), writes `-signed_cents`
    so purchases appear positive and payments appear negative in the raw CSV.
    """
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Description", "Amount"])
    for iso_date, desc, signed_cents in rows:
        csv_cents = -signed_cents if flip_sign else signed_cents
        w.writerow([iso_date, desc, _cents_to_csv_str(csv_cents)])
    return buf.getvalue().encode("utf-8")


def _reset_workspace_if_requested(slug: str, overwrite: bool, data_dir: Optional[Path]) -> None:
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    books_root = _books_root_for(data_dir)
    # Re-verify confinement before any filesystem removal
    paths.root_dir.relative_to(books_root)

    exists_on_disk = paths.books_db.exists() or paths.root_dir.exists()
    fcon = open_firm_db(_firm_db_for(data_dir))
    try:
        reg = fcon.execute(
            "SELECT slug FROM workspaces_registry WHERE slug = ?",
            (paths.slug,),
        ).fetchone()
        exists_in_reg = reg is not None
    finally:
        fcon.close()

    if not exists_on_disk and not exists_in_reg:
        return
    if not overwrite:
        raise ValueError(
            f"Workspace '{paths.slug}' already exists. Pass overwrite=True to replace it."
        )

    # Safety guard: NEVER allow `seed_demo_workspace(overwrite=True)` to delete a real client vault!
    is_confirmed_demo = paths.slug == "apex-plumbing-demo"
    if not is_confirmed_demo and paths.books_db.is_file():
        con = open_workspace_ledger(paths.slug, data_dir=data_dir)
        try:
            row = con.execute(
                "SELECT value FROM ext_meta WHERE key = 'is_demo'"
            ).fetchone()
            is_confirmed_demo = bool(row and str(row[0]).strip() == "1")
        except Exception:
            is_confirmed_demo = False
        finally:
            con.close()

    if not is_confirmed_demo:
        raise ValueError(
            f"Safety guard: refusing to overwrite non-demo client workspace '{paths.slug}'. "
            "seed_demo overwrite is strictly restricted to 'apex-plumbing-demo' or demo-flagged workspaces."
        )

    if paths.root_dir.exists():
        shutil.rmtree(paths.root_dir)

    fcon = open_firm_db(_firm_db_for(data_dir))
    in_tx = False
    try:
        fcon.execute("BEGIN IMMEDIATE")
        in_tx = True
        fcon.execute("DELETE FROM workspaces_registry WHERE slug = ?", (paths.slug,))
        fcon.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(fcon, in_tx)
        raise
    finally:
        fcon.close()


def _quarter_date_bounds(year: int, q: int) -> Tuple[str, str]:
    start_m = (q - 1) * 3 + 1
    end_m = q * 3
    if end_m == 12:
        end_dt = datetime.date(year, 12, 31)
    else:
        end_dt = datetime.date(year, end_m + 1, 1) - datetime.timedelta(days=1)
    return f"{year}-{start_m:02d}-01", end_dt.isoformat()


def _generate_demo_quarter_rows() -> Tuple[
    Dict[int, List[Tuple[str, str, int]]],
    Dict[int, List[Tuple[str, str, int]]],
]:
    """
    Build deterministic Q1–Q4 Checking (1010) and Amex Plum Card (2110) rows for TY2026.
    Every tuple is `(iso_date, raw_description, signed_cents)` in universal cash-flow sign:
      signed_cents < 0 = outflow/purchase, signed_cents > 0 = inflow/payment.
    """
    chk_by_q: Dict[int, List[Tuple[str, str, int]]] = {1: [], 2: [], 3: [], 4: []}
    cc_by_q: Dict[int, List[Tuple[str, str, int]]] = {1: [], 2: [], 3: [], 4: []}

    for q in (1, 2, 3, 4):
        months = [(q - 1) * 3 + 1, (q - 1) * 3 + 2, (q - 1) * 3 + 3]
        q_card_charges_cents = 0

        def add_cc(m: int, d: int, desc: str, charge_cents: int) -> None:
            nonlocal q_card_charges_cents
            assert charge_cents > 0
            q_card_charges_cents += charge_cents
            cc_by_q[q].append((f"{_DEMO_TAX_YEAR}-{m:02d}-{d:02d}", desc, -charge_cents))

        for m in months:
            # --- Checking 1010 monthly core operations ---
            chk_by_q[q].append((f"{_DEMO_TAX_YEAR}-{m:02d}-01", "OAKWOOD INDUSTRIAL PARK RENT", -185_000))
            chk_by_q[q].append(
                (
                    f"{_DEMO_TAX_YEAR}-{m:02d}-04",
                    f"CUSTOMER CHECK DEPOSIT INV-26{m:02d}A",
                    610_000 + (m * 10_000),
                )
            )
            chk_by_q[q].append((f"{_DEMO_TAX_YEAR}-{m:02d}-05", "HARTFORD COMMERCIAL INS ACH", -42_500))
            chk_by_q[q].append(
                (
                    f"{_DEMO_TAX_YEAR}-{m:02d}-14",
                    f"PACIFIC GAS & ELECTRIC UTIL #{m:02d}",
                    -(24_000 + (m * 350)),
                )
            )
            chk_by_q[q].append(
                (
                    f"{_DEMO_TAX_YEAR}-{m:02d}-18",
                    f"COMMERCIAL SERVICE ACH INV-26{m:02d}B",
                    385_000 + (m * 5_000),
                )
            )

            # --- Credit Card 2110 monthly core operations ---
            add_cc(m, 3, "INTUIT QUICKBOOKS ONLINE", 8_900)
            add_cc(m, 8, f"SHELL OIL #{100 + m}", 14_500 + (m * 100))
            # 50% deductible business meals (IRC § 274(n)): $120/mo = $1,440/yr ($720 disallowed!)
            add_cc(m, 12, f"BISTRO HARBOR CLIENT LUNCH #{m:02d}", 12_000)
            add_cc(m, 16, f"HOME DEPOT #{4100 + m}", 36_000 + (m * 500))

        # Quarterly Stripe net deposit ($1,942.00 net = $2,000.00 gross sales - $58.00 fee)
        stripe_m = months[1]
        chk_by_q[q].append((f"{_DEMO_TAX_YEAR}-{stripe_m:02d}-12", f"STRIPE PAYOUT ST-2026Q{q}", 194_200))

        # Quarterly 1099-NEC reportable ACH/Zelle subcontractor ($600 x 4 = $2,400 >= $2,000 TY2026 OBBBA!)
        sub_m = months[1]
        chk_by_q[q].append(
            (f"{_DEMO_TAX_YEAR}-{sub_m:02d}-16", f"ZELLE CARLOS MENDEZ EXCAVATION #{q}", -60_000)
        )

        # Quarterly 1099-K excluded credit card subcontractor ($650 x 4 = $2,600, paid via Amex card!)
        add_cc(months[1], 10, f"SUMMIT TRENCHING SERVICES #{q}", 65_000)

        # Semi-annual legal & tax retainer to S-Corp with IRC § 6045(f) legal override ($1,250 x 2 = $2,500)
        if q in (2, 4):
            chk_by_q[q].append(
                (f"{_DEMO_TAX_YEAR}-{months[0]:02d}-20", f"BARKER TAX & LEGAL PC #{q}", -125_000)
            )

        # Q1 posted personal draw so Owner Equity Memo on Schedule C Lead Sheet is non-zero
        if q == 1:
            chk_by_q[q].append((f"{_DEMO_TAX_YEAR}-02-19", "WHOLE FOODS MARKET #1042", -18_500))

        # Q2 same-day repeat parking charges (within_batch_repeat / duplicate_ordinal=1 & 2, $0.00 tie-out!)
        if q == 2:
            add_cc(6, 15, "CITY PARKING METER", 1_500)
            add_cc(6, 15, "CITY PARKING METER", 1_500)

        # Q4 realistic open review queue items:
        #   - 8 unfamiliar local trade payees (uncovered: suggestion_source='none' for Local AI Classifier!)
        #   - $3,850 Ridgid Sewer Camera (IRC § 1.263(a)-1(f) $2,500 de minimis flag)
        #   - Commingled personal draws (WHOLE FOODS MARKET & NETFLIX.COM)
        #   - Unidentified CHECK 1088 flagged for Ask Client
        if q == 4:
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-10-09", "METRO PIPE & SUPPLY #401", -74_000))
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-11-09", "METRO PIPE & SUPPLY #409", -62_500))
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-10-14", "RIDGID SEWER CAMERA PRO #4421", -385_000))
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-10-21", "TRI-COUNTY PERMIT OFFICE #303", -22_500))
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-11-12", "HARBOR DRAIN JETTING SUPPLY #12", -41_000))
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-11-18", "WHOLE FOODS MARKET #1042", -16_450))
            chk_by_q[4].append((f"{_DEMO_TAX_YEAR}-11-22", "CHECK 1088", -47_500))

            add_cc(10, 7, "VALLEY DIESEL REPAIR #202", 36_500)
            add_cc(11, 7, "VALLEY DIESEL REPAIR #219", 28_400)
            add_cc(10, 11, "CASCADE BACKFLOW TESTING #114", 18_000)
            add_cc(10, 15, "RIVERBEND PROPANE CO #09", 9_550)
            add_cc(11, 17, "NORTHSIDE TOOL SHARPENING #07", 6_800)
            add_cc(11, 19, "NETFLIX.COM #01", 2_299)
            add_cc(12, 10, "EASTSIDE PENNYSAVER ADS #04", 24_000)

        # Quarterly Amex credit-card autopay transfer (paired equal-and-opposite within 1 day!)
        # For Q1–Q3, pay off full quarter charges; for Q4 pay off core charges only so realistic ending balance remains.
        pay_cents = q_card_charges_cents if q <= 3 else 250_000
        pay_m = months[2]
        chk_by_q[q].append((f"{_DEMO_TAX_YEAR}-{pay_m:02d}-25", f"AMEX EPAYMENT AUTOPAY Q{q}", -pay_cents))
        cc_by_q[q].append((f"{_DEMO_TAX_YEAR}-{pay_m:02d}-26", f"PAYMENT THANK YOU - AUTOPAY Q{q}", pay_cents))

    for q in (1, 2, 3, 4):
        chk_by_q[q].sort(key=lambda r: (r[0], r[1], r[2]))
        cc_by_q[q].sort(key=lambda r: (r[0], r[1], r[2]))

    return chk_by_q, cc_by_q


def seed_demo_workspace(
    *,
    slug: str = "apex-plumbing-demo",
    overwrite: bool = False,
    data_dir: Optional[Path] = None,
    auto_post_core: bool = True,
) -> Dict[str, Any]:
    """
    Create a self-contained 12-month Schedule C shoebox client workspace (`Apex Plumbing & Drain LLC`)
    with:
      - Checking 1010 (+$18,500.00 opening) & Amex Plum Card 2110 ($1,450.00 opening owed)
      - TY2026 Single tax profile ($24,000 prior-year tax, $155,000 prior-year AGI -> 110% safe harbor)
        plus $6,000 Q1 federal estimated tax payment
      - 3 realistic 1099/W-9 vendors (Carlos Mendez Excavation missing W-9, Summit Trenching paid by card,
        Barker Tax & Legal PC S-Corp with IRC § 6045(f) legal override)
      - 8 imported Q1–Q4 statement CSV batches with exact $0.00 tie-outs and continuous quarter balances
      - When `auto_post_core=True`: approves & posts core revenue/expenses/1099 vendors/meals/Q1-Q3
        transfers & Stripe gross-ups, finalizes Q1 Checking reconciliation, and leaves ~13 realistic
        Q4 items (8 uncovered trade payees with `suggestion_source='none'`, $3,850 sewer camera
        de_minimis flag, Q4 Stripe net deposit, personal draws, and 1 Ask-Client check) in the
        Tab 2 review queue!
    """
    clean_slug = validate_workspace_slug(slug)
    _reset_workspace_if_requested(clean_slug, overwrite=overwrite, data_dir=data_dir)

    ws = create_workspace(
        clean_slug,
        "Apex Plumbing & Drain LLC",
        template="schedule-c-cash",
        tax_year=_DEMO_TAX_YEAR,
        filing_status="single",
        industry="Residential and commercial plumbing, drain cleaning, and sewer repair",
        ein_last4="4821",
        data_dir=data_dir,
    )

    # Configure TY2026 tax profile ($24,000 prior tax, $155,000 prior AGI -> 110% safe harbor) + $6,000 Q1 payment
    now = _utc_now_iso()
    con = open_workspace_ledger(clean_slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        con.execute(
            "INSERT OR REPLACE INTO ext_meta(key, value) VALUES ('is_demo', '1')"
        )
        con.execute(
            """
            INSERT OR REPLACE INTO tax_profile(
                tax_year, entity_type, filing_status, accounting_basis,
                prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents,
                is_sstb, updated_at
            ) VALUES (?, 'schedule_c', 'single', 'cash', ?, ?, 0, 0, ?)
            """,
            (_DEMO_TAX_YEAR, 2_400_000, 15_500_000, now),
        )
        con.execute(
            """
            INSERT INTO est_tax_payments(
                tax_year, quarter, paid_date, amount_cents, jurisdiction, reference, created_at
            ) VALUES (?, 1, '2026-04-15', 600000, 'federal', 'EFTPS-Q1-2026', ?)
            """,
            (_DEMO_TAX_YEAR, now),
        )
        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    # Add 1010 Chase Business Checking & 2110 Amex Plum Business Card
    # Opening date 2025-12-31 establishes opening balances at start of business 2026-01-01
    # so Q1 statement reconciliations (2026-01-01..2026-03-31) tie with $0.00 opening & closing variance.
    chk_acct = add_bank_account(
        clean_slug,
        account_code="1010",
        account_name="Chase Business Checking",
        institution="Chase",
        last4="4821",
        kind="checking",
        sign_convention="positive_inflow",
        opening_balance_cents=_DEMO_CHECKING_OPEN_CENTS,
        opening_date="2025-12-31",
        data_dir=data_dir,
    )
    cc_acct = add_bank_account(
        clean_slug,
        account_code="2110",
        account_name="Amex Plum Business Card",
        institution="American Express",
        last4="3009",
        kind="credit_card",
        sign_convention="positive_outflow",
        opening_balance_cents=_DEMO_CARD_OPEN_CENTS,
        opening_date="2025-12-31",
        data_dir=data_dir,
    )

    # Upsert realistic 1099 / W-9 vendors
    v_carlos = upsert_vendor(
        clean_slug,
        name="Carlos Mendez Excavation",
        tax_classification="single_member_llc",
        w9_status="missing",
        is_legal_or_medical=False,
        default_account_code="6110",
        aliases=["CARLOS MENDEZ EXCAVATION", "ZELLE CARLOS MENDEZ EXCAVATION"],
        notes="Trenching & excavation subcontractor paid via Zelle/ACH; chase Form W-9 before filing 1099-NEC.",
        data_dir=data_dir,
    )
    v_summit = upsert_vendor(
        clean_slug,
        name="Summit Trenching Services",
        tax_classification="single_member_llc",
        w9_status="received",
        tin_last4="7741",
        is_legal_or_medical=False,
        default_account_code="6110",
        aliases=["SUMMIT TRENCHING SERVICES"],
        notes="Subcontractor paid strictly via Amex Business Card (Form 1099-K rail, IRC § 6050W).",
        data_dir=data_dir,
    )
    v_barker = upsert_vendor(
        clean_slug,
        name="Barker Tax & Legal PC",
        tax_classification="s_corp",
        w9_status="received",
        tin_last4="9032",
        is_legal_or_medical=True,
        default_account_code="6170",
        aliases=["BARKER TAX & LEGAL PC", "BARKER TAX & LEGAL"],
        notes="Legal & tax counsel (S-Corp, IRC § 6045(f) legal override makes payments 1099-NEC reportable).",
        data_dir=data_dir,
    )

    # Import Q1–Q4 statements via real `import_bank_csv` with exact integer-cent tie-outs
    chk_by_q, cc_by_q = _generate_demo_quarter_rows()
    batch_results: List[Dict[str, Any]] = []
    q1_chk_meta: Optional[Dict[str, Any]] = None

    chk_open = _DEMO_CHECKING_OPEN_CENTS
    cc_open = _DEMO_CARD_OPEN_CENTS

    for q in (1, 2, 3, 4):
        p_start, p_end = _quarter_date_bounds(_DEMO_TAX_YEAR, q)

        chk_rows = chk_by_q[q]
        chk_close = chk_open + sum(r[2] for r in chk_rows)
        chk_res = import_bank_csv(
            clean_slug,
            int(chk_acct["id"]),
            _build_quarter_csv(chk_rows, flip_sign=False),
            filename=f"chase_checking_2026_q{q}.csv",
            opening_balance_cents=chk_open,
            closing_balance_cents=chk_close,
            period_start=p_start,
            period_end=p_end,
            run_transfer_pairing=False,
            data_dir=data_dir,
        )
        batch_results.append(chk_res)
        if q == 1:
            q1_chk_meta = {
                "batch_id": chk_res["batch_id"],
                "period_start": p_start,
                "period_end": p_end,
                "opening_cents": chk_open,
                "closing_cents": chk_close,
            }
        chk_open = chk_close

        cc_rows = cc_by_q[q]
        # Credit card liability tie-out: closing = opening - sum(signed_cents)
        cc_close = cc_open - sum(r[2] for r in cc_rows)
        cc_res = import_bank_csv(
            clean_slug,
            int(cc_acct["id"]),
            _build_quarter_csv(cc_rows, flip_sign=True),
            filename=f"amex_plum_2026_q{q}.csv",
            opening_balance_cents=cc_open,
            closing_balance_cents=cc_close,
            period_start=p_start,
            period_end=p_end,
            run_transfer_pairing=False,
            data_dir=data_dir,
        )
        batch_results.append(cc_res)
        cc_open = cc_close

    # Pair equal-and-opposite Checking <-> Amex Card autopay transfers across all 4 quarters
    pair_res = pair_transfers(clean_slug, window_days=4, data_dir=data_dir)

    posted_summary: Dict[str, Any] = {"posted_entries": 0, "posted_txns": 0}
    recon_q1: Optional[Dict[str, Any]] = None

    if auto_post_core:
        queue = get_review_queue(clean_slug, data_dir=data_dir)
        all_txns: List[Dict[str, Any]] = []
        for grp in queue.get("groups") or []:
            all_txns.extend(grp.get("transactions") or [])

        # Map deterministic core payees -> (account_code, optional vendor_id)
        core_account_rules: Dict[str, Tuple[str, Optional[int]]] = {
            "OAKWOOD INDUSTRIAL PARK RENT": ("6202", None),
            "HARTFORD COMMERCIAL INS ACH": ("6150", None),
            "PACIFIC GAS & ELECTRIC UTIL": ("6250", None),
            "INTUIT QUICKBOOKS ONLINE": ("6271", None),
            "SHELL OIL": ("6090", None),
            "BISTRO HARBOR CLIENT LUNCH": ("6242", None),
            "HOME DEPOT": ("6220", None),
            "CITY PARKING METER": ("6090", None),
            "ZELLE CARLOS MENDEZ EXCAVATION": ("6110", int(v_carlos["id"])),
            "SUMMIT TRENCHING SERVICES": ("6110", int(v_summit["id"])),
            "BARKER TAX & LEGAL PC": ("6170", int(v_barker["id"])),
        }

        approvals_by_key: Dict[Tuple[str, Optional[int]], List[int]] = {}
        draw_ids_to_post: List[int] = []
        stripe_txns_to_split: List[Dict[str, Any]] = []
        transfer_txns_to_mark: List[Dict[str, Any]] = []
        ask_client_ids: List[int] = []

        for t in all_txns:
            tid = int(t["bank_txn_id"])
            np = (t.get("norm_payee") or "").upper()
            raw_up = (t.get("raw_description") or "").upper()
            tdate = str(t.get("txn_date") or "")

            if np in core_account_rules:
                acct_code, vid = core_account_rules[np]
                approvals_by_key.setdefault((acct_code, vid), []).append(tid)
            elif np.startswith("CUSTOMER CHECK DEPOSIT") or np.startswith("COMMERCIAL SERVICE ACH"):
                approvals_by_key.setdefault(("4010", None), []).append(tid)
            elif raw_up.startswith("STRIPE PAYOUT ST-2026Q") and not raw_up.endswith("Q4"):
                # Gross-up Q1–Q3 Stripe payouts (+$2,000.00 sales, -$58.00 merchant fee = +$1,942.00 net)
                # Leave Q4 Stripe payout in needs_review for live Split/Gross-Up UX demo!
                stripe_txns_to_split.append(t)
            elif t.get("paired_bank_txn_id") and tdate < "2026-10-01":
                # Mark Q1–Q3 paired transfers ready & post (leaves Q4 paired transfer in needs_review!)
                transfer_txns_to_mark.append(t)
            elif np == "WHOLE FOODS MARKET" and tdate < "2026-04-01":
                # Post Q1 personal draw so Owner Equity Memo shows non-zero draws; leave Q4 draw in needs_review
                draw_ids_to_post.append(tid)
            elif raw_up == "CHECK 1088":
                ask_client_ids.append(tid)

        for (acct_code, vid), ids in approvals_by_key.items():
            approve_transactions(
                clean_slug,
                ids,
                target_account_code=acct_code,
                vendor_id=vid,
                actor="demo_seed",
                data_dir=data_dir,
            )

        if draw_ids_to_post:
            mark_owner_draw(clean_slug, draw_ids_to_post, actor="demo_seed", data_dir=data_dir)

        for st in stripe_txns_to_split:
            split_transaction(
                clean_slug,
                int(st["bank_txn_id"]),
                [
                    {"account_code": "4010", "signed_cents": 200_000, "memo": "Stripe gross receipts"},
                    {"account_code": "6272", "signed_cents": -5_800, "memo": "Stripe processing fee (2.9%)"},
                ],
                actor="demo_seed",
                data_dir=data_dir,
            )

        seen_xfer_ids: set[int] = set()
        for xt in transfer_txns_to_mark:
            xt_id = int(xt["bank_txn_id"])
            if xt_id in seen_xfer_ids:
                continue
            paired_id = int(xt["paired_bank_txn_id"])
            mark_transfer(
                clean_slug,
                xt_id,
                paired_bank_txn_id=paired_id,
                actor="demo_seed",
                data_dir=data_dir,
            )
            seen_xfer_ids.add(xt_id)
            seen_xfer_ids.add(paired_id)

        if ask_client_ids:
            flag_ask_client(
                clean_slug,
                ask_client_ids,
                "Please confirm payee and business purpose for Check #1088 ($475.00) and attach receipt.",
                actor="demo_seed",
                data_dir=data_dir,
            )

        posted_summary = post_ready_transactions(clean_slug, actor="demo_seed", data_dir=data_dir)

        # Finalize Q1 Checking reconciliation (all Q1 checking lines are posted -> $0.00 variance!)
        if q1_chk_meta is not None:
            recon_q1 = finalize_reconciliation(
                clean_slug,
                int(chk_acct["id"]),
                period_start=q1_chk_meta["period_start"],
                period_end=q1_chk_meta["period_end"],
                opening_cents=int(q1_chk_meta["opening_cents"]),
                closing_cents=int(q1_chk_meta["closing_cents"]),
                batch_id=int(q1_chk_meta["batch_id"]),
                reconciled_by="demo_seed",
                note="Q1 2026 Chase Business Checking statement tied to $0.00 variance.",
                data_dir=data_dir,
            )

    final_queue = get_review_queue(clean_slug, data_dir=data_dir)
    uncovered_groups = [
        g["norm_payee"]
        for g in (final_queue.get("groups") or [])
        if g.get("status") == "needs_review" and g.get("suggestion_source") == "none"
    ]

    return {
        "workspace": ws,
        "slug": clean_slug,
        "display_name": ws["display_name"],
        "tax_year": _DEMO_TAX_YEAR,
        "bank_accounts": [chk_acct, cc_acct],
        "batches_imported": len(batch_results),
        "all_batches_tied_zero": all(
            bool(b.get("reconciled_tie_out")) and int(b.get("variance_cents") or 0) == 0
            for b in batch_results
        ),
        "total_rows_imported": sum(int(b.get("rows_inserted") or 0) for b in batch_results),
        "transfers_paired": int(pair_res.get("paired_count") or 0),
        "posted_entries": int(posted_summary.get("posted_entries") or 0),
        "posted_txns": int(posted_summary.get("posted_txns") or 0),
        "q1_reconciled": bool(recon_q1 and recon_q1.get("status") == "reconciled"),
        "counts_by_status": final_queue.get("counts_by_status") or {},
        "uncovered_needs_review_payees": sorted(uncovered_groups),
        "vendors_seeded": [v_carlos["name"], v_summit["name"], v_barker["name"]],
    }
