"""Unified CLI (`localcpa`) for LocalCPA: Small Business CPA write-up workbench, local browser UI, setup wizard, doctor, calculators, immutable ledger, Hybrid RAG, and MCP server."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

from . import __version__, get_default_ledger_path, get_default_rag_db_path
from .calc import TOOL_DEFINITIONS, dispatch_calc
from .classifier import classify_uncovered_payees
from .client_qa import import_client_answers, list_client_qa_history, promote_client_answer_to_rule
from .corpus import fetch_public_corpus
from .intake import audit_bank_csv, audit_gl_anomalies
from .ledger import (
    budget_vs_actual,
    encumber,
    export_beancount,
    export_csv,
    export_trial_balance_md,
    gasb34_bridge_from_ledger,
    init_ledger,
    liquidate_encumbrance,
    post_budget,
    post_entry,
    reverse_entry,
    to_cents,
    trial_balance,
    verify_chain,
)
from .mcp_server import load_system_prompt, main as mcp_main
from .packet import build_year_end_packet, get_close_readiness
from .qb_export import export_qbd_iif, export_qbo_journal_csv
from .rag import ingest_path, rag_stats, search_index
from .reconcile import (
    compute_reconciliation,
    finalize_reconciliation,
    list_reconciliations,
    save_draft_reconciliation,
    signoff_reconciliation,
)
from .reports import (
    balance_sheet,
    cash_flow_direct,
    entity_lead_sheet,
    estimate_1040_es_safe_harbor,
    firm_overview_dashboard,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from .review import (
    approve_transactions,
    exclude_duplicate,
    flag_ask_client,
    get_review_queue,
    import_ask_client_answers,
    list_vendors,
    mark_owner_draw,
    mark_transfer,
    post_ready_transactions,
    resolve_client_answer,
    signoff_review_transactions,
    split_transaction,
    upsert_vendor,
)
from .schema_smb import get_active_period_lock, set_period_lock, set_workspace_policy
from .setup_wizard import configure_mcp_client, run_doctor
from .pdf_intake import PdfIntakeDependencyError, import_bank_pdf
from .receipt_ocr import DEFAULT_OLLAMA_URL, ocr_receipt
from .receipts import attach_receipt, list_receipts, match_receipts
from .roll_forward import roll_forward_workspace, set_prior_year_k1_tieout, verify_prior_year_k1_tieout
from .smb_chat_tools import seed_demo_workspace
from .smb_intake import import_bank_csv, import_bank_feed_json, list_import_batches
from .tax_1099 import compute_1099_nec_worksheet, export_ask_client_sheet
from .web import serve_web
from .workspaces import (
    _UNSET,
    add_bank_account,
    add_est_tax_payment,
    create_workspace,
    get_tax_profile,
    get_workspace,
    list_bank_accounts,
    list_workspace_accounts,
    list_workspaces,
    resolve_workspace_paths,
    upsert_tax_profile,
)
from .xlsx_export import export_workpapers_xlsx


def _parse_id_csv(raw: str) -> List[int]:
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if not parts:
        raise ValueError("--txn-ids must contain at least one integer ID (e.g. 1,2,3).")
    return [int(p) for p in parts]


def _resolve_slug_arg(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    opt_slug = getattr(args, "slug", None)
    pos_slug = getattr(args, "slug_pos", None)
    if opt_slug and pos_slug and opt_slug != pos_slug:
        parser.error(f"Conflicting slug values: --slug {opt_slug!r} and positional {pos_slug!r}")
    slug = opt_slug or pos_slug
    if not slug:
        parser.error("the following arguments are required: --slug (or positional slug)")
    return slug


def main(argv: Optional[List[str]] = None) -> None:
    p = argparse.ArgumentParser(
        prog="localcpa",
        description="LocalCPA: 100% local deterministic Small Business CPA write-up, US GAAP, GASB, Single Audit & Tax workbench.",
    )
    p.add_argument("--version", action="version", version=f"localcpa {__version__}")
    p.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override LOCAL_CPA_HOME directory for SMB workspaces",
    )
    _data_dir_parent = argparse.ArgumentParser(add_help=False)
    _data_dir_parent.add_argument(
        "--data-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override LOCAL_CPA_HOME directory for SMB workspaces",
    )
    sub = p.add_subparsers(dest="group", required=True)

    # --- web ---
    sp_web = sub.add_parser(
        "web",
        parents=[_data_dir_parent],
        help="Launch the zero-dependency offline browser workbench (http://127.0.0.1:8742)",
    )
    sp_web.add_argument("--host", default="127.0.0.1")
    sp_web.add_argument("--port", type=int, default=8742)
    sp_web.add_argument("--no-browser", action="store_true")
    sp_web.add_argument("--allow-remote-unsafe", action="store_true", help="Explicitly opt into binding a non-loopback host")
    sp_web.add_argument("--ledger", type=Path, default=None)
    sp_web.add_argument("--rag-db", type=Path, default=None)

    # --- doctor ---
    sp_doc = sub.add_parser(
        "doctor",
        parents=[_data_dir_parent],
        help="Check LocalCPA health, ledger hash chain, RAG index, and local LLM servers",
    )
    sp_doc.add_argument("--no-probe", action="store_true", help="Skip localhost LLM port probing")

    # --- setup ---
    sp_set = sub.add_parser("setup", help="Auto-configure an MCP client (Claude, Cursor, Grok Bot/CLI, Codex, omp) with LocalCPA")
    sp_set.add_argument("--client", required=True, choices=["claude", "cursor", "grok", "codex", "omp", "print"])
    sp_set.add_argument("--dry-run", action="store_true", help="Preview changes without writing config file")
    sp_set.add_argument(
        "--acknowledge-cloud-egress",
        action="store_true",
        help="Acknowledge IRC § 7216 third-party cloud disclosure before writing Claude/Cursor MCP configs",
    )

    # --- mcp ---
    sp_mcp = sub.add_parser(
        "mcp",
        parents=[_data_dir_parent],
        help="Run the JSON-RPC MCP server (stdio or Streamable HTTP; opt-in --profile smb-agent for zero-screen close)",
    )
    sp_mcp.add_argument(
        "--allow-direct-post",
        action="store_true",
        help="Explicitly allow direct ledger write / finalization tools via MCP",
    )
    sp_mcp.add_argument(
        "--enable-smb",
        action="store_true",
        help="Enable opt-in Zero-Screen SMB Agent tools alongside the 38 core tools",
    )
    sp_mcp.add_argument(
        "--profile",
        choices=["core", "smb-agent", "full"],
        default=None,
        help="MCP tool profile: core (default 38), smb-agent (22 zero-screen SMB tools), or full (all 60)",
    )
    sp_mcp.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport: stdio (default) or http (Streamable HTTP for Grok Bot / remote-style clients)",
    )
    sp_mcp.add_argument("--host", default="127.0.0.1", help="Bind host for --transport http (default: 127.0.0.1)")
    sp_mcp.add_argument("--port", type=int, default=8743, help="Bind port for --transport http (default: 8743)")
    sp_mcp.add_argument("--allow-lan", action="store_true", help="Allow non-loopback HTTP bind (requires Bearer token)")
    sp_mcp.add_argument("--bearer-token", default=None, help="Bearer token for --transport http")
    sp_mcp.add_argument("--generate-token", action="store_true", help="Auto-generate a random Bearer token for --transport http (default)")
    sp_mcp.add_argument(
        "--allow-unauthenticated-loopback",
        action="store_true",
        help="Disable automatic Bearer token generation on 127.0.0.1 for --transport http",
    )
    sp_mcp.add_argument("--inbox-dir", type=Path, default=None, help="Confined folder for SMB agent file-path imports")

    # --- prompt ---
    sub.add_parser("prompt", help="Print the battle-tested LocalCPA system prompt")

    # --- smb ---
    p_smb = sub.add_parser(
        "smb",
        parents=[_data_dir_parent],
        help="Small Business CPA multi-client write-up, reconciliation, Schedule C, 1099-NEC & workpaper packets",
    )
    smb_sub = p_smb.add_subparsers(dest="smb_cmd", required=True)

    def _add_smb_parser(name: str, **kwargs) -> argparse.ArgumentParser:
        parents = list(kwargs.pop("parents", ()))
        parents.append(_data_dir_parent)
        return smb_sub.add_parser(name, parents=parents, **kwargs)

    _add_smb_parser("firm-overview", help="Show Firm Overview dashboard across all client workspaces")

    sp = _add_smb_parser("init-client", help="Create a new isolated client workspace")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--name", "--display-name", dest="name", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--status", default="single", choices=["single", "mfj", "mfs", "hoh"])
    sp.add_argument("--industry", default="")
    sp.add_argument("--ein-last4", default="")
    sp.add_argument("--fiscal-year-start", default=None, help="Optional fiscal year start date YYYY-MM-DD (defaults to <tax-year>-01-01)")
    sp.add_argument("--fiscal-year-end", default=None, help="Optional fiscal year end date YYYY-MM-DD (defaults to <tax-year>-12-31)")
    sp.add_argument(
        "--template",
        default="schedule-c-cash",
        choices=[
            "schedule-c-cash",
            "s-corp-1120s",
            "partnership-1065",
            "schedule-e-rental",
            "commercial",
            "gasb-municipal",
        ],
    )

    _add_smb_parser("list-clients", help="List all registered client workspaces")

    sp = _add_smb_parser("add-account", help="Add a bank or credit-card account to a client workspace")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--code", required=True, help="GL account code (e.g. 1010, 2110)")
    sp.add_argument("--name", default=None)
    sp.add_argument("--institution", default="")
    sp.add_argument("--last4", default="")
    sp.add_argument("--kind", default="checking", choices=["checking", "savings", "credit_card"])
    sp.add_argument("--sign", default="positive_inflow", choices=["positive_inflow", "positive_outflow", "split_dr_cr"])
    sp.add_argument("--opening", default="0", help="Opening balance in dollars (exact Decimal -> cents)")
    sp.add_argument("--opening-date", default=None)

    sp = _add_smb_parser("import-csv", help="Import a bank or credit-card CSV statement with exact cent tie-out")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--account-id", type=int, required=True)
    sp.add_argument("csv_file", type=Path)
    sp.add_argument("--opening", default=None, help="Statement opening balance in dollars")
    sp.add_argument("--closing", default=None, help="Statement closing balance in dollars")
    sp.add_argument("--start-date", default=None)
    sp.add_argument("--end-date", default=None)
    sp.add_argument(
        "--preset",
        default="auto",
        choices=["auto", "chase", "bofa", "amex", "wells_fargo", "capital_one", "citi", "mercury_relay", "stripe_paypal"],
        help="Bank CSV format preset (default: auto-detect)",
    )

    sp = _add_smb_parser("import-pdf", help="Import a digital bank or credit-card PDF statement (requires optional pdfplumber extra)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--account-id", type=int, required=True)
    sp.add_argument("pdf_file", type=Path)
    sp.add_argument("--opening", default=None, help="Statement opening balance in dollars (overrides PDF header)")
    sp.add_argument("--closing", default=None, help="Statement closing balance in dollars (overrides PDF header)")
    sp.add_argument("--start-date", default=None)
    sp.add_argument("--end-date", default=None)
    sp.add_argument(
        "--bank",
        default="auto",
        choices=["auto", "chase", "bofa", "amex", "wells_fargo", "generic"],
        help="Bank PDF parser hint (default: auto-detect)",
    )
    sp.add_argument(
        "--allow-identity-mismatch",
        action="store_true",
        help="Override PDF header account last-4 / entity name mismatch guardrail",
    )

    sp = _add_smb_parser("review-queue", help="Show payee-grouped review queue")
    sp.add_argument("slug_pos", nargs="?", default=None, metavar="slug", help="Client workspace slug (optional if --slug is provided)")
    sp.add_argument("--slug", dest="slug", default=None, help="Client workspace slug")
    sp.add_argument("--status", default=None, choices=["needs_review", "ready", "ask_client", "posted", "excluded_dup"])
    sp.add_argument("--account-id", type=int, default=None)
    sp.add_argument(
        "--compact",
        "--summary",
        dest="compact",
        action="store_true",
        help="Omit verbose per-transaction payloads and show compact payee-group summaries",
    )

    sp = _add_smb_parser("accounts", help="List the client's Chart of Accounts and tax-line mappings")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--type", dest="acct_type", default=None, help="Optional filter (e.g. ASSET, EXPENSE, REVENUE, EQUITY)")
    sp.add_argument("--compact", action="store_true", help="Compact output (code, type, name only)")

    sp = _add_smb_parser("vendors", help="List client vendors and W-9 / 1099-NEC status")
    sp.add_argument("--slug", required=True)

    sp = _add_smb_parser("add-vendor", help="Create or update a client vendor (for 1099-NEC / W-9 tracking)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--name", required=True)
    sp.add_argument(
        "--tax-class",
        default="unknown",
        choices=[
            "unknown",
            "individual_sole_prop",
            "single_member_llc",
            "partnership_llc",
            "c_corp",
            "s_corp",
            "nonprofit_gov",
            "tpso_card",
        ],
    )
    sp.add_argument("--w9-status", default="missing", choices=["missing", "requested", "received", "exempt"])
    sp.add_argument("--tin-last4", default="")
    sp.add_argument("--legal-or-medical", action="store_true")
    sp.add_argument("--default-account", default=None)
    sp.add_argument("--aliases", default=None, help="Comma-separated normalized payee aliases")
    sp.add_argument("--notes", default="")

    sp = _add_smb_parser("approve", help="Approve bank transactions to a target GL account")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-ids", required=True, help="Comma-separated bank_txn IDs (e.g. 1,2,3)")
    sp.add_argument("--account", required=True, help="Target GL account code")
    sp.add_argument("--vendor-id", type=int, default=None)
    sp.add_argument("--create-rule", action="store_true")
    sp.add_argument("--rule-scope", default="client", choices=["client", "firm"])
    sp.add_argument("--auto-approve", action="store_true")
    sp.add_argument("--actor", default="cpa", help="Preparer name recorded for two-step sign-off")

    sp = _add_smb_parser("review-signoff", help="Record independent Reviewer sign-off on ready transactions")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-ids", required=True, help="Comma-separated bank_txn IDs (e.g. 1,2,3)")
    sp.add_argument("--reviewer", required=True, help="Reviewer name (must differ from preparer)")
    sp.add_argument("--note", default="")

    sp = _add_smb_parser("set-policy", help="Configure workspace workflow policies (e.g. two-step sign-off)")
    sp.add_argument("--slug", required=True)
    sp.add_argument(
        "--require-two-step-signoff",
        required=True,
        choices=["true", "false", "1", "0"],
        help="Require independent reviewer sign-off before posting or finalizing reconciliations",
    )
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("split", help="Split or gross up a bank transaction across multiple GL accounts")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-id", type=int, required=True)
    sp.add_argument(
        "--lines",
        required=True,
        help='JSON array of split lines, e.g. \'[{"account_code":"4010","amount":"2930.50"},{"account_code":"6272","amount":"-85.00"}]\' (accepts "amount" in dollars or exact "signed_cents")',
    )
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("approve-transfer", help="Mark a paired cross-account transfer or 1099 clearing transfer as ready")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-id", type=int, required=True)
    sp.add_argument("--paired-txn-id", type=int, default=None, help="Optional offsetting bank_txn ID on another account")
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("owner-draw", help="Mark personal transactions as Owner Draw (3200) or Contribution (3100)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-ids", required=True, help="Comma-separated bank_txn IDs")
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("post-ready", help="Atomically post all ready transactions to the hash-chained ledger")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--batch-id", type=int, default=None)
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("reconcile", help="Compute or finalize a statement reconciliation (zero plugs)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--account-id", type=int, required=True)
    sp.add_argument("--start-date", required=True)
    sp.add_argument("--end-date", required=True)
    sp.add_argument("--opening", required=True, help="Statement opening balance in dollars")
    sp.add_argument("--closing", required=True, help="Statement closing balance in dollars")
    sp.add_argument("--note", default="")
    sp.add_argument("--actor", default="cpa", help="Preparer or finalizing actor name")
    sp.add_argument("--save-draft", action="store_true", help="Save a draft reconciliation record (preparer step)")
    sp.add_argument("--signoff-reviewer", default=None, help="Record independent reviewer sign-off on draft reconciliation")
    sp.add_argument("--finalize", action="store_true", help="Finalize and freeze reconciliation record if variance == $0.00")

    sp = _add_smb_parser("schedule-c", help="Generate Schedule C Tax-Line Lead Sheet & M-1 Bridge")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)

    sp = _add_smb_parser(
        "lead-sheet",
        help="Generate Entity Tax-Line Lead Sheet & M-1 Bridge (Schedule C, 1120-S, 1065, or Schedule E)",
    )
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--fund", default=None, help="Optional fund/property code filter")
    sp.add_argument(
        "--template",
        default=None,
        choices=["schedule-c-cash", "s-corp-1120s", "partnership-1065", "schedule-e-rental"],
        help="Optional template override (defaults to workspace template)",
    )

    sp = _add_smb_parser("cash-flow", help="Generate ASC 230 Direct-Method Statement of Cash Flows")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--start-date", default=None, help="Period start YYYY-MM-DD (default: <tax-year>-01-01)")
    sp.add_argument("--end-date", default=None, help="Period end YYYY-MM-DD (default: <tax-year>-12-31)")
    sp.add_argument("--fund", default=None, help="Optional fund code filter (default: all funds)")

    sp = _add_smb_parser("1099-nec", help="Generate Form 1099-NEC Prep Worksheet & W-9 Chase List")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)

    sp = _add_smb_parser("1040-es", help="Generate Form 1040-ES Safe-Harbor Planning Worksheet")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--annualization", default="1")

    sp = _add_smb_parser("ask-client", help="Export open Ask-Client questions as Markdown or CSV")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--format", default="markdown", choices=["markdown", "csv"])

    sp = _add_smb_parser("flag-question", help="Flag bank transactions as ask_client with a question for the business owner")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-ids", required=True, help="Comma-separated bank_txn IDs (e.g. 1,2)")
    sp.add_argument("--question", required=True, help="Question to record for the client")

    sp = _add_smb_parser("classify", help="Run stateless loopback Local LLM classifier on uncovered payee groups")
    sp.add_argument("--slug", required=True)
    sp.add_argument(
        "--base-url",
        default=None,
        help="Local LLM OpenAI-compatible base URL (default: auto-detect running Ollama/local server; fallback http://127.0.0.1:11434/v1)",
    )
    sp.add_argument(
        "--model",
        default=None,
        help="Local LLM model name (default: auto-detect from local server; fallback qwen3:8b)",
    )
    sp.add_argument("--max-groups", type=int, default=100)
    sp.add_argument("--allow-private-lan", action="store_true")

    sp = _add_smb_parser("lock-period", help="Record an immutable soft_lock, hard_lock, or reopen event")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--type", required=True, dest="lock_type", choices=["soft_lock", "hard_lock", "reopen"])
    sp.add_argument("--through", required=True, help="ISO YYYY-MM-DD lock-through date")
    sp.add_argument("--reason", required=True)

    sp = _add_smb_parser("packet", help="Build deterministic Year-End CPA Workpaper Packet (.zip)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--out", type=Path, default=None)
    sp.add_argument(
        "--require-ready",
        action="store_true",
        help="Refuse to emit packet if readiness_verdict is EXCEPTIONS_OPEN",
    )
    sp.add_argument(
        "--include-qb-export",
        action="store_true",
        help="Include 11_QUICKBOOKS_DESKTOP.iif and 12_QBO_JOURNAL_BATCH.csv in the packet",
    )

    sp = _add_smb_parser("attach-receipt", help="Upload and/or attach a receipt (PDF/PNG/JPG) to a bank transaction or journal entry")
    sp.add_argument("--slug", required=True)
    sp.add_argument("receipt_file", type=Path, nargs="?", default=None, help="Receipt file path (PDF/PNG/JPG)")
    sp.add_argument("--receipt-id", type=int, default=None, help="Existing uploaded receipt ID to attach")
    sp.add_argument("--txn-id", type=int, default=None, help="Target bank_txn ID")
    sp.add_argument("--entry-id", type=int, default=None, help="Target posted journal_entry ID")
    sp.add_argument("--amount", default=None, help="Receipt dollar amount (exact Decimal -> cents)")
    sp.add_argument("--date", default=None, help="Receipt date YYYY-MM-DD")
    sp.add_argument("--vendor", default="", help="Optional vendor name hint")
    sp.add_argument("--note", default="", help="Optional preparer note")

    sp = _add_smb_parser("match-receipts", help="Find deterministic exact-cent (±7 day) bank transaction match suggestions for receipts")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--receipt-id", type=int, default=None, help="Specific receipt attachment ID")
    sp.add_argument("--amount", default=None, help="Ad-hoc dollar amount to match")
    sp.add_argument("--date", default=None, help="Ad-hoc receipt date YYYY-MM-DD")
    sp.add_argument("--vendor", default="", help="Optional vendor name hint")
    sp.add_argument("--window-days", type=int, default=7, help="Date window in calendar days (default: 7)")

    sp = _add_smb_parser(
        "ocr-receipt",
        help="Extract date/total/vendor/line-items from a scanned PNG/JPG receipt via loopback-only Ollama Vision",
    )
    sp.add_argument("--slug", required=True)
    sp.add_argument("--receipt-id", type=int, required=True, help="Uploaded receipt attachment ID")
    sp.add_argument("--model", default=None, help="Optional Ollama vision model name (auto-discovers if omitted)")
    sp.add_argument("--url", default=DEFAULT_OLLAMA_URL, help="Loopback Ollama base URL (default: http://127.0.0.1:11434)")
    sp.add_argument("--window-days", type=int, default=7, help="Date window for immediate exact-cent matching (default: 7)")

    _add_smb_parser("list-workspaces", help="Alias for list-clients: list all client workspaces")

    sp = _add_smb_parser("seed-demo", help="Load built-in 12-month Apex Plumbing & Drain LLC sample workspace")
    sp.add_argument("--overwrite", action="store_true", help="Overwrite existing demo workspace if present")

    sp = _add_smb_parser(
        "roll-forward",
        help="Deterministically roll forward a client workspace into the next tax/fiscal year",
    )
    sp.add_argument("--slug", required=True, help="Source client workspace slug")
    sp.add_argument("--target-slug", default=None, help="Target workspace slug (defaults to <source>-ty<target_year>)")
    sp.add_argument("--target-tax-year", type=int, default=None, help="Target tax year (defaults to source tax_year + 1)")
    sp.add_argument("--fiscal-year-start", default=None, help="Optional target fiscal year start date YYYY-MM-DD")
    sp.add_argument("--fiscal-year-end", default=None, help="Optional target fiscal year end date YYYY-MM-DD")
    sp.add_argument("--actor", default="cpa", help="CPA actor name recorded in roll-forward provenance")
    sp.add_argument(
        "--require-closed",
        action="store_true",
        help="Require an active soft_lock or hard_lock through source fiscal_year_end before rolling forward",
    )

    sp = _add_smb_parser(
        "k1-tieout",
        help="Verify (or record) prior-year Schedule K-1 / Schedule L opening equity tie-out ($0.00 check)",
    )
    sp.add_argument("slug_pos", nargs="?", default=None, metavar="slug", help="Client workspace slug (optional if --slug is provided)")
    sp.add_argument("--slug", dest="slug", default=None, help="Client workspace slug")
    sp.add_argument("--set-ending-equity", default=None, help="Record prior-year filed K-1 / Schedule L ending equity in dollars (e.g. 125000.00)")
    sp.add_argument("--prior-tax-year", type=int, default=None, help="Prior tax year of the filed K-1 / return")
    sp.add_argument("--partner-capital-json", default=None, help="Optional JSON object mapping partner/shareholder name -> ending capital dollars")
    sp.add_argument("--reference", default="", help="Optional reference note (e.g. 'TY2025 Form 1065 Sch L')")
    sp.add_argument("--actor", default="cpa", help="CPA actor name recorded on update")
    sp.add_argument("--tax-year", type=int, default=None, help="Tax year to verify (defaults to workspace tax_year)")

    for status_alias in ("status", "workspace"):
        sp = _add_smb_parser(
            status_alias,
            help="Show JSON workspace status, bank accounts, import batches, close readiness, and hash-chain integrity",
        )
        sp.add_argument("slug_pos", nargs="?", default=None, metavar="slug", help="Client workspace slug (optional if --slug is provided)")
        sp.add_argument("--slug", dest="slug", default=None, help="Client workspace slug")
        sp.add_argument("--tax-year", type=int, default=None, help="Tax year for close readiness (defaults to workspace tax_year)")

    sp = _add_smb_parser("verify-chain", help="Verify SHA-256 hash chain and balances for a client workspace ledger")
    sp.add_argument("slug_pos", nargs="?", default=None, metavar="slug", help="Client workspace slug (optional if --slug is provided)")
    sp.add_argument("--slug", dest="slug", default=None, help="Client workspace slug")

    sp = _add_smb_parser(
        "import-json",
        help="Import structured JSON bank/payment feed transactions (file path or '-' for stdin) with exact $0.00 tie-out",
    )
    sp.add_argument("--slug", required=True)
    sp.add_argument("--account-id", type=int, required=True)
    sp.add_argument("json_file", help="Path to JSON feed file (list of txns or {'transactions': [...]}) or '-' for stdin")
    sp.add_argument("--opening", default=None, help="Opening balance in dollars")
    sp.add_argument("--closing", default=None, help="Closing balance in dollars")
    sp.add_argument("--period-start", default=None, help="Statement period start YYYY-MM-DD")
    sp.add_argument("--period-end", default=None, help="Statement period end YYYY-MM-DD")
    sp.add_argument("--source-name", default=None, help="Logical feed source name (e.g. plaid-chase.json)")
    sp.add_argument("--no-pair", action="store_true", help="Skip automatic cross-account transfer pairing")

    sp = _add_smb_parser("pnl", help="Generate Book vs. Tax Profit & Loss statement")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--start-date", "--start", dest="start_date", required=True, help="Start date YYYY-MM-DD")
    sp.add_argument("--end-date", "--end", dest="end_date", required=True, help="End date YYYY-MM-DD")
    sp.add_argument("--fund", default=None)

    sp = _add_smb_parser("balance-sheet", help="Generate virtual-close Balance Sheet as of a date")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--as-of", required=True, help="As-of date YYYY-MM-DD")
    sp.add_argument("--fund", default=None)

    sp = _add_smb_parser("report", help="Unified read-only report command (lead-sheet, pnl, balance-sheet, cash-flow, trial-balance)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--type", required=True, dest="report_type", choices=["lead-sheet", "pnl", "balance-sheet", "cash-flow", "trial-balance"])
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--start-date", default=None)
    sp.add_argument("--end-date", default=None)
    sp.add_argument("--as-of", default=None)
    sp.add_argument("--fund", default=None)

    sp = _add_smb_parser("list-bank-accounts", help="List configured bank & credit card accounts for a workspace")
    sp.add_argument("--slug", required=True)

    sp = _add_smb_parser("list-batches", help="List imported statement/feed batches for a workspace")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--account-id", type=int, default=None)

    sp = _add_smb_parser("list-receipts", help="List uploaded receipt attachments for a workspace")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-id", type=int, default=None)
    sp.add_argument("--unmatched-only", action="store_true")

    sp = _add_smb_parser("list-reconciliations", help="List draft & finalized reconciliations for a workspace")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--account-id", type=int, default=None)

    sp = _add_smb_parser("resolve-answer", help="Record a client's answer on an ask_client transaction")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-id", type=int, required=True)
    sp.add_argument("--answer", required=True)
    sp.add_argument("--account", default=None, help="Optional GL account code to immediately mark ready")
    sp.add_argument("--vendor-id", type=int, default=None)
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("exclude-dup", help="Exclude duplicate bank transactions with an audit reason")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--txn-ids", required=True, help="Comma-separated bank_txn IDs")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("import-client-answers", help="Import answered client Q&A CSV sheet (or '-' for stdin)")
    sp.add_argument("--slug", required=True)
    sp.add_argument("csv_file", nargs="?", default=None, help="Path to answered client CSV sheet (or '-' for stdin)")
    sp.add_argument("--file", dest="file_path", default=None, help="Path to answered client CSV sheet (or '-' for stdin)")
    sp.add_argument("--actor", default="cpa")

    sp = _add_smb_parser("qa-history", help="List persisted client Q&A history for a workspace")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--payee", default=None, help="Optional normalized payee_key filter")

    sp = _add_smb_parser("export-xlsx", help="Export live-formula multi-tab CPA Workpapers .xlsx workbook")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--out", type=Path, default=None)

    sp = _add_smb_parser("export-qb", help="Export posted journal entries for QuickBooks Desktop (.iif) or QBO CSV")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--format", dest="qb_format", required=True, choices=["iif", "qbo"])
    sp.add_argument("--tax-year", type=int, default=None)
    sp.add_argument("--start-date", default=None, help="Optional ISO YYYY-MM-DD start date")
    sp.add_argument("--end-date", default=None, help="Optional ISO YYYY-MM-DD end date")
    sp.add_argument("--out", type=Path, default=None, help="Optional output file path")

    sp = _add_smb_parser("tax-profile", help="Inspect or update workspace Form 1040-ES / § 199A tax_profile")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--status", default=None, choices=["single", "mfj", "mfs", "hoh"])
    sp.add_argument("--prior-tax", default=None, help="Prior-year federal tax in dollars (e.g. 24000.00)")
    sp.add_argument("--prior-agi", default=None, help="Prior-year AGI in dollars (e.g. 165000.00)")
    sp.add_argument("--w2-wages", default=None, help="External/officer Form W-2 wages in dollars")
    sp.add_argument("--is-sstb", default=None, choices=["true", "false", "unknown"], help="IRC § 199A SSTB status")

    sp = _add_smb_parser("add-est-payment", help="Record a quarterly Form 1040-ES / state estimated tax payment")
    sp.add_argument("--slug", required=True)
    sp.add_argument("--tax-year", type=int, default=2026)
    sp.add_argument("--quarter", type=int, required=True, choices=[1, 2, 3, 4])
    sp.add_argument("--date", required=True, help="YYYY-MM-DD")
    sp.add_argument("--amount", required=True, help="Payment amount in dollars (e.g. 5000.00)")
    sp.add_argument("--jurisdiction", default="federal")
    sp.add_argument("--ref", default="")

    # --- calc ---
    p_calc = sub.add_parser("calc", help="Run any deterministic Decimal calculator")
    calc_sub = p_calc.add_subparsers(dest="calc_cmd", required=True)
    calc_sub.add_parser("list", help="List available deterministic calculators")
    sp_eval = calc_sub.add_parser("eval", help="Evaluate exact Decimal expression")
    sp_eval.add_argument("expr")
    sp_run = calc_sub.add_parser("run", help="Run a named calculator with JSON params")
    sp_run.add_argument("op", help="e.g. calc_lease, calc_gasb34, calc_single_audit, calc_asc805_ppa, calc_tax1040")
    sp_run.add_argument("--json", required=True, dest="payload", help="JSON parameter object")

    # --- ledger ---
    p_led = sub.add_parser("ledger", help="Immutable NoCRUD SQLite double-entry & GASB fund ledger")
    p_led.add_argument("--db", type=Path, default=get_default_ledger_path())
    led_sub = p_led.add_subparsers(dest="led_cmd", required=True)

    sp = led_sub.add_parser("init", help="Initialize ledger chart of accounts")
    sp.add_argument(
        "--template",
        choices=[
            "gasb-municipal",
            "commercial",
            "schedule-c-cash",
            "s-corp-1120s",
            "partnership-1065",
            "schedule-e-rental",
        ],
        default="gasb-municipal",
    )

    sp = led_sub.add_parser("post", help="Post balanced journal entry")
    sp.add_argument("--date", required=True)
    sp.add_argument("--fund", required=True)
    sp.add_argument("--desc", required=True)
    sp.add_argument("--ref", default="")
    sp.add_argument("--lines", required=True, help="JSON list of lines")

    sp = led_sub.add_parser("reverse", help="Reverse a posted entry")
    sp.add_argument("--entry-id", type=int, required=True)
    sp.add_argument("--date", required=True)
    sp.add_argument("--reason", default="Correction")

    sp = led_sub.add_parser("budget", help="Post GASB legally adopted annual budget")
    sp.add_argument("--date", required=True)
    sp.add_argument("--fund", default="GF")
    sp.add_argument("--est-rev", required=True)
    sp.add_argument("--approp", required=True)
    sp.add_argument("--ref", default="ADOPTED-BUDGET")

    sp = led_sub.add_parser("encumber", help="Encumber a GASB purchase order")
    sp.add_argument("--date", required=True)
    sp.add_argument("--fund", default="GF")
    sp.add_argument("--amount", required=True)
    sp.add_argument("--po", required=True)
    sp.add_argument("--desc", required=True)

    sp = led_sub.add_parser("liquidate", help="Liquidate a GASB PO encumbrance & post actual expenditure")
    sp.add_argument("--date", required=True)
    sp.add_argument("--fund", default="GF")
    sp.add_argument("--encumbered", required=True)
    sp.add_argument("--actual", required=True)
    sp.add_argument("--exp-acct", required=True)
    sp.add_argument("--po", required=True)
    sp.add_argument("--desc", required=True)
    sp.add_argument("--ap-acct", default="2010")

    sp = led_sub.add_parser("budget-vs-actual", help="GASB Budget-to-Actual report")
    sp.add_argument("--fund", default="GF")
    sp.add_argument("--start-date", default=None)
    sp.add_argument("--end-date", default=None)

    sp = led_sub.add_parser("trial-balance", help="Print Trial Balance")
    sp.add_argument("--fund", default=None)
    sp.add_argument("--as-of", default=None)
    sp.add_argument("--include-budgetary", action="store_true")

    sp = led_sub.add_parser("gasb34-bridge", help="Compute GASB 34 conversion bridge from ledger")
    sp.add_argument("--depreciation", type=float, default=0.0)
    sp.add_argument("--prior-unavail", type=float, default=0.0)
    sp.add_argument("--start-date", default=None)
    sp.add_argument("--end-date", default=None)

    led_sub.add_parser("verify-chain", help="Verify SHA-256 hash chain and all balances")

    sp = led_sub.add_parser("export", help="Export workpaper (beancount | csv | markdown)")
    sp.add_argument("--format", choices=["beancount", "csv", "markdown"], default="beancount")
    sp.add_argument("--fund", default=None)
    sp.add_argument("--as-of", default=None)

    # --- rag ---
    p_rag = sub.add_parser("rag", help="Local Hybrid BM25 + Bigram TF-IDF RRF standards search")
    p_rag.add_argument("--db", type=Path, default=get_default_rag_db_path())
    rag_sub = p_rag.add_subparsers(dest="rag_cmd", required=True)

    sp = rag_sub.add_parser("search", help="Search local standards index")
    sp.add_argument("query")
    sp.add_argument("--top", type=int, default=6)
    sp.add_argument("--domain", default="all", choices=["all", "fasb", "gasb", "tax", "audit", "general"])

    sp = rag_sub.add_parser("ingest", help="Ingest local PDF/MD/HTML/TXT documents")
    sp.add_argument("paths", nargs="+")
    sp.add_argument("--domain", default="general", choices=["fasb", "gasb", "tax", "audit", "general"])

    sp = rag_sub.add_parser("fetch-public", help="Download public-domain US Gov IRS/SEC/OMB 2 CFR 200 corpus")
    sp.add_argument("--html-only", action="store_true", help="Skip PDFs (zero external dependencies required)")

    rag_sub.add_parser("stats", help="Show local RAG index stats")

    # --- audit ---
    p_aud = sub.add_parser("audit", help="Zero-trust bank statement CSV tie-out & AU-C 240 GL anomaly scanning")
    aud_sub = p_aud.add_subparsers(dest="aud_cmd", required=True)
    sp = aud_sub.add_parser("bank-csv", help="Tie out a bank CSV statement and list exceptions")
    sp.add_argument("csv_file", type=Path)
    sp.add_argument("--opening", default=None)
    sp.add_argument("--closing", default=None)
    sp.add_argument("--round-threshold", default="1000")
    sp.add_argument(
        "--preset",
        default="auto",
        choices=["auto", "chase", "bofa", "amex", "wells_fargo", "capital_one", "citi", "mercury_relay", "stripe_paypal"],
        help="Bank CSV format preset (default: auto-detect)",
    )

    sp = aud_sub.add_parser("gl", help="Run AU-C 240 Journal Entry Testing on a LocalCPA ledger or GL CSV")
    sp.add_argument("--db", type=Path, default=get_default_ledger_path())
    sp.add_argument("--csv-file", type=Path, default=None)
    sp.add_argument("--round-threshold", default="1000")

    args = p.parse_args(argv)

    if args.group == "web":
        serve_web(
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
            ledger_path=args.ledger,
            rag_path=args.rag_db,
            allow_remote_unsafe=args.allow_remote_unsafe,
            data_dir=args.data_dir,
        )
        return

    if args.group == "doctor":
        if args.data_dir is not None:
            prev_home = os.environ.get("LOCAL_CPA_HOME")
            os.environ["LOCAL_CPA_HOME"] = str(args.data_dir.expanduser())
            try:
                doc_res = run_doctor(probe_llms=not args.no_probe)
            finally:
                if prev_home is None:
                    os.environ.pop("LOCAL_CPA_HOME", None)
                else:
                    os.environ["LOCAL_CPA_HOME"] = prev_home
        else:
            doc_res = run_doctor(probe_llms=not args.no_probe)
        print(json.dumps(doc_res, indent=2))
        return

    if args.group == "setup":
        setup_res = configure_mcp_client(
            args.client,
            dry_run=args.dry_run,
            acknowledge_cloud_egress=args.acknowledge_cloud_egress,
        )
        if isinstance(setup_res, str):
            print(setup_res)
        else:
            print(json.dumps(setup_res, indent=2))
        return

    if args.group == "mcp":
        mcp_argv: List[str] = []
        if args.allow_direct_post:
            mcp_argv.append("--allow-direct-post")
        if args.enable_smb:
            mcp_argv.append("--enable-smb")
        if args.profile is not None:
            mcp_argv.extend(["--profile", args.profile])
        if args.transport != "stdio":
            mcp_argv.extend(["--transport", args.transport])
        if args.host != "127.0.0.1":
            mcp_argv.extend(["--host", args.host])
        if args.port != 8743:
            mcp_argv.extend(["--port", str(args.port)])
        if args.allow_lan:
            mcp_argv.append("--allow-lan")
        if args.bearer_token:
            mcp_argv.extend(["--bearer-token", args.bearer_token])
        if args.generate_token:
            mcp_argv.append("--generate-token")
        if args.allow_unauthenticated_loopback:
            mcp_argv.append("--allow-unauthenticated-loopback")
        if args.inbox_dir is not None:
            mcp_argv.extend(["--inbox-dir", str(args.inbox_dir)])
        if args.data_dir is not None:
            mcp_argv.extend(["--data-dir", str(args.data_dir)])
        mcp_main(mcp_argv)
        return

    if args.group == "prompt":
        print(load_system_prompt())
        return

    if args.group == "smb":
        sc = args.smb_cmd
        ddir = args.data_dir
        if sc == "firm-overview":
            res = firm_overview_dashboard(data_dir=ddir)
        elif sc == "init-client":
            res = create_workspace(
                args.slug,
                args.name,
                template=args.template,
                tax_year=args.tax_year,
                filing_status=args.status,
                industry=args.industry,
                ein_last4=args.ein_last4,
                fiscal_year_start=args.fiscal_year_start,
                fiscal_year_end=args.fiscal_year_end,
                data_dir=ddir,
            )
        elif sc == "roll-forward":
            res = roll_forward_workspace(
                args.slug,
                target_slug=args.target_slug,
                target_tax_year=args.target_tax_year,
                fiscal_year_start=args.fiscal_year_start,
                fiscal_year_end=args.fiscal_year_end,
                actor=args.actor,
                require_closed=bool(args.require_closed),
                data_dir=ddir,
            )
        elif sc == "k1-tieout":
            slug = _resolve_slug_arg(p, args)
            if args.set_ending_equity is not None:
                breakdown = json.loads(args.partner_capital_json) if args.partner_capital_json else None
                res = set_prior_year_k1_tieout(
                    slug,
                    ending_equity_dollars=args.set_ending_equity,
                    prior_tax_year=args.prior_tax_year,
                    partner_capital_breakdown=breakdown,
                    k1_reference=args.reference,
                    actor=args.actor,
                    data_dir=ddir,
                )
            else:
                res = verify_prior_year_k1_tieout(slug, tax_year=args.tax_year, data_dir=ddir)
        elif sc in ("list-clients", "list-workspaces"):
            res = list_workspaces(data_dir=ddir)
        elif sc == "seed-demo":
            res = seed_demo_workspace(overwrite=bool(args.overwrite), data_dir=ddir)
        elif sc in ("status", "workspace"):
            slug = _resolve_slug_arg(p, args)
            ws = get_workspace(slug, data_dir=ddir)
            paths = resolve_workspace_paths(slug, data_dir=ddir)
            readiness = get_close_readiness(slug, tax_year=args.tax_year, data_dir=ddir)
            res = {
                "workspace": ws,
                "bank_accounts": list_bank_accounts(slug, data_dir=ddir),
                "import_batches": list_import_batches(slug, data_dir=ddir),
                "close_readiness": readiness,
                "chain": verify_chain(paths.books_db),
            }
        elif sc == "verify-chain":
            slug = _resolve_slug_arg(p, args)
            paths = resolve_workspace_paths(slug, data_dir=ddir)
            if not paths.books_db.is_file():
                raise FileNotFoundError(f"Workspace '{paths.slug}' ledger not found: {paths.books_db}")
            res = verify_chain(paths.books_db)
        elif sc == "import-json":
            if args.json_file == "-":
                raw_json = sys.stdin.read()
                src_name = args.source_name or "stdin_feed.json"
            else:
                jpath = Path(args.json_file).expanduser()
                raw_json = jpath.read_text(encoding="utf-8")
                src_name = args.source_name or jpath.name
            parsed_json = json.loads(raw_json)
            if isinstance(parsed_json, dict) and isinstance(parsed_json.get("transactions"), list):
                txns = parsed_json["transactions"]
            elif isinstance(parsed_json, list):
                txns = parsed_json
            else:
                raise ValueError("JSON feed must be a list of transaction objects or an object with a 'transactions' list.")
            res = import_bank_feed_json(
                args.slug,
                args.account_id,
                txns,
                source_name=src_name,
                opening_balance_cents=to_cents(args.opening) if args.opening is not None else None,
                closing_balance_cents=to_cents(args.closing) if args.closing is not None else None,
                period_start=args.period_start,
                period_end=args.period_end,
                run_transfer_pairing=not args.no_pair,
                data_dir=ddir,
            )
        elif sc == "pnl":
            res = profit_and_loss(
                args.slug,
                start_date=args.start_date,
                end_date=args.end_date,
                fund_code=args.fund,
                data_dir=ddir,
            )
        elif sc == "balance-sheet":
            res = balance_sheet(
                args.slug,
                as_of=args.as_of,
                fund_code=args.fund,
                data_dir=ddir,
            )
        elif sc == "report":
            ty = int(args.tax_year)
            sdate = args.start_date or f"{ty}-01-01"
            edate = args.end_date or f"{ty}-12-31"
            as_of = args.as_of or edate
            if args.report_type == "lead-sheet":
                res = entity_lead_sheet(args.slug, tax_year=ty, fund_code=args.fund, data_dir=ddir)
            elif args.report_type == "pnl":
                res = profit_and_loss(args.slug, start_date=sdate, end_date=edate, fund_code=args.fund, data_dir=ddir)
            elif args.report_type == "balance-sheet":
                res = balance_sheet(args.slug, as_of=as_of, fund_code=args.fund, data_dir=ddir)
            elif args.report_type == "cash-flow":
                res = cash_flow_direct(args.slug, sdate, edate, fund_code=args.fund, data_dir=ddir)
            elif args.report_type == "trial-balance":
                paths = resolve_workspace_paths(args.slug, data_dir=ddir)
                res = trial_balance(paths.books_db, fund_code=args.fund, as_of=as_of)
            else:
                sys.exit(2)
        elif sc == "list-bank-accounts":
            res = list_bank_accounts(args.slug, data_dir=ddir)
        elif sc == "list-batches":
            res = list_import_batches(args.slug, bank_account_id=args.account_id, data_dir=ddir)
        elif sc == "list-receipts":
            res = list_receipts(args.slug, bank_txn_id=args.txn_id, unmatched_only=bool(args.unmatched_only), data_dir=ddir)
        elif sc == "list-reconciliations":
            res = list_reconciliations(args.slug, bank_account_id=args.account_id, data_dir=ddir)
        elif sc == "resolve-answer":
            res = resolve_client_answer(
                args.slug,
                args.txn_id,
                args.answer,
                target_account_code=args.account,
                vendor_id=args.vendor_id,
                actor=args.actor,
                data_dir=ddir,
            )
        elif sc == "exclude-dup":
            res = exclude_duplicate(
                args.slug,
                _parse_id_csv(args.txn_ids),
                args.reason,
                actor=args.actor,
                data_dir=ddir,
            )
        elif sc == "add-account":
            res = add_bank_account(
                args.slug,
                account_code=args.code,
                account_name=args.name,
                institution=args.institution,
                last4=args.last4,
                kind=args.kind,
                sign_convention=args.sign,
                opening_balance_cents=to_cents(args.opening),
                opening_date=args.opening_date,
                data_dir=ddir,
            )
        elif sc == "import-csv":
            csv_path = args.csv_file.expanduser()
            raw = csv_path.read_bytes()
            res = import_bank_csv(
                args.slug,
                args.account_id,
                raw,
                filename=csv_path.name,
                opening_balance_cents=to_cents(args.opening) if args.opening is not None else None,
                closing_balance_cents=to_cents(args.closing) if args.closing is not None else None,
                period_start=args.start_date,
                period_end=args.end_date,
                csv_preset=args.preset,
                data_dir=ddir,
            )
        elif sc == "import-pdf":
            pdf_path = args.pdf_file.expanduser()
            raw = pdf_path.read_bytes()
            res = import_bank_pdf(
                args.slug,
                args.account_id,
                raw,
                filename=pdf_path.name,
                opening_balance_cents=to_cents(args.opening) if args.opening is not None else None,
                closing_balance_cents=to_cents(args.closing) if args.closing is not None else None,
                period_start=args.start_date,
                period_end=args.end_date,
                bank_hint=args.bank,
                allow_identity_mismatch=bool(args.allow_identity_mismatch),
                data_dir=ddir,
            )
        elif sc == "review-queue":
            slug = _resolve_slug_arg(p, args)
            res = get_review_queue(
                slug,
                status_filter=args.status,
                bank_account_id=args.account_id,
                data_dir=ddir,
            )
            if args.compact:
                compact_groups = []
                for g in res.get("groups", []):
                    entry = {k: v for k, v in g.items() if k != "transactions"}
                    paired = [
                        [t["bank_txn_id"], t["paired_bank_txn_id"]]
                        for t in g.get("transactions", [])
                        if t.get("paired_bank_txn_id") is not None
                    ]
                    if paired:
                        entry["paired_links"] = paired
                    compact_groups.append(entry)
                res = {
                    "counts_by_status": res.get("counts_by_status", {}),
                    "total_groups": res.get("total_groups", len(compact_groups)),
                    "groups": compact_groups,
                }
        elif sc == "accounts":
            res = list_workspace_accounts(args.slug, acct_type=args.acct_type, data_dir=ddir)
            if args.compact:
                print(
                    json.dumps(
                        [{"code": a["code"], "type": a["acct_type"], "name": a["name"]} for a in res],
                        separators=(",", ":"),
                    )
                )
                return
        elif sc == "vendors":
            res = list_vendors(args.slug, data_dir=ddir)
        elif sc == "add-vendor":
            aliases_list = (
                [a.strip() for a in args.aliases.split(",") if a.strip()]
                if args.aliases
                else None
            )
            res = upsert_vendor(
                args.slug,
                name=args.name,
                tax_classification=args.tax_class,
                w9_status=args.w9_status,
                tin_last4=args.tin_last4,
                is_legal_or_medical=args.legal_or_medical,
                default_account_code=args.default_account,
                aliases=aliases_list,
                notes=args.notes,
                data_dir=ddir,
            )
        elif sc == "approve":
            res = approve_transactions(
                args.slug,
                _parse_id_csv(args.txn_ids),
                target_account_code=args.account,
                vendor_id=args.vendor_id,
                create_rule=args.create_rule,
                rule_scope=args.rule_scope,
                auto_approve_rule=args.auto_approve,
                actor=args.actor,
                data_dir=ddir,
            )
        elif sc == "review-signoff":
            res = signoff_review_transactions(
                args.slug,
                _parse_id_csv(args.txn_ids),
                reviewer=args.reviewer,
                note=args.note,
                data_dir=ddir,
            )
        elif sc == "set-policy":
            paths = resolve_workspace_paths(args.slug, data_dir=ddir)
            req_flag = str(args.require_two_step_signoff).strip().lower() in ("true", "1")
            res = set_workspace_policy(
                paths.books_db,
                require_two_step_signoff=req_flag,
                actor=args.actor,
            )
        elif sc == "split":
            raw_lines = json.loads(args.lines)
            if not isinstance(raw_lines, list):
                raise ValueError("--lines must be a JSON array of split objects.")
            norm_splits = []
            for item in raw_lines:
                if not isinstance(item, dict):
                    raise ValueError("Each split line must be a JSON object.")
                line_copy = dict(item)
                if "signed_cents" not in line_copy and "amount" in line_copy:
                    line_copy["signed_cents"] = to_cents(line_copy.pop("amount"))
                norm_splits.append(line_copy)
            res = split_transaction(args.slug, args.txn_id, norm_splits, actor=args.actor, data_dir=ddir)
        elif sc == "approve-transfer":
            res = mark_transfer(
                args.slug,
                args.txn_id,
                paired_bank_txn_id=args.paired_txn_id,
                actor=args.actor,
                data_dir=ddir,
            )
        elif sc == "owner-draw":
            res = mark_owner_draw(args.slug, _parse_id_csv(args.txn_ids), actor=args.actor, data_dir=ddir)
        elif sc == "post-ready":
            res = post_ready_transactions(
                args.slug, batch_id=args.batch_id, actor=args.actor, data_dir=ddir
            )
        elif sc == "reconcile":
            if args.signoff_reviewer:
                res = signoff_reconciliation(
                    args.slug,
                    args.account_id,
                    period_start=args.start_date,
                    period_end=args.end_date,
                    reviewer=args.signoff_reviewer,
                    note=args.note,
                    data_dir=ddir,
                )
            elif args.save_draft:
                res = save_draft_reconciliation(
                    args.slug,
                    args.account_id,
                    period_start=args.start_date,
                    period_end=args.end_date,
                    opening_cents=to_cents(args.opening),
                    closing_cents=to_cents(args.closing),
                    prepared_by=args.actor,
                    note=args.note,
                    data_dir=ddir,
                )
            elif args.finalize:
                res = finalize_reconciliation(
                    args.slug,
                    args.account_id,
                    period_start=args.start_date,
                    period_end=args.end_date,
                    opening_cents=to_cents(args.opening),
                    closing_cents=to_cents(args.closing),
                    reconciled_by=args.actor,
                    note=args.note,
                    data_dir=ddir,
                )
            else:
                res = compute_reconciliation(
                    args.slug,
                    args.account_id,
                    period_start=args.start_date,
                    period_end=args.end_date,
                    opening_cents=to_cents(args.opening),
                    closing_cents=to_cents(args.closing),
                    data_dir=ddir,
                )
        elif sc == "schedule-c":
            res = schedule_c_lead_sheet(args.slug, tax_year=args.tax_year, data_dir=ddir)
        elif sc == "lead-sheet":
            res = entity_lead_sheet(
                args.slug,
                tax_year=args.tax_year,
                fund_code=args.fund,
                template=args.template,
                data_dir=ddir,
            )
        elif sc == "cash-flow":
            sdate = args.start_date or f"{args.tax_year}-01-01"
            edate = args.end_date or f"{args.tax_year}-12-31"
            res = cash_flow_direct(
                args.slug,
                start_date=sdate,
                end_date=edate,
                fund_code=args.fund,
                data_dir=ddir,
            )
        elif sc == "1099-nec":
            res = compute_1099_nec_worksheet(args.slug, tax_year=args.tax_year, data_dir=ddir)
        elif sc == "1040-es":
            res = estimate_1040_es_safe_harbor(
                args.slug,
                tax_year=args.tax_year,
                annualization_factor=args.annualization,
                data_dir=ddir,
            )
        elif sc == "ask-client":
            sys.stdout.write(export_ask_client_sheet(args.slug, fmt=args.format, data_dir=ddir))
            return
        elif sc == "flag-question":
            res = flag_ask_client(args.slug, _parse_id_csv(args.txn_ids), args.question, data_dir=ddir)
        elif sc == "classify":
            res = classify_uncovered_payees(
                args.slug,
                base_url=args.base_url,
                model=args.model,
                max_groups=args.max_groups,
                allow_private_lan=args.allow_private_lan,
                data_dir=ddir,
            )
        elif sc == "lock-period":
            paths = resolve_workspace_paths(args.slug, data_dir=ddir)
            res = set_period_lock(
                paths.books_db,
                args.lock_type,
                args.through,
                args.reason,
            )
        elif sc == "packet":
            res = build_year_end_packet(
                args.slug,
                tax_year=args.tax_year,
                output_path=args.out,
                require_ready=bool(getattr(args, "require_ready", False)),
                include_qb_export=bool(getattr(args, "include_qb_export", False)),
                data_dir=ddir,
            )
        elif sc == "attach-receipt":
            raw_rcpt = args.receipt_file.expanduser().read_bytes() if args.receipt_file else None
            rcpt_name = args.receipt_file.name if args.receipt_file else None
            res = attach_receipt(
                args.slug,
                file_bytes=raw_rcpt,
                filename=rcpt_name,
                receipt_id=args.receipt_id,
                bank_txn_id=args.txn_id,
                entry_id=args.entry_id,
                amount_cents=to_cents(args.amount) if args.amount is not None else None,
                receipt_date=args.date,
                vendor_hint=args.vendor,
                note=args.note,
                data_dir=ddir,
            )
        elif sc == "match-receipts":
            res = match_receipts(
                args.slug,
                receipt_id=args.receipt_id,
                amount_cents=to_cents(args.amount) if args.amount is not None else None,
                receipt_date=args.date,
                vendor_hint=args.vendor,
                window_days=args.window_days,
                data_dir=ddir,
            )
        elif sc == "ocr-receipt":
            res = ocr_receipt(
                args.slug,
                args.receipt_id,
                model=args.model,
                base_url=args.url,
                window_days=args.window_days,
                data_dir=ddir,
            )
        elif sc == "import-client-answers":
            src_arg = args.file_path or args.csv_file
            if not src_arg:
                raise ValueError("Provide a CSV file path via --file or positional argument.")
            if src_arg == "-":
                csv_data = sys.stdin.read()
                src_name = "stdin.csv"
            else:
                src_p = Path(src_arg).expanduser()
                csv_data = src_p.read_bytes()
                src_name = src_p.name
            res = import_client_answers(
                args.slug,
                csv_data,
                actor=args.actor,
                source_filename=src_name,
                data_dir=ddir,
            )
        elif sc == "qa-history":
            res = {
                "slug": args.slug,
                "items": list_client_qa_history(args.slug, payee_key=args.payee, data_dir=ddir),
            }
        elif sc == "export-xlsx":
            res = export_workpapers_xlsx(
                args.slug,
                tax_year=args.tax_year,
                output_path=args.out,
                data_dir=ddir,
            )
        elif sc == "export-qb":
            if args.qb_format == "iif":
                qb_text = export_qbd_iif(
                    args.slug,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    tax_year=args.tax_year,
                    data_dir=ddir,
                )
            else:
                qb_text = export_qbo_journal_csv(
                    args.slug,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    tax_year=args.tax_year,
                    data_dir=ddir,
                )
            if args.out is not None:
                dest = args.out.expanduser().resolve()
                dest.parent.mkdir(parents=True, exist_ok=True)
                raw_bytes = qb_text.encode("utf-8")
                tmp_path: Optional[Path] = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=dest.parent,
                        prefix=f".{dest.name}.",
                        suffix=".tmp",
                        delete=False,
                    ) as tf:
                        tmp_path = Path(tf.name)
                        try:
                            os.chmod(tmp_path, 0o600)
                        except OSError:
                            pass
                        tf.write(raw_bytes)
                        tf.flush()
                        os.fsync(tf.fileno())
                    os.replace(tmp_path, dest)
                    tmp_path = None
                finally:
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                res = {
                    "slug": args.slug,
                    "format": args.qb_format,
                    "output_path": str(dest),
                    "byte_size": len(raw_bytes),
                }
            else:
                sys.stdout.write(qb_text)
                return
        elif sc == "tax-profile":
            has_upd = any(
                v is not None
                for v in (args.status, args.prior_tax, args.prior_agi, args.w2_wages, args.is_sstb)
            )
            if not has_upd:
                res = get_tax_profile(args.slug, tax_year=args.tax_year, data_dir=ddir)
            else:
                sstb_val: Any = _UNSET
                if args.is_sstb is not None:
                    sstb_val = None if args.is_sstb == "unknown" else (args.is_sstb == "true")
                res = upsert_tax_profile(
                    args.slug,
                    tax_year=args.tax_year,
                    filing_status=args.status,
                    prior_year_tax_cents=to_cents(args.prior_tax) if args.prior_tax is not None else None,
                    prior_year_agi_cents=to_cents(args.prior_agi) if args.prior_agi is not None else None,
                    w2_wages_cents=to_cents(args.w2_wages) if args.w2_wages is not None else None,
                    is_sstb=sstb_val,
                    data_dir=ddir,
                )
        elif sc == "add-est-payment":
            res = add_est_tax_payment(
                args.slug,
                tax_year=args.tax_year,
                quarter=args.quarter,
                paid_date=args.date,
                amount_cents=to_cents(args.amount),
                jurisdiction=args.jurisdiction,
                reference=args.ref,
                data_dir=ddir,
            )
        else:
            sys.exit(2)
        print(json.dumps(res, indent=2))
        return

    if args.group == "calc":
        if args.calc_cmd == "list":
            print(json.dumps([{"name": t["name"], "description": t["description"]} for t in TOOL_DEFINITIONS], indent=2))
            return
        if args.calc_cmd == "eval":
            res = dispatch_calc("eval", {"expr": args.expr})
        else:
            res = dispatch_calc(args.op, json.loads(args.payload))
        print(json.dumps(res, indent=2))
        return

    if args.group == "ledger":
        lc = args.led_cmd
        if lc == "init":
            res = init_ledger(args.db, args.template)
        elif lc == "post":
            res = post_entry(args.db, args.date, args.fund, args.desc, json.loads(args.lines), args.ref)
        elif lc == "reverse":
            res = reverse_entry(args.db, args.entry_id, args.date, args.reason)
        elif lc == "budget":
            res = post_budget(args.db, args.date, args.fund, args.est_rev, args.approp, args.ref)
        elif lc == "encumber":
            res = encumber(args.db, args.date, args.fund, args.amount, args.po, args.desc)
        elif lc == "liquidate":
            res = liquidate_encumbrance(args.db, args.date, args.fund, args.encumbered, args.actual, args.exp_acct, args.po, args.desc, args.ap_acct)
        elif lc == "budget-vs-actual":
            res = budget_vs_actual(args.db, args.fund, args.start_date, args.end_date)
        elif lc == "trial-balance":
            res = trial_balance(args.db, args.fund, args.as_of, args.include_budgetary)
        elif lc == "gasb34-bridge":
            res = gasb34_bridge_from_ledger(args.db, args.depreciation, args.prior_unavail, args.start_date, args.end_date)
        elif lc == "verify-chain":
            res = verify_chain(args.db)
        elif lc == "export":
            if args.format == "beancount":
                sys.stdout.write(export_beancount(args.db, args.fund))
            elif args.format == "csv":
                sys.stdout.write(export_csv(args.db, args.fund))
            else:
                sys.stdout.write(export_trial_balance_md(args.db, args.fund, args.as_of))
            return
        else:
            sys.exit(2)
        print(json.dumps(res, indent=2))
        return

    if args.group == "rag":
        rc = args.rag_cmd
        if rc == "search":
            res = search_index(args.query, db_path=args.db, top_k=args.top, domain=args.domain)
        elif rc == "ingest":
            res = [ingest_path(args.db, Path(pth).expanduser(), domain=args.domain) for pth in args.paths]
        elif rc == "fetch-public":
            res = fetch_public_corpus(db_path=args.db, html_only=args.html_only)
        elif rc == "stats":
            res = rag_stats(args.db)
        else:
            sys.exit(2)
        print(json.dumps(res, indent=2))
        return

    if args.group == "audit":
        if args.aud_cmd == "bank-csv":
            txt = args.csv_file.expanduser().read_text(encoding="utf-8-sig")
            res = audit_bank_csv(
                txt,
                opening_balance=args.opening,
                closing_balance=args.closing,
                large_round_threshold=args.round_threshold,
                csv_preset=args.preset,
            )
        else:
            if args.csv_file:
                txt = args.csv_file.expanduser().read_text(encoding="utf-8-sig")
                res = audit_gl_anomalies(csv_text=txt, round_dollar_threshold=args.round_threshold)
            else:
                res = audit_gl_anomalies(db_path=args.db, round_dollar_threshold=args.round_threshold)
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
