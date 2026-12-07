"""
LocalCPA Opt-In Zero-Screen / Headless SMB Agent MCP Module & Streamable HTTP Server.

Design & Security Guarantees:
- Zero third-party dependencies (100% pure Python stdlib).
- 22 typed SMB Agent MCP tools organized in 3 explicit safety tiers:
    * Tier A (`SMB_AGENT_READ_TOOLS`): strictly read-only inspection, matching, recon preview, reports.
    * Tier B (`SMB_AGENT_DRAFT_TOOLS`): workspace/account setup, staged feed/receipt intake,
      vendor upsert, review triage, draft recon, confined CPA `.zip` binder export.
      NEVER directly posts to the immutable Schema v2 General Ledger.
    * Tier C (`SMB_AGENT_FINALIZE_TOOLS`): irreversible GL posting, reviewer sign-off,
      reconciliation finalization, period locks, and sign-off policy changes.
      BLOCKED with `PermissionError` unless `allow_ledger_writes=True`
      (`--allow-direct-post` / `LOCAL_CPA_MCP_ALLOW_WRITES=1`).
- Exact integer-cent enforcement: rejects `bool` and `float` on all `*_cents` and ID fields.
- Strict path confinement:
    * Any `file_path` intake is strictly confined under `inbox_dir.resolve()` via `Path.relative_to()`.
      Arbitrary host paths are refused, and `file_path` is disabled entirely when `inbox_dir is None`.
    * `smb_export_packet` output is ALWAYS confined inside `books/<slug>/exports/`.
- Streamable HTTP MCP transport (`POST /mcp`, `DELETE /mcp`, `GET /health`):
    * Refuses binding to non-loopback hosts unless `allow_lan=True` AND a non-empty `bearer_token` is set.
    * Constant-time `hmac.compare_digest` Bearer auth when `bearer_token` is configured.
    * `Origin` header validation (allows omitted Origin for CLI/agents and loopback Origins; blocks
      cross-site browser Origins with HTTP `403`).
    * 35 MiB request body cap (HTTP `413` on oversized requests).
    * Supports JSON-RPC 2.0 single objects, batch arrays, MCP `2024-11-05` & `2025-03-26`,
      prompts (`smb_zero_screen_close_prompt`), and resources (`localcpa://skills/zero-screen-close`).
"""
from __future__ import annotations

import base64
import binascii
from collections import OrderedDict
import hmac
import ipaddress
import json
import re
import secrets
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence

from . import __version__
from .calc import to_bool
from .client_qa import import_client_answers, list_client_qa_history, promote_client_answer_to_rule
from .ledger import verify_chain
from .mcp_server import (
    MCP_TOOLS,
    SERVER_INFO,
    handle_tool_call as handle_core_tool_call,
    load_system_prompt,
)
from .packet import (
    _render_1099_csv,
    _render_balance_sheet_md,
    _render_cash_flow_md,
    _render_entity_lead_sheet_md,
    _render_pnl_md,
    build_year_end_packet,
    get_close_readiness,
)
from .pdf_intake import import_bank_pdf
from .receipts import (
    DEFAULT_MATCH_WINDOW_DAYS,
    MAX_RECEIPT_BYTES,
    attach_receipt,
    list_receipts,
    match_receipts,
)
from .reconcile import (
    compute_reconciliation,
    finalize_reconciliation,
    save_draft_reconciliation,
)
from .reports import (
    balance_sheet,
    cash_flow_direct,
    entity_lead_sheet,
    estimate_1040_es_safe_harbor,
    firm_overview_dashboard,
    general_ledger_detail,
    profit_and_loss,
)
from .review import (
    VALID_REVIEW_STATUSES,
    VALID_RULE_SCOPES,
    VALID_TAX_CLASSIFICATIONS,
    VALID_W9_STATUSES,
    approve_transactions,
    exclude_duplicate,
    flag_ask_client,
    get_review_queue,
    import_ask_client_answers,
    list_rules,
    list_vendors,
    mark_owner_draw,
    mark_transfer,
    post_ready_transactions,
    resolve_client_answer,
    signoff_review_transactions,
    split_transaction,
    upsert_vendor,
)
from .roll_forward import roll_forward_workspace
from .schema_smb import (
    VALID_PERIOD_LOCK_EVENTS,
    get_active_period_lock,
    get_workspace_policy,
    has_smb_schema,
    set_period_lock,
    set_workspace_policy,
)
from .smb_chat_tools import seed_demo_workspace
from .smb_intake import import_bank_csv, import_bank_feed_json, list_import_batches
from .tax_1099 import compute_1099_nec_worksheet, export_ask_client_sheet
from .workspaces import (
    VALID_BANK_KINDS,
    VALID_FILING_STATUSES,
    VALID_SIGN_CONVENTIONS,
    _UNSET,
    add_bank_account,
    add_est_tax_payment,
    create_workspace,
    get_tax_profile,
    get_workspace,
    list_bank_accounts,
    list_workspaces,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
    upsert_tax_profile,
    validate_workspace_slug,
)
from .xlsx_export import export_workpapers_xlsx

# =============================================================================
# Constants & Safety Tiers
# =============================================================================

SUPPORTED_MCP_PROTOCOL_VERSIONS: FrozenSet[str] = frozenset({"2024-11-05", "2025-03-26"})
DEFAULT_HTTP_PROTOCOL_VERSION = "2025-03-26"
MAX_HTTP_BODY_BYTES = 35 * 1024 * 1024  # 35 MiB (covers 25 MiB base64 receipt + JSON framing)
MAX_FEED_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB cap for confined inbox feed files

VALID_MCP_PROFILES: FrozenSet[str] = frozenset({"core", "smb-agent", "full"})
VALID_REPORT_TYPES: FrozenSet[str] = frozenset(
    {
        "lead_sheet",
        "pnl",
        "balance_sheet",
        "cash_flow",
        "1099_nec",
        "1040_es",
        "tax_profile",
        "ask_client_sheet",
        "gl_detail",
    }
)
VALID_TRIAGE_ACTIONS: FrozenSet[str] = frozenset(
    {
        "approve",
        "owner_draw",
        "transfer",
        "split",
        "ask_client",
        "resolve_answer",
        "import_client_answers",
        "exclude_duplicate",
    }
)

ZERO_SCREEN_PROMPT_NAME = "smb_zero_screen_close_prompt"
ZERO_SCREEN_SKILL_URI = "localcpa://skills/zero-screen-close"

# Safety Tier A: Strictly Read-Only Tools
SMB_AGENT_READ_TOOLS: FrozenSet[str] = frozenset(
    {
        "smb_list_workspaces",
        "smb_workspace_status",
        "smb_review_queue",
        "smb_list_vendors",
        "smb_list_rules",
        "smb_list_receipts",
        "smb_match_receipts",
        "smb_reconcile_preview",
        "smb_reports",
    }
)

# Safety Tier B: Staged / Draft Mutations (allowed in safe SMB agent mode; never directly posts to GL)
SMB_AGENT_DRAFT_TOOLS: FrozenSet[str] = frozenset(
    {
        "smb_create_workspace",
        "smb_add_bank_account",
        "smb_import_feed",
        "smb_attach_receipt",
        "smb_upsert_vendor",
        "smb_triage_transactions",
        "smb_import_client_answers",
        "smb_promote_qa_rule",
        "smb_save_draft_reconciliation",
        "smb_export_packet",
    }
)

# Safety Tier C: Irreversible GL Posting, Sign-Off, Final Close, Locks & Policy
# BLOCKED unless allow_ledger_writes=True (--allow-direct-post / LOCAL_CPA_MCP_ALLOW_WRITES=1)
SMB_AGENT_FINALIZE_TOOLS: FrozenSet[str] = frozenset(
    {
        "smb_signoff_review",
        "smb_post_ready",
        "smb_finalize_reconciliation",
        "smb_lock_period",
        "smb_set_policy",
        "smb_roll_forward",
    }
)

SMB_AGENT_TOOL_NAMES: FrozenSet[str] = (
    SMB_AGENT_READ_TOOLS | SMB_AGENT_DRAFT_TOOLS | SMB_AGENT_FINALIZE_TOOLS
)

# =============================================================================
# Tool Definitions (`SMB_AGENT_MCP_TOOLS`)
# =============================================================================

_TIER_A_TOOL_DEFS: List[Dict[str, Any]] = [
    {
        "name": "smb_list_workspaces",
        "description": "[Tier A · Read-Only] List all registered client workspaces and firm-wide health counts (needs_review, ready_unposted, ask_client, unreconciled batches, missing W-9s, hash chain validity).",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_workspace_status",
        "description": "[Tier A · Read-Only] Return full workspace metadata, bank/card accounts, import batches, close readiness verdict/blockers, active period lock, two-step sign-off policy, and cryptographic ledger verify_chain result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Validated client workspace slug."},
                "tax_year": {"type": "integer", "description": "Optional tax year for close readiness (defaults to workspace tax_year)."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_review_queue",
        "description": "[Tier A · Read-Only] Return the payee-grouped transaction review queue with counts by status, guardrail flags, $2,500 de minimis flags, transfer pairings, and sign-off status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "status_filter": {
                    "type": "string",
                    "enum": ["needs_review", "ready", "ask_client", "posted", "excluded_dup", "all"],
                    "description": "Optional status filter (omit or 'all' for all statuses).",
                },
                "bank_account_id": {"type": "integer", "description": "Optional bank_account_id filter."},
                "compact": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, omits verbose per-transaction arrays and keeps concise payee-group summaries.",
                },
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_list_vendors",
        "description": "[Tier A · Read-Only] List all client vendors, tax classifications, W-9 status, TIN last-4, default GL accounts, and normalized payee aliases.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_list_rules",
        "description": "[Tier A · Read-Only] List client-specific categorization rules and optionally firm-wide shared rules.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "include_firm": {"type": "boolean", "default": True, "description": "Include firm-wide shared rules (default true)."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_list_receipts",
        "description": "[Tier A · Read-Only] List uploaded receipt attachments for a client workspace, optionally filtered by bank_txn_id or unmatched_only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "bank_txn_id": {"type": "integer", "description": "Optional bank_txn_id filter."},
                "unmatched_only": {"type": "boolean", "default": False, "description": "Return only receipts not yet linked to a bank_txn or journal entry."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_match_receipts",
        "description": "[Tier A · Read-Only] Run deterministic exact-cent +/-window_days receipt matching for a receipt_id, ad-hoc amount_cents + receipt_date + vendor_hint, or all unmatched receipts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "receipt_id": {"type": "integer", "description": "Existing receipt attachment ID to match."},
                "amount_cents": {"type": "integer", "description": "Exact integer cents amount to match (no floats)."},
                "receipt_date": {"type": "string", "description": "Receipt date YYYY-MM-DD."},
                "vendor_hint": {"type": "string", "default": "", "description": "Optional merchant/vendor hint for tie-breaking."},
                "window_days": {"type": "integer", "default": DEFAULT_MATCH_WINDOW_DAYS, "description": "Date window +/- days (0..90, default 7)."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_reconcile_preview",
        "description": "[Tier A · Read-Only] Preview statement-to-GL reconciliation in exact integer cents, returning variance_cents, unposted_txn_count, chain_valid, and can_finalize without mutating state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "bank_account_id": {"type": "integer", "description": "Bank or credit-card account ID."},
                "period_start": {"type": "string", "description": "Statement period start YYYY-MM-DD."},
                "period_end": {"type": "string", "description": "Statement period end YYYY-MM-DD."},
                "opening_cents": {"type": "integer", "description": "Statement opening balance in exact integer cents."},
                "closing_cents": {"type": "integer", "description": "Statement closing balance in exact integer cents."},
                "batch_id": {"type": "integer", "description": "Optional import_batch ID."},
            },
            "required": ["slug", "bank_account_id", "period_start", "period_end", "opening_cents", "closing_cents"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_reports",
        "description": "[Tier A · Read-Only] Unified deterministic financial & tax workpaper report tool supporting lead_sheet (Schedule C/1120-S/1065/Schedule E), pnl, balance_sheet, cash_flow, 1099_nec, 1040_es, ask_client_sheet, and gl_detail.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "report_type": {
                    "type": "string",
                    "enum": [
                        "lead_sheet",
                        "pnl",
                        "balance_sheet",
                        "cash_flow",
                        "1099_nec",
                        "1040_es",
                        "tax_profile",
                        "ask_client_sheet",
                        "gl_detail",
                    ],
                },
                "tax_year": {"type": "integer", "description": "Tax year (defaults to workspace tax_year or 2026)."},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD (for pnl, cash_flow, gl_detail)."},
                "end_date": {"type": "string", "description": "End date YYYY-MM-DD (for pnl, cash_flow, gl_detail)."},
                "as_of": {"type": "string", "description": "As-of date YYYY-MM-DD (for balance_sheet)."},
                "account_code": {"type": "string", "description": "Optional GL account code filter (for gl_detail)."},
                "tax_line": {"type": "string", "description": "Optional tax_line filter (for gl_detail)."},
                "fund_code": {"type": "string", "description": "Optional fund_code filter."},
                "annualization_factor": {"type": "string", "description": "Optional Decimal string annualization factor for 1040_es (default '1')."},
                "format": {
                    "type": "string",
                    "enum": ["json", "markdown", "md", "csv"],
                    "description": "Output format (default 'json', or 'markdown' for ask_client_sheet).",
                },
            },
            "required": ["slug", "report_type"],
            "additionalProperties": False,
        },
    },
]

_TIER_B_TOOL_DEFS: List[Dict[str, Any]] = [
    {
        "name": "smb_create_workspace",
        "description": "[Tier B · Staged Setup] Create an isolated 0600-permissioned client workspace (books/<slug>/books.sqlite), or seed the self-contained Apex Plumbing demo workspace when seed_demo=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Lowercase slug ^[a-z0-9][a-z0-9_-]{0,62}$ (defaults to 'apex-plumbing-demo' when seed_demo=true)."},
                "display_name": {"type": "string", "description": "Client display name (required unless seed_demo=true)."},
                "template": {
                    "type": "string",
                    "enum": [
                        "schedule-c-cash",
                        "s-corp-1120s",
                        "partnership-1065",
                        "schedule-e-rental",
                        "commercial",
                        "gasb-municipal",
                    ],
                    "default": "schedule-c-cash",
                },
                "tax_year": {"type": "integer", "default": 2026},
                "filing_status": {"type": "string", "enum": sorted(VALID_FILING_STATUSES), "default": "single"},
                "industry": {"type": "string", "default": ""},
                "ein_last4": {"type": "string", "default": "", "description": "Optional last 4 digits of EIN only (never full EIN/SSN)."},
                "fiscal_year_start": {"type": "string", "description": "Optional non-calendar fiscal year start date YYYY-MM-DD."},
                "fiscal_year_end": {"type": "string", "description": "Optional non-calendar fiscal year end date YYYY-MM-DD."},
                "seed_demo": {"type": "boolean", "default": False, "description": "When true, seeds the realistic Apex Plumbing & Drain LLC demo workspace."},
                "overwrite": {"type": "boolean", "default": False, "description": "Only for seed_demo=true: replace existing demo workspace if present."},
                "auto_post_core": {"type": "boolean", "default": True, "description": "Only for seed_demo=true: post baseline demo entries while leaving Q4 exceptions open."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_add_bank_account",
        "description": "[Tier B · Staged Setup] Register a checking, savings, or credit_card account in a client workspace using exact integer opening_balance_cents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "account_code": {"type": "string", "description": "GL account code (e.g. '1010', '2110')."},
                "account_name": {"type": "string", "description": "Display name for the GL/bank account."},
                "institution": {"type": "string", "default": ""},
                "last4": {"type": "string", "default": "", "description": "Optional last 4 digits of account/card."},
                "kind": {"type": "string", "enum": sorted(VALID_BANK_KINDS), "default": "checking"},
                "sign_convention": {"type": "string", "enum": sorted(VALID_SIGN_CONVENTIONS), "default": "positive_inflow"},
                "opening_balance_cents": {"type": "integer", "default": 0, "description": "Exact integer cents (no floats or booleans)."},
                "opening_date": {"type": "string", "description": "YYYY-MM-DD (required when opening_balance_cents != 0)."},
            },
            "required": ["slug", "account_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_import_feed",
        "description": "[Tier B · Staged Intake] Ingest bank/card transactions into staging (bank_txns + txn_review; never posts directly to GL) from EITHER structured JSON transactions[], raw csv_text, OR a file_path strictly confined inside inbox_dir. Verifies exact integer-cent opening + sum == closing tie-outs and runs deterministic guardrails/waterfall.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "bank_account_id": {"type": "integer", "description": "Target bank_account_id."},
                "transactions": {
                    "type": "array",
                    "description": "Structured JSON feed rows (e.g., from Plaid/Teller/agent extractor) routed to import_bank_feed_json.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string", "description": "ISO YYYY-MM-DD transaction date."},
                            "txn_date": {"type": "string", "description": "Alias for date (YYYY-MM-DD)."},
                            "description": {"type": "string", "description": "Raw bank/card statement description."},
                            "raw_description": {"type": "string"},
                            "signed_cents": {"type": "integer", "description": "Exact integer cents (+inflow, -outflow)."},
                            "amount_cents": {"type": "integer"},
                            "amount": {"type": "string", "description": "Exact decimal dollar string (never float)."},
                            "merchant_name": {"type": "string"},
                            "pending": {"type": "boolean"},
                            "external_id": {"type": "string"},
                        },
                    },
                },
                "csv_text": {"type": "string", "description": "Raw UTF-8 CSV statement text routed to import_bank_csv."},
                "file_path": {"type": "string", "description": "CSV or JSON file path strictly inside configured inbox_dir (arbitrary host paths are rejected)."},
                "opening_balance_cents": {"type": "integer", "description": "Exact integer cents statement opening balance."},
                "closing_balance_cents": {"type": "integer", "description": "Exact integer cents statement closing balance."},
                "period_start": {"type": "string", "description": "Optional YYYY-MM-DD statement start."},
                "period_end": {"type": "string", "description": "Optional YYYY-MM-DD statement end."},
                "csv_preset": {"type": "string", "default": "auto", "description": "Bank CSV preset (e.g. 'auto', 'chase', 'amex', 'bofa', 'wells_fargo', 'mercury', 'stripe')."},
                "source_name": {"type": "string", "description": "Logical source filename/label for structured feeds."},
                "filename": {"type": "string", "description": "Filename for CSV/JSON source_documents audit trail."},
                "column_map": {"type": "object", "description": "Optional explicit CSV header column mapping."},
                "run_transfer_pairing": {"type": "boolean", "default": True},
            },
            "required": ["slug", "bank_account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_attach_receipt",
        "description": "[Tier B · Staged Intake] Attach a PDF/PNG/JPEG receipt via file_base64 + filename, a confined inbox_dir file_path, or link an existing receipt_id to a bank_txn_id/entry_id. Optional auto_match runs deterministic exact-cent matching and optionally links when a unique candidate exists (link_if_unique=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "file_base64": {"type": "string", "description": "Base64-encoded PDF, PNG, or JPEG bytes (<= 25 MiB decoded)."},
                "filename": {"type": "string", "description": "Filename for the receipt (e.g. 'home_depot_2026-04-02.pdf')."},
                "file_path": {"type": "string", "description": "Receipt path strictly confined inside configured inbox_dir."},
                "receipt_id": {"type": "integer", "description": "Existing receipt_id to link (metadata-only, without re-uploading bytes)."},
                "bank_txn_id": {"type": "integer", "description": "Optional target bank_txn_id to link."},
                "entry_id": {"type": "integer", "description": "Optional target posted journal entry_id to link."},
                "amount_cents": {"type": "integer", "description": "Receipt total in exact integer cents."},
                "receipt_date": {"type": "string", "description": "Receipt date YYYY-MM-DD."},
                "vendor_hint": {"type": "string", "default": ""},
                "note": {"type": "string", "default": ""},
                "auto_match": {"type": "boolean", "default": False, "description": "Run deterministic exact-cent matching after storing the receipt."},
                "link_if_unique": {"type": "boolean", "default": False, "description": "When auto_match=true and exactly 1 exact-cent candidate matches, link automatically."},
                "window_days": {"type": "integer", "default": DEFAULT_MATCH_WINDOW_DAYS, "description": "Date window +/- days for auto_match (0..90, default 7)."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_upsert_vendor",
        "description": "[Tier B · Staged Metadata] Create or update a client vendor with 1099 tax classification, W-9 status, TIN last-4, legal/medical override, default account, and payee aliases.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "name": {"type": "string", "description": "Vendor legal or DBA name."},
                "tax_classification": {"type": "string", "enum": sorted(VALID_TAX_CLASSIFICATIONS), "default": "unknown"},
                "w9_status": {"type": "string", "enum": sorted(VALID_W9_STATUSES), "default": "missing"},
                "w9_document_id": {"type": "integer"},
                "tin_last4": {"type": "string", "default": "", "description": "Last 4 digits of TIN/EIN only (never full SSN/EIN)."},
                "is_legal_or_medical": {"type": "boolean", "default": False},
                "default_account_code": {"type": "string"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string", "default": ""},
            },
            "required": ["slug", "name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_triage_transactions",
        "description": "[Tier B · Staged Review] Triage unposted transactions in staging (approve, owner_draw, transfer, split, ask_client, resolve_answer, exclude_duplicate). Preserves LocalCPA's auto-approve blocklist and exact-cent algebraic split validation; never posts to GL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "action": {
                    "type": "string",
                    "enum": [
                        "approve",
                        "owner_draw",
                        "transfer",
                        "split",
                        "ask_client",
                        "resolve_answer",
                        "import_client_answers",
                        "exclude_duplicate",
                    ],
                },
                "bank_txn_ids": {"type": "array", "items": {"type": "integer"}, "description": "List of bank_txn IDs (for approve, owner_draw, ask_client, exclude_duplicate)."},
                "bank_txn_id": {"type": "integer", "description": "Single bank_txn ID (for transfer, split, resolve_answer, or single-item actions)."},
                "target_account_code": {"type": "string", "description": "Target GL account code (required for approve, optional for resolve_answer)."},
                "vendor_id": {"type": "integer", "description": "Optional vendor_id link."},
                "create_rule": {"type": "boolean", "default": False, "description": "For approve: save a reusable categorization rule."},
                "rule_scope": {"type": "string", "enum": sorted(VALID_RULE_SCOPES), "default": "client"},
                "auto_approve_rule": {"type": "boolean", "default": False, "description": "For create_rule=true: rejected for blocklisted/ambiguous payees."},
                "rule_pattern": {"type": "string", "description": "Optional explicit rule match pattern."},
                "paired_bank_txn_id": {"type": "integer", "description": "For transfer: optional counterpart bank_txn_id on a distinct account."},
                "splits": {
                    "type": "array",
                    "description": "For split: >=2 split items whose integer signed_cents sum exactly to bank_txn.signed_cents.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "account_code": {"type": "string"},
                            "signed_cents": {"type": "integer"},
                            "memo": {"type": "string"},
                            "vendor_id": {"type": "integer"},
                        },
                        "required": ["account_code", "signed_cents"],
                    },
                },
                "question": {"type": "string", "description": "Required for ask_client."},
                "answer": {"type": "string", "description": "Required for resolve_answer."},
                "csv_text": {"type": "string", "description": "For import_client_answers: CSV text exported from ask_client_sheet with client answers filled in."},
                "file_path": {"type": "string", "description": "For import_client_answers: CSV file path strictly inside inbox_dir."},
                "answers": {
                    "type": "array",
                    "description": "For import_client_answers: array of {bank_txn_id, answer, target_account_code?, vendor_id?} objects.",
                    "items": {"type": "object"},
                },
                "reason": {"type": "string", "description": "Required for exclude_duplicate."},
                "actor": {"type": "string", "default": "agent", "description": "Audit trail actor attribution (default 'agent')."},
            },
            "required": ["slug", "action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_import_client_answers",
        "description": "[Tier B · Staged Review] Import answered client Q&A CSV (via csv_content/csv_text or inbox-confined file_path), attach answers to txn_review notes, record durable client_qa history, and apply optional valid suggested_account_hint without ever auto-posting to GL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "csv_content": {"type": "string", "description": "Answered client Q&A CSV content."},
                "csv_text": {"type": "string", "description": "Alias for csv_content."},
                "file_path": {"type": "string", "description": "CSV file path strictly inside inbox_dir."},
                "source_filename": {"type": "string", "default": "client_answers.csv", "description": "Logical source filename recorded in client_qa history."},
                "actor": {"type": "string", "default": "agent", "description": "Audit trail actor attribution (default 'agent')."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_promote_qa_rule",
        "description": "[Tier B · Staged Rule] Promote a persisted client_qa answer into a reusable client-specific categorization rule in rules (auto_approve=false) and link client_qa.promoted_rule_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "qa_id": {"type": "integer", "description": "Persisted client_qa row ID."},
                "account_code": {"type": "string", "description": "Valid GL account code in the workspace COA."},
                "actor": {"type": "string", "default": "agent", "description": "Audit trail actor attribution (default 'agent')."},
            },
            "required": ["slug", "qa_id", "account_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_save_draft_reconciliation",
        "description": "[Tier B · Staged Draft] Save or update a mutable draft statement reconciliation in recon_statements without freezing it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "bank_account_id": {"type": "integer"},
                "period_start": {"type": "string", "description": "YYYY-MM-DD"},
                "period_end": {"type": "string", "description": "YYYY-MM-DD"},
                "opening_cents": {"type": "integer", "description": "Exact integer cents."},
                "closing_cents": {"type": "integer", "description": "Exact integer cents."},
                "batch_id": {"type": "integer"},
                "prepared_by": {"type": "string", "description": "Preparer attribution (defaults to actor or 'agent')."},
                "actor": {"type": "string", "default": "agent"},
                "note": {"type": "string", "default": ""},
            },
            "required": ["slug", "bank_account_id", "period_start", "period_end", "opening_cents", "closing_cents"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_export_packet",
        "description": "[Tier B · Confined Export] Build the deterministic Year-End CPA Workpaper Packet (.zip + 10_WORKPAPERS.xlsx + SHA-256 MANIFEST.json) or standalone .xlsx workbook strictly confined inside books/<slug>/exports/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "tax_year": {"type": "integer", "description": "Tax year (defaults to workspace tax_year or 2026)."},
                "format": {"type": "string", "enum": ["zip", "xlsx"], "default": "zip", "description": "Export full .zip binder (default, includes 10_WORKPAPERS.xlsx) or standalone .xlsx workbook."},
                "require_ready": {"type": "boolean", "default": False, "description": "When true, raises an error if any open close blockers remain."},
                "filename": {"type": "string", "description": "Optional .zip/.xlsx basename strictly inside books/<slug>/exports/ (no path separators)."},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
]

_TIER_C_TOOL_DEFS: List[Dict[str, Any]] = [
    {
        "name": "smb_signoff_review",
        "description": "[Tier C · Requires allow_ledger_writes] Record independent two-step Reviewer sign-off on 'ready' transactions (enforces reviewer != preparer segregation of duties).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "bank_txn_ids": {"type": "array", "items": {"type": "integer"}, "description": "List of 'ready' bank_txn IDs to sign off."},
                "bank_txn_id": {"type": "integer", "description": "Single 'ready' bank_txn ID (alternative to bank_txn_ids)."},
                "reviewer": {"type": "string", "description": "Independent reviewer name (must differ from prepared_by)."},
                "note": {"type": "string", "default": ""},
            },
            "required": ["slug", "reviewer"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_post_ready",
        "description": "[Tier C · Requires allow_ledger_writes] Atomically post approved 'ready' staged transactions to the immutable SHA-256 hash-chained Schema v2 General Ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "batch_id": {"type": "integer", "description": "Optional import_batch filter."},
                "bank_txn_ids": {"type": "array", "items": {"type": "integer"}, "description": "Optional explicit list of 'ready' bank_txn IDs."},
                "actor": {"type": "string", "default": "cpa"},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_finalize_reconciliation",
        "description": "[Tier C · Requires allow_ledger_writes] Permanently finalize and freeze a statement reconciliation bound to verified ledger head_hash. Refuses unless variance_cents == 0, unposted_txn_count == 0, and hash chain is valid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "bank_account_id": {"type": "integer"},
                "period_start": {"type": "string", "description": "YYYY-MM-DD"},
                "period_end": {"type": "string", "description": "YYYY-MM-DD"},
                "opening_cents": {"type": "integer", "description": "Exact integer cents."},
                "closing_cents": {"type": "integer", "description": "Exact integer cents."},
                "batch_id": {"type": "integer"},
                "reconciled_by": {"type": "string", "description": "Finalizing CPA name (defaults to actor or 'cpa')."},
                "actor": {"type": "string", "default": "cpa"},
                "note": {"type": "string", "default": ""},
            },
            "required": ["slug", "bank_account_id", "period_start", "period_end", "opening_cents", "closing_cents"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_lock_period",
        "description": "[Tier C · Requires allow_ledger_writes] Append an immutable soft_lock, hard_lock, or reopen period lock event bound to the trial balance SHA-256 digest and ledger head_hash.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "event_type": {"type": "string", "enum": sorted(VALID_PERIOD_LOCK_EVENTS)},
                "lock_through_date": {"type": "string", "description": "YYYY-MM-DD"},
                "reason": {"type": "string", "description": "Mandatory audit reason for lock/reopen event."},
                "actor": {"type": "string", "default": "cpa"},
            },
            "required": ["slug", "event_type", "lock_through_date", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_set_policy",
        "description": "[Tier C · Requires allow_ledger_writes] Configure workspace sign-off policy (`require_two_step_signoff`), client `tax_profile` (`is_sstb`, `prior_year_tax_cents`, `prior_year_agi_cents`, `w2_wages_cents`, `filing_status`), or `est_tax_payment`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Client workspace slug."},
                "require_two_step_signoff": {"type": "boolean"},
                "tax_year": {"type": "integer"},
                "filing_status": {"type": "string", "enum": sorted(VALID_FILING_STATUSES)},
                "prior_year_tax_cents": {"type": "integer"},
                "prior_year_agi_cents": {"type": "integer"},
                "w2_wages_cents": {"type": "integer"},
                "is_sstb": {"type": ["boolean", "null"]},
                "est_tax_payment": {
                    "type": "object",
                    "properties": {
                        "quarter": {"type": "integer", "enum": [1, 2, 3, 4]},
                        "paid_date": {"type": "string"},
                        "amount_cents": {"type": "integer"},
                        "jurisdiction": {"type": "string", "default": "federal"},
                        "reference": {"type": "string", "default": ""},
                    },
                    "required": ["quarter", "paid_date", "amount_cents"],
                },
                "actor": {"type": "string", "default": "cpa"},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    },
    {
        "name": "smb_roll_forward",
        "description": "[Tier C · Requires allow_ledger_writes] Deterministically roll forward a verified prior-year client workspace into a new target-year workspace, carrying forward custom COA, bank accounts, vendors, active rules, and client Q&A history, shifting non-calendar fiscal years by +1 year, and posting a balanced opening balance journal entry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_slug": {"type": "string", "description": "Source client workspace slug to roll forward from."},
                "slug": {"type": "string", "description": "Alias for source_slug."},
                "target_slug": {"type": "string", "description": "Optional target workspace slug (defaults to <source>-ty<target_tax_year>)."},
                "target_tax_year": {"type": "integer", "description": "Optional target tax year (defaults to source tax_year + 1)."},
                "fiscal_year_start": {"type": "string", "description": "Optional target fiscal year start date YYYY-MM-DD."},
                "fiscal_year_end": {"type": "string", "description": "Optional target fiscal year end date YYYY-MM-DD."},
                "actor": {"type": "string", "default": "cpa"},
                "require_closed": {"type": "boolean", "default": False, "description": "When true, require an active soft_lock or hard_lock through source fiscal_year_end."},
            },
            "additionalProperties": False,
        },
    },
]

SMB_AGENT_MCP_TOOLS: List[Dict[str, Any]] = (
    _TIER_A_TOOL_DEFS + _TIER_B_TOOL_DEFS + _TIER_C_TOOL_DEFS
)

# =============================================================================
# MCP Prompts & Resources (Zero-Screen Agent Playbook)
# =============================================================================

BUILTIN_ZERO_SCREEN_PLAYBOOK = """# LocalCPA Zero-Screen Autonomous Agent Close Playbook

You are operating LocalCPA in **Zero-Screen / Headless SMB Agent Mode** over MCP.
LocalCPA is the deterministic, exact-integer-cent, append-only SQLite write-up and
CPA workpaper engine for Small Business CPAs (`IRC § 7216`-safe, local-first).

## Non-Negotiable Rules & Compliance Guardrails

1. **`IRC § 7216` Cloud-Disclosure Reminder:**
   - Under `IRC § 7216` and `Treas. Reg. § 301.7216-1(b)(5)`, disclosing identifiable
     client Tax Return Information (bank statements, EINs, SSNs, W-9s, trial balances)
     to a third-party cloud LLM requires standalone written taxpayer consent
     (`Rev. Proc. 2013-14`).
   - Always remind the CPA before sending real client PII through a hosted model, or
     run against a local loopback LLM (`127.0.0.1`).
2. **Exact Integer Cents Only (Zero Mental Math):**
   - Pass exact integer cents (`*_cents`) to every tool — NEVER floats or booleans.
   - Delegate all tie-outs, M-1 bridges, 1099-NEC thresholds, 1040-ES safe-harbor
     estimates, and financial statements to deterministic LocalCPA tools.
3. **Three-Tier Safety Boundary (Human-in-the-Loop Close):**
   - **Tier A (Read-Only):** Always safe (`smb_list_workspaces`, `smb_workspace_status`,
     `smb_review_queue`, `smb_list_vendors`, `smb_list_rules`, `smb_list_receipts`,
     `smb_match_receipts`, `smb_reconcile_preview`, `smb_reports`).
   - **Tier B (Staged / Draft Mutations):** Allowed in safe agent mode; stages data
     without touching the immutable General Ledger (`smb_create_workspace`,
     `smb_add_bank_account`, `smb_import_feed`, `smb_attach_receipt`,
     `smb_upsert_vendor`, `smb_triage_transactions`, `smb_save_draft_reconciliation`,
     `smb_export_packet`).
   - **Tier C (Irreversible GL Posting / Final Close / Locks):** Blocked by default
     unless explicitly enabled with `--allow-direct-post` / `LOCAL_CPA_MCP_ALLOW_WRITES=1`
     (`smb_signoff_review`, `smb_post_ready`, `smb_finalize_reconciliation`,
     `smb_lock_period`, `smb_set_policy`). ALWAYS present a clear summary and obtain
     explicit human CPA approval before invoking Tier C tools.

## End-to-End Zero-Screen Close Workflow

### Step 1 — Workspace Discovery & Setup
- Call `smb_list_workspaces` to inspect existing clients and firm-wide exception totals.
- Call `smb_workspace_status(slug)` to inspect bank accounts, import batches,
  `close_readiness`, active period lock, two-step sign-off policy, and `verify_chain`.
- If onboarding a new client, use `smb_create_workspace` and `smb_add_bank_account`
  (or `smb_create_workspace(seed_demo=true)` for a sandbox rehearsal).

### Step 2 — Feed Intake & Exact `$0.00` Tie-Out
- Call `smb_import_feed` with structured `transactions[]` (from bank feed connectors),
  raw `csv_text`, or a `file_path` strictly inside the configured `inbox_dir`.
- Always provide `opening_balance_cents` and `closing_balance_cents` when available.
- Confirm `reconciled_tie_out == true` (`variance_cents == 0`) and
  `continuity_status in ("first_statement", "continuous")`. NEVER plug a variance.

### Step 3 — Receipt Attachment & Exact-Cent Matching
- Call `smb_attach_receipt` with `file_base64` + `filename` (or confined `file_path`)
  and `amount_cents` / `receipt_date` / `vendor_hint`.
- Use `auto_match=true` (and optionally `link_if_unique=true`) or `smb_match_receipts`
  to link receipts to exact-cent bank transactions within `+/-7` days.

### Step 4 — Payee-Grouped Exception Triage & 1099 / W-9 Hygiene
- Call `smb_review_queue(slug, status_filter="needs_review", compact=true)`.
- Surface high-signal CPA decisions in plain English grouped by payee:
  * **Capitalization (`>$2,500` de minimis, `Treas. Reg. § 1.263(a)-1(f)`):** Flag for
    CPA capitalize vs. expense decision.
  * **Payment Processors (`Stripe`/`Square`/`Shopify`):** Use `action="split"` to
    gross up gross sales vs. merchant fees (`IRC § 6050W` Form 1099-K alignment).
  * **Transfers & Credit Card Payments:** Use `action="transfer"` (paired across accounts
    or routed to `1099` clearing) — never double-count as income/expense.
  * **Commingled Personal Spending:** Use `action="owner_draw"` (`3200`, 0% deductible).
  * **Ambiguous Checks / P2P / Cash:** Use `action="ask_client"` with a clear question;
    once answered, call `action="resolve_answer"`.
  * **1099-NEC Contractors:** Register vendors and W-9 status via `smb_upsert_vendor`
    (never store full SSN/EIN — `tin_last4` only).
- NEVER attempt to bypass the auto-approve blocklist on multi-category retailers,
  payroll providers, loans, tax authorities, P2P payments, or transfers.

### Step 5 — `$0.00` Statement Reconciliation Preview & Draft
- Call `smb_reconcile_preview` to verify `variance_cents == 0`, `unposted_txn_count == 0`,
  and `can_finalize == true`.
- Call `smb_save_draft_reconciliation` to stage the draft reconciliation for CPA review.

### Step 6 — Financial Reports, Human Sign-Off & Immutable CPA `.zip` Binder
- Run `smb_reports` (`lead_sheet`, `pnl`, `balance_sheet`, `cash_flow`, `1099_nec`,
  `1040_es`, `ask_client_sheet`, `gl_detail`) and present exact figures to the CPA.
- When authorized (and Tier C writes are enabled), execute two-step sign-off
  (`smb_signoff_review`), GL posting (`smb_post_ready`), reconciliation finalization
  (`smb_finalize_reconciliation`), and period close (`smb_lock_period`).
- Export the immutable year-end binder via `smb_export_packet(slug, tax_year=...)`
  (confined to `books/<slug>/exports/` with SHA-256 `MANIFEST.json`).
"""


def load_zero_screen_playbook() -> str:
    """Load packaged `prompts/zero_screen_skill.md` or `skills/local-cpa-agent/SKILL.md`, else built-in."""
    candidates = (
        Path(__file__).resolve().parent / "prompts" / "zero_screen_skill.md",
        Path(__file__).resolve().parents[2] / "skills" / "local-cpa-agent" / "SKILL.md",
        Path.cwd() / "skills" / "local-cpa-agent" / "SKILL.md",
    )
    for cand in candidates:
        try:
            if cand.is_file():
                text = cand.read_text(encoding="utf-8").strip()
                if text:
                    return text
        except OSError:
            continue
    return BUILTIN_ZERO_SCREEN_PLAYBOOK


SMB_AGENT_PROMPTS: List[Dict[str, Any]] = [
    {
        "name": ZERO_SCREEN_PROMPT_NAME,
        "description": (
            "Zero-screen SMB CPA close workflow prompt (feed intake -> exact-cent receipt match -> "
            "payee exception triage -> $0.00 reconciliation -> CPA .zip binder) with IRC § 7216 "
            "disclosure guardrails and three-tier write controls."
        ),
    }
]

SMB_AGENT_RESOURCES: List[Dict[str, Any]] = [
    {
        "uri": ZERO_SCREEN_SKILL_URI,
        "name": "LocalCPA Zero-Screen Close Playbook",
        "description": "End-to-end zero-screen SMB bookkeeping, receipt matching, $0.00 tie-out, and CPA binder playbook.",
        "mimeType": "text/markdown",
    }
]


def get_smb_agent_prompt(name: str) -> Optional[Dict[str, Any]]:
    if name == ZERO_SCREEN_PROMPT_NAME:
        return {
            "description": "LocalCPA Zero-Screen SMB Agent Close Playbook",
            "messages": [
                {
                    "role": "user",
                    "content": {"type": "text", "text": load_zero_screen_playbook()},
                }
            ],
        }
    return None


def read_smb_agent_resource(uri: str) -> Optional[Dict[str, Any]]:
    if uri == ZERO_SCREEN_SKILL_URI:
        return {
            "contents": [
                {
                    "uri": ZERO_SCREEN_SKILL_URI,
                    "mimeType": "text/markdown",
                    "text": load_zero_screen_playbook(),
                }
            ]
        }
    return None


# =============================================================================
# Strict Validation & Path Confinement Helpers
# =============================================================================


def _require_exact_int(val: Any, field: str) -> int:
    """Strictly require an exact Python `int`, rejecting `bool`, `float`, `str`, and `None`."""
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(
            f"{field} must be an exact integer (booleans and floats are rejected), "
            f"got {val!r} ({type(val).__name__})."
        )
    return val


def _optional_exact_int(val: Any, field: str) -> Optional[int]:
    if val is None:
        return None
    return _require_exact_int(val, field)


def _validate_all_cents_fields(obj: Any, path: str = "") -> None:
    """Recursively ensure every non-None `*_cents` key in tool arguments is an exact integer (never bool/float)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            full = f"{path}.{k}" if path else str(k)
            if isinstance(k, str) and k.endswith("_cents") and v is not None:
                _require_exact_int(v, full)
            else:
                _validate_all_cents_fields(v, full)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _validate_all_cents_fields(item, f"{path}[{idx}]")


def _require_slug(args: Dict[str, Any]) -> str:
    raw = args.get("slug")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Missing required argument: 'slug'.")
    return validate_workspace_slug(raw.strip())


def _extract_txn_ids(args: Dict[str, Any]) -> List[int]:
    """Accept `bank_txn_ids` (list of exact ints) or single `bank_txn_id` (exact int)."""
    raw_list = args.get("bank_txn_ids")
    raw_single = args.get("bank_txn_id")
    if raw_list is not None:
        if not isinstance(raw_list, list) or not raw_list:
            raise ValueError("bank_txn_ids must be a non-empty array of integers.")
        return [_require_exact_int(x, f"bank_txn_ids[{i}]") for i, x in enumerate(raw_list)]
    if raw_single is not None:
        return [_require_exact_int(raw_single, "bank_txn_id")]
    raise ValueError("Provide either 'bank_txn_ids' or 'bank_txn_id'.")


def _extract_single_txn_id(args: Dict[str, Any]) -> int:
    if args.get("bank_txn_id") is not None:
        return _require_exact_int(args["bank_txn_id"], "bank_txn_id")
    raw_list = args.get("bank_txn_ids")
    if isinstance(raw_list, list) and len(raw_list) == 1:
        return _require_exact_int(raw_list[0], "bank_txn_ids[0]")
    raise ValueError("Provide a single integer 'bank_txn_id' for this action.")


def _resolve_confined_inbox_file(raw_path: Any, inbox_dir: Optional[Path]) -> Path:
    """
    Confine any caller-supplied `file_path` strictly inside `inbox_dir.resolve()`
    via `Path.relative_to()`. Refuses if `inbox_dir` is None or the resolved path escapes.
    """
    if inbox_dir is None:
        raise PermissionError(
            "File-path intake is disabled because no inbox_dir is configured. "
            "Pass structured JSON (`transactions`), raw `csv_text`, or `file_base64`, "
            "or start the server with an explicit --inbox-dir."
        )
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("file_path must be a non-empty string.")
    root = Path(inbox_dir).expanduser().resolve()
    cand_raw = Path(raw_path.strip()).expanduser()
    cand = cand_raw.resolve() if cand_raw.is_absolute() else (root / cand_raw).resolve()
    try:
        cand.relative_to(root)
    except ValueError as exc:
        raise PermissionError(
            f"Access denied: file_path {raw_path!r} escapes confined inbox_dir ({root})."
        ) from exc
    if not cand.is_file():
        raise FileNotFoundError(f"File not found inside inbox_dir: {raw_path!r}")
    return cand


def _resolve_confined_export_path(slug: str, raw_filename: Optional[str], data_dir: Optional[Path]) -> Optional[Path]:
    """Confine optional export filename strictly inside `books/<slug>/exports/`."""
    if raw_filename is None or str(raw_filename).strip() == "":
        return None
    if not isinstance(raw_filename, str):
        raise ValueError("filename must be a string.")
    fname = raw_filename.strip()
    if "/" in fname or "\\" in fname or ".." in fname or Path(fname).name != fname:
        raise PermissionError(
            f"Access denied: export filename {raw_filename!r} must be a plain basename inside books/{slug}/exports/."
        )
    if not fname.lower().endswith(".zip"):
        fname = f"{fname}.zip"
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    exports_root = paths.exports_dir.resolve()
    cand = (exports_root / fname).resolve()
    try:
        cand.relative_to(exports_root)
    except ValueError as exc:
        raise PermissionError(
            f"Access denied: export path {raw_filename!r} escapes books/{slug}/exports/."
        ) from exc
    return cand


def _workspace_default_tax_year(slug: str, data_dir: Optional[Path]) -> int:
    ws = get_workspace(slug, data_dir=data_dir)
    raw = ws.get("tax_year")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return 2026


# =============================================================================
# Unified SMB Agent Tool Dispatcher (`handle_smb_agent_tool_call`)
# =============================================================================


def handle_smb_agent_tool_call(
    name: str,
    args: Dict[str, Any],
    *,
    allow_ledger_writes: bool = False,
    data_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Dispatch one of the 22 SMB Agent MCP tools with strict safety-tier enforcement,
    exact integer validation on `*_cents` fields, and `inbox_dir`/`exports` path confinement.
    """
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object.")

    if name not in SMB_AGENT_TOOL_NAMES:
        raise ValueError(f"Unknown SMB agent tool: {name!r}")

    # Enforce Tier C guardrail BEFORE doing any work
    if name in SMB_AGENT_FINALIZE_TOOLS and not allow_ledger_writes:
        raise PermissionError(
            f"Tool '{name}' is blocked in safe draft-only SMB agent mode (allow_ledger_writes=False). "
            "Tier C irreversible GL posting, sign-off, reconciliation finalization, period locks, "
            "and policy updates require explicit opt-in via --allow-direct-post or "
            "LOCAL_CPA_MCP_ALLOW_WRITES=1."
        )

    # Reject bool and float anywhere on `*_cents` keys
    _validate_all_cents_fields(args)

    # -------------------------------------------------------------------------
    # Tier A — Read-Only
    # -------------------------------------------------------------------------
    if name == "smb_list_workspaces":
        workspaces = list_workspaces(data_dir=data_dir)
        dashboard = firm_overview_dashboard(data_dir=data_dir)
        return {
            "client_count": dashboard["client_count"],
            "all_chains_valid": dashboard["all_chains_valid"],
            "totals": dashboard["totals"],
            "workspaces": workspaces,
            "clients": dashboard["clients"],
        }

    if name == "smb_workspace_status":
        slug = _require_slug(args)
        ws = get_workspace(slug, data_dir=data_dir)
        paths = resolve_workspace_paths(slug, data_dir=data_dir)
        ty = _optional_exact_int(args.get("tax_year"), "tax_year")

        bank_accounts = list_bank_accounts(slug, data_dir=data_dir)
        import_batches = list_import_batches(slug, data_dir=data_dir)
        chain = verify_chain(paths.books_db)

        con = open_workspace_ledger_ro(slug, data_dir=data_dir)
        try:
            active_lock = get_active_period_lock(con)
            policy = get_workspace_policy(con)
        finally:
            con.close()

        close_readiness = get_close_readiness(slug, tax_year=ty, data_dir=data_dir)
        resolved_ty = int(close_readiness["tax_year"])

        return {
            "slug": slug,
            "tax_year": resolved_ty,
            "workspace": ws,
            "bank_accounts": bank_accounts,
            "import_batches": import_batches,
            "close_readiness": close_readiness,
            "active_period_lock": active_lock,
            "policy": policy,
            "require_two_step_signoff": bool(policy.get("require_two_step_signoff", False)),
            "verify_chain": chain,
            "chain_valid": bool(chain.get("valid")),
            "head_hash": str(chain.get("head_hash", "")),
        }

    if name == "smb_review_queue":
        slug = _require_slug(args)
        raw_status = args.get("status_filter")
        sfilter: Optional[str] = None
        if raw_status is not None and str(raw_status).strip():
            sf = str(raw_status).strip().lower()
            if sf != "all":
                if sf not in VALID_REVIEW_STATUSES:
                    raise ValueError(
                        f"Invalid status_filter {raw_status!r}. Choose from: {sorted(VALID_REVIEW_STATUSES)} or 'all'."
                    )
                sfilter = sf
        ba_id = _optional_exact_int(args.get("bank_account_id"), "bank_account_id")
        compact = to_bool(args.get("compact", False))

        queue = get_review_queue(
            slug,
            status_filter=sfilter,
            bank_account_id=ba_id,
            data_dir=data_dir,
        )
        if not compact:
            return {"slug": slug, "compact": False, **queue}

        compact_groups: List[Dict[str, Any]] = []
        for g in queue.get("groups") or []:
            sample_txns = [
                {
                    "bank_txn_id": t["bank_txn_id"],
                    "txn_date": t["txn_date"],
                    "signed_cents": t["signed_cents"],
                    "raw_description": t["raw_description"],
                    "client_question": t["client_question"],
                }
                for t in (g.get("transactions") or [])[:3]
            ]
            compact_groups.append(
                {
                    "norm_payee": g["norm_payee"],
                    "status": g["status"],
                    "txn_count": g["txn_count"],
                    "net_cents": g["net_cents"],
                    "total_abs_cents": g["total_abs_cents"],
                    "bank_txn_ids": g["bank_txn_ids"],
                    "suggested_account_code": g["suggested_account_code"],
                    "suggestion_source": g["suggestion_source"],
                    "confidence": g["confidence"],
                    "reason": g["reason"],
                    "guardrail_flags": g["guardrail_flags"],
                    "has_de_minimis_flag": g["has_de_minimis_flag"],
                    "prior_posted_account_code": g.get("prior_posted_account_code"),
                    "has_prior_month_drift": bool(g.get("has_prior_month_drift", False)),
                    "paired_count": g["paired_count"],
                    "prepared_by": g.get("prepared_by", ""),
                    "reviewed_by": g.get("reviewed_by", ""),
                    "needs_reviewer_signoff": g.get("needs_reviewer_signoff", False),
                    "sample_transactions": sample_txns,
                }
            )
        return {
            "slug": slug,
            "compact": True,
            "counts_by_status": queue.get("counts_by_status") or {},
            "require_two_step_signoff": bool(queue.get("require_two_step_signoff", False)),
            "drift_group_count": int(queue.get("drift_group_count", 0)),
            "total_groups": len(compact_groups),
            "groups": compact_groups,
        }

    if name == "smb_list_vendors":
        slug = _require_slug(args)
        vendors = list_vendors(slug, data_dir=data_dir)
        return {"slug": slug, "count": len(vendors), "vendors": vendors}

    if name == "smb_list_rules":
        slug = _require_slug(args)
        include_firm = to_bool(args.get("include_firm", True))
        rules = list_rules(slug, include_firm=include_firm, data_dir=data_dir)
        return {
            "slug": slug,
            "include_firm": include_firm,
            "count": len(rules),
            "rules": rules,
        }

    if name == "smb_list_receipts":
        slug = _require_slug(args)
        tid = _optional_exact_int(args.get("bank_txn_id"), "bank_txn_id")
        unmatched_only = to_bool(args.get("unmatched_only", False))
        receipts = list_receipts(
            slug,
            bank_txn_id=tid,
            unmatched_only=unmatched_only,
            data_dir=data_dir,
        )
        return {"slug": slug, "count": len(receipts), "receipts": receipts}

    if name == "smb_match_receipts":
        slug = _require_slug(args)
        rid = _optional_exact_int(args.get("receipt_id"), "receipt_id")
        amt = _optional_exact_int(args.get("amount_cents"), "amount_cents")
        win = _require_exact_int(
            args.get("window_days", DEFAULT_MATCH_WINDOW_DAYS), "window_days"
        )
        rdate = args.get("receipt_date")
        vhint = str(args.get("vendor_hint") or "")
        return match_receipts(
            slug,
            receipt_id=rid,
            amount_cents=amt,
            receipt_date=str(rdate).strip() if rdate else None,
            vendor_hint=vhint,
            window_days=win,
            data_dir=data_dir,
        )

    if name == "smb_reconcile_preview":
        slug = _require_slug(args)
        ba_id = _require_exact_int(args.get("bank_account_id"), "bank_account_id")
        o_cents = _require_exact_int(args.get("opening_cents"), "opening_cents")
        c_cents = _require_exact_int(args.get("closing_cents"), "closing_cents")
        batch_id = _optional_exact_int(args.get("batch_id"), "batch_id")
        p_start = str(args.get("period_start") or "").strip()
        p_end = str(args.get("period_end") or "").strip()
        res = compute_reconciliation(
            slug,
            ba_id,
            period_start=p_start,
            period_end=p_end,
            opening_cents=o_cents,
            closing_cents=c_cents,
            batch_id=batch_id,
            data_dir=data_dir,
        )
        return {**res, "can_finalize": bool(res.get("can_reconcile"))}

    if name == "smb_reports":
        slug = _require_slug(args)
        rtype = str(args.get("report_type") or "").strip().lower()
        if rtype not in VALID_REPORT_TYPES:
            raise ValueError(
                f"Invalid report_type {args.get('report_type')!r}. "
                f"Choose from: {sorted(VALID_REPORT_TYPES)}"
            )
        ty = _optional_exact_int(args.get("tax_year"), "tax_year")
        if ty is None:
            ty = _workspace_default_tax_year(slug, data_dir)
        sdate = str(args.get("start_date") or f"{ty}-01-01").strip()
        edate = str(args.get("end_date") or f"{ty}-12-31").strip()
        as_of = str(args.get("as_of") or edate).strip()
        fund_code = str(args["fund_code"]).strip() if args.get("fund_code") else None
        raw_fmt = str(args.get("format") or "").strip().lower()

        if rtype == "lead_sheet":
            res = entity_lead_sheet(slug, tax_year=ty, fund_code=fund_code, data_dir=data_dir)
            if raw_fmt in ("markdown", "md"):
                return {
                    "slug": slug,
                    "report_type": rtype,
                    "tax_year": ty,
                    "format": "markdown",
                    "content": _render_entity_lead_sheet_md(res),
                }
            if raw_fmt == "csv":
                from .packet import _render_entity_lead_sheet_csv

                return {
                    "slug": slug,
                    "report_type": rtype,
                    "tax_year": ty,
                    "format": "csv",
                    "content": _render_entity_lead_sheet_csv(res),
                }
            return {"report_type": rtype, **res}

        if rtype == "pnl":
            res = profit_and_loss(
                slug, start_date=sdate, end_date=edate, fund_code=fund_code, data_dir=data_dir
            )
            if raw_fmt in ("markdown", "md"):
                return {
                    "slug": slug,
                    "report_type": rtype,
                    "format": "markdown",
                    "content": _render_pnl_md(res),
                }
            return {"report_type": rtype, **res}

        if rtype == "balance_sheet":
            res = balance_sheet(slug, as_of=as_of, fund_code=fund_code, data_dir=data_dir)
            if raw_fmt in ("markdown", "md"):
                return {
                    "slug": slug,
                    "report_type": rtype,
                    "format": "markdown",
                    "content": _render_balance_sheet_md(res),
                }
            return {"report_type": rtype, **res}

        if rtype == "cash_flow":
            res = cash_flow_direct(
                slug, start_date=sdate, end_date=edate, fund_code=fund_code, data_dir=data_dir
            )
            if raw_fmt in ("markdown", "md"):
                return {
                    "slug": slug,
                    "report_type": rtype,
                    "format": "markdown",
                    "content": _render_cash_flow_md(res),
                }
            return {"report_type": rtype, **res}

        if rtype == "1099_nec":
            res = compute_1099_nec_worksheet(slug, tax_year=ty, data_dir=data_dir)
            if raw_fmt == "csv":
                return {
                    "slug": slug,
                    "report_type": rtype,
                    "tax_year": ty,
                    "format": "csv",
                    "content": _render_1099_csv(res),
                }
            return {"report_type": rtype, **res}

        if rtype == "1040_es":
            ann = args.get("annualization_factor", "1")
            res = estimate_1040_es_safe_harbor(
                slug, tax_year=ty, annualization_factor=str(ann), data_dir=data_dir
            )
            return {"report_type": rtype, **res}

        if rtype == "tax_profile":
            res = get_tax_profile(slug, tax_year=ty, data_dir=data_dir)
            return {"report_type": rtype, "slug": slug, **res}

        if rtype == "ask_client_sheet":
            eff_fmt = raw_fmt if raw_fmt in ("markdown", "md", "csv") else "markdown"
            content = export_ask_client_sheet(slug, fmt=eff_fmt, data_dir=data_dir)
            return {
                "slug": slug,
                "report_type": rtype,
                "format": "markdown" if eff_fmt == "md" else eff_fmt,
                "content": content,
            }

        # gl_detail
        gl_start = str(args["start_date"]).strip() if args.get("start_date") else None
        gl_end = str(args["end_date"]).strip() if args.get("end_date") else None
        acct_code = str(args["account_code"]).strip() if args.get("account_code") else None
        tax_line = str(args["tax_line"]).strip() if args.get("tax_line") else None
        res = general_ledger_detail(
            slug,
            start_date=gl_start,
            end_date=gl_end,
            account_code=acct_code,
            tax_line=tax_line,
            data_dir=data_dir,
        )
        return {"report_type": rtype, **res}

    # -------------------------------------------------------------------------
    # Tier B — Staged / Draft Mutations (Never directly posts to immutable GL)
    # -------------------------------------------------------------------------
    if name == "smb_create_workspace":
        seed_demo = to_bool(args.get("seed_demo", False))
        if seed_demo:
            demo_slug = str(args.get("slug") or "apex-plumbing-demo").strip() or "apex-plumbing-demo"
            overwrite = to_bool(args.get("overwrite", False))
            if overwrite and not allow_ledger_writes:
                raise PermissionError(
                    "Tier B safety guard: overwriting an existing demo workspace is disabled "
                    "unless --allow-direct-post (LOCAL_CPA_MCP_ALLOW_WRITES=1) is enabled."
                )
            if "auto_post_core" in args and args["auto_post_core"] is not None:
                auto_post = to_bool(args["auto_post_core"])
                if auto_post and not allow_ledger_writes:
                    raise PermissionError(
                        "Tier B safety guard: auto_post_core=True posts journal entries to the GL "
                        "and requires allow_ledger_writes (--allow-direct-post)."
                    )
            else:
                auto_post = bool(allow_ledger_writes)
            return seed_demo_workspace(
                slug=demo_slug,
                overwrite=overwrite,
                auto_post_core=auto_post,
                data_dir=data_dir,
            )
        slug = _require_slug(args)
        display_name = str(args.get("display_name") or "").strip()
        if not display_name:
            raise ValueError("display_name is required when seed_demo is false.")
        ty = _require_exact_int(args.get("tax_year", 2026), "tax_year")
        return create_workspace(
            slug,
            display_name,
            template=str(args.get("template") or "schedule-c-cash"),
            tax_year=ty,
            filing_status=str(args.get("filing_status") or "single"),
            industry=str(args.get("industry") or ""),
            ein_last4=str(args.get("ein_last4") or ""),
            fiscal_year_start=str(args["fiscal_year_start"]).strip() if args.get("fiscal_year_start") else None,
            fiscal_year_end=str(args["fiscal_year_end"]).strip() if args.get("fiscal_year_end") else None,
            data_dir=data_dir,
        )

    if name == "smb_roll_forward":
        src_slug = str(args.get("source_slug") or args.get("slug") or "").strip()
        if not src_slug:
            raise ValueError("source_slug (or slug) is required for smb_roll_forward.")
        tgt_ty = _optional_exact_int(args.get("target_tax_year"), "target_tax_year")
        return roll_forward_workspace(
            src_slug,
            target_slug=str(args["target_slug"]).strip() if args.get("target_slug") else None,
            target_tax_year=tgt_ty,
            fiscal_year_start=str(args["fiscal_year_start"]).strip() if args.get("fiscal_year_start") else None,
            fiscal_year_end=str(args["fiscal_year_end"]).strip() if args.get("fiscal_year_end") else None,
            actor=str(args.get("actor") or "cpa").strip() or "cpa",
            require_closed=to_bool(args.get("require_closed", False)),
            data_dir=data_dir,
        )

    if name == "smb_add_bank_account":
        slug = _require_slug(args)
        acct_code = str(args.get("account_code") or "").strip()
        if not acct_code:
            raise ValueError("account_code is required.")
        open_cents = _require_exact_int(
            args.get("opening_balance_cents", 0), "opening_balance_cents"
        )
        if open_cents != 0 and not allow_ledger_writes:
            raise PermissionError(
                "Setting a non-zero opening_balance_cents posts an OPENING journal entry "
                "and requires allow_ledger_writes (--allow-direct-post)."
            )
        odate = str(args["opening_date"]).strip() if args.get("opening_date") else None
        return add_bank_account(
            slug,
            account_code=acct_code,
            account_name=args.get("account_name"),
            institution=str(args.get("institution") or ""),
            last4=str(args.get("last4") or ""),
            kind=str(args.get("kind") or "checking"),
            sign_convention=str(args.get("sign_convention") or "positive_inflow"),
            opening_balance_cents=open_cents,
            opening_date=odate,
            data_dir=data_dir,
        )

    if name == "smb_import_feed":
        slug = _require_slug(args)
        ba_id = _require_exact_int(args.get("bank_account_id"), "bank_account_id")
        open_cents = _optional_exact_int(args.get("opening_balance_cents"), "opening_balance_cents")
        close_cents = _optional_exact_int(args.get("closing_balance_cents"), "closing_balance_cents")
        p_start = str(args["period_start"]).strip() if args.get("period_start") else None
        p_end = str(args["period_end"]).strip() if args.get("period_end") else None
        csv_preset = str(args.get("csv_preset") or "auto").strip() or "auto"
        run_pairing = to_bool(args.get("run_transfer_pairing", True))
        col_map = args.get("column_map")
        if col_map is not None and not isinstance(col_map, dict):
            raise ValueError("column_map must be a JSON object.")

        has_txns = args.get("transactions") is not None
        has_csv = args.get("csv_text") is not None
        has_path = args.get("file_path") is not None
        sources_provided = sum([has_txns, has_csv, has_path])
        if sources_provided != 1:
            raise ValueError(
                "Provide exactly one of 'transactions' (JSON array), 'csv_text' (raw CSV string), "
                "or 'file_path' (confined inside inbox_dir)."
            )

        if has_txns:
            txns = args["transactions"]
            if not isinstance(txns, list):
                raise ValueError("transactions must be a JSON array of transaction objects.")
            src_name = str(args.get("source_name") or args.get("filename") or "agent_feed.json").strip()
            return import_bank_feed_json(
                slug,
                ba_id,
                txns,
                source_name=src_name or "agent_feed.json",
                opening_balance_cents=open_cents,
                closing_balance_cents=close_cents,
                period_start=p_start,
                period_end=p_end,
                run_transfer_pairing=run_pairing,
                data_dir=data_dir,
            )

        if has_csv:
            csv_text = args["csv_text"]
            if not isinstance(csv_text, str) or not csv_text.strip():
                raise ValueError("csv_text must be a non-empty string.")
            raw_bytes = csv_text.encode("utf-8")
            if len(raw_bytes) > MAX_FEED_FILE_BYTES:
                raise ValueError(f"csv_text exceeds 25 MiB limit ({len(raw_bytes)} bytes).")
            fname = str(args.get("filename") or args.get("source_name") or "statement.csv").strip()
            return import_bank_csv(
                slug,
                ba_id,
                raw_bytes,
                filename=fname or "statement.csv",
                opening_balance_cents=open_cents,
                closing_balance_cents=close_cents,
                period_start=p_start,
                period_end=p_end,
                column_map=col_map,
                csv_preset=csv_preset,
                run_transfer_pairing=run_pairing,
                data_dir=data_dir,
            )

        # Confined inbox_dir file_path
        resolved_file = _resolve_confined_inbox_file(args["file_path"], inbox_dir)
        fsize = resolved_file.stat().st_size
        if fsize > MAX_FEED_FILE_BYTES:
            raise ValueError(f"Feed file exceeds 25 MiB limit ({fsize} bytes).")
        raw_bytes = resolved_file.read_bytes()
        eff_name = str(args.get("filename") or args.get("source_name") or resolved_file.name).strip()

        if resolved_file.suffix.lower() == ".json":
            try:
                parsed_json = json.loads(raw_bytes.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid JSON feed file {resolved_file.name!r}: {exc}") from exc
            _validate_all_cents_fields(parsed_json, "file_json")
            if isinstance(parsed_json, list):
                file_txns = parsed_json
            elif isinstance(parsed_json, dict) and isinstance(parsed_json.get("transactions"), list):
                file_txns = parsed_json["transactions"]
                if open_cents is None and parsed_json.get("opening_balance_cents") is not None:
                    open_cents = _require_exact_int(
                        parsed_json["opening_balance_cents"], "file_json.opening_balance_cents"
                    )
                if close_cents is None and parsed_json.get("closing_balance_cents") is not None:
                    close_cents = _require_exact_int(
                        parsed_json["closing_balance_cents"], "file_json.closing_balance_cents"
                    )
                if p_start is None and parsed_json.get("period_start"):
                    p_start = str(parsed_json["period_start"]).strip()
                if p_end is None and parsed_json.get("period_end"):
                    p_end = str(parsed_json["period_end"]).strip()
            else:
                raise ValueError(
                    "JSON feed file must contain a transaction array or an object with a 'transactions' array."
                )
            return import_bank_feed_json(
                slug,
                ba_id,
                file_txns,
                source_name=eff_name or resolved_file.name,
                opening_balance_cents=open_cents,
                closing_balance_cents=close_cents,
                period_start=p_start,
                period_end=p_end,
                run_transfer_pairing=run_pairing,
                data_dir=data_dir,
            )

        if resolved_file.suffix.lower() == ".pdf" or raw_bytes.startswith(b"%PDF-"):
            return import_bank_pdf(
                slug,
                ba_id,
                raw_bytes,
                filename=eff_name or resolved_file.name,
                opening_balance_cents=open_cents,
                closing_balance_cents=close_cents,
                period_start=p_start,
                period_end=p_end,
                run_transfer_pairing=run_pairing,
                data_dir=data_dir,
            )

        return import_bank_csv(
            slug,
            ba_id,
            raw_bytes,
            filename=eff_name or resolved_file.name,
            opening_balance_cents=open_cents,
            closing_balance_cents=close_cents,
            period_start=p_start,
            period_end=p_end,
            column_map=col_map,
            csv_preset=csv_preset,
            run_transfer_pairing=run_pairing,
            data_dir=data_dir,
        )

    if name == "smb_attach_receipt":
        slug = _require_slug(args)
        has_b64 = args.get("file_base64") is not None
        has_path = args.get("file_path") is not None
        has_rid = args.get("receipt_id") is not None
        if sum([has_b64, has_path, has_rid]) != 1:
            raise ValueError(
                "Provide exactly one of 'file_base64', 'file_path' (inside inbox_dir), or 'receipt_id'."
            )

        file_bytes: Optional[bytes] = None
        filename: Optional[str] = str(args["filename"]).strip() if args.get("filename") else None
        receipt_id = _optional_exact_int(args.get("receipt_id"), "receipt_id")
        bank_txn_id = _optional_exact_int(args.get("bank_txn_id"), "bank_txn_id")
        entry_id = _optional_exact_int(args.get("entry_id"), "entry_id")
        amount_cents = _optional_exact_int(args.get("amount_cents"), "amount_cents")
        receipt_date = str(args["receipt_date"]).strip() if args.get("receipt_date") else None
        vendor_hint = str(args.get("vendor_hint") or "")
        note = str(args.get("note") or "")
        auto_match = to_bool(args.get("auto_match", False))
        link_if_unique = to_bool(args.get("link_if_unique", False))
        window_days = _require_exact_int(
            args.get("window_days", DEFAULT_MATCH_WINDOW_DAYS), "window_days"
        )

        if has_b64:
            raw_b64 = args["file_base64"]
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                raise ValueError("file_base64 must be a non-empty base64 string.")
            # Guard against huge base64 strings before decoding (~4/3 expansion)
            if len(raw_b64) > ((MAX_RECEIPT_BYTES * 4) // 3) + 1024:
                raise ValueError("file_base64 exceeds 25 MiB decoded receipt size limit.")
            try:
                file_bytes = base64.b64decode(raw_b64.strip(), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"Invalid base64 receipt payload: {exc}") from exc
            if len(file_bytes) > MAX_RECEIPT_BYTES:
                raise ValueError(f"Decoded receipt exceeds 25 MiB limit ({len(file_bytes)} bytes).")
        elif has_path:
            resolved_file = _resolve_confined_inbox_file(args["file_path"], inbox_dir)
            fsize = resolved_file.stat().st_size
            if fsize > MAX_RECEIPT_BYTES:
                raise ValueError(f"Receipt file exceeds 25 MiB limit ({fsize} bytes).")
            file_bytes = resolved_file.read_bytes()
            if not filename:
                filename = resolved_file.name

        att = attach_receipt(
            slug,
            file_bytes=file_bytes,
            filename=filename,
            receipt_id=receipt_id,
            bank_txn_id=bank_txn_id,
            entry_id=entry_id,
            amount_cents=amount_cents,
            receipt_date=receipt_date,
            vendor_hint=vendor_hint,
            note=note,
            data_dir=data_dir,
        )

        if auto_match:
            match_res = match_receipts(
                slug,
                receipt_id=int(att["receipt_id"]),
                amount_cents=amount_cents,
                receipt_date=receipt_date,
                vendor_hint=vendor_hint,
                window_days=window_days,
                data_dir=data_dir,
            )
            candidates = match_res.get("candidates") or []
            auto_linked = False
            if link_if_unique and att.get("bank_txn_id") is None and len(candidates) == 1:
                unique_txn_id = int(candidates[0]["bank_txn_id"])
                att = attach_receipt(
                    slug,
                    receipt_id=int(att["receipt_id"]),
                    bank_txn_id=unique_txn_id,
                    data_dir=data_dir,
                )
                auto_linked = True
            att["auto_matched"] = True
            att["auto_linked"] = auto_linked
            att["candidate_count"] = len(candidates)
            att["match_candidates"] = candidates

        return att

    if name == "smb_upsert_vendor":
        slug = _require_slug(args)
        vname = str(args.get("name") or "").strip()
        if not vname:
            raise ValueError("Vendor name is required.")
        w9_doc_id = _optional_exact_int(args.get("w9_document_id"), "w9_document_id")
        aliases = args.get("aliases")
        if aliases is not None and not isinstance(aliases, list):
            raise ValueError("aliases must be an array of strings.")
        return upsert_vendor(
            slug,
            name=vname,
            tax_classification=str(args.get("tax_classification") or "unknown"),
            w9_status=str(args.get("w9_status") or "missing"),
            w9_document_id=w9_doc_id,
            tin_last4=str(args.get("tin_last4") or ""),
            is_legal_or_medical=to_bool(args.get("is_legal_or_medical", False)),
            default_account_code=args.get("default_account_code"),
            aliases=aliases,
            notes=str(args.get("notes") or ""),
            data_dir=data_dir,
        )

    if name == "smb_triage_transactions":
        slug = _require_slug(args)
        action = str(args.get("action") or "").strip().lower()
        if action not in VALID_TRIAGE_ACTIONS:
            raise ValueError(
                f"Invalid triage action {args.get('action')!r}. "
                f"Choose from: {sorted(VALID_TRIAGE_ACTIONS)}"
            )
        actor = str(args.get("actor") or "agent").strip() or "agent"

        if action == "approve":
            ids = _extract_txn_ids(args)
            target_acct = str(args.get("target_account_code") or "").strip()
            if not target_acct:
                raise ValueError("target_account_code is required for action='approve'.")
            vid = _optional_exact_int(args.get("vendor_id"), "vendor_id")
            res = approve_transactions(
                slug,
                ids,
                target_account_code=target_acct,
                vendor_id=vid,
                create_rule=to_bool(args.get("create_rule", False)),
                rule_scope=str(args.get("rule_scope") or "client"),
                auto_approve_rule=to_bool(args.get("auto_approve_rule", False)),
                rule_pattern=args.get("rule_pattern"),
                actor=actor,
                data_dir=data_dir,
            )
            return {"action": action, **res}

        if action == "owner_draw":
            ids = _extract_txn_ids(args)
            res = mark_owner_draw(slug, ids, actor=actor, data_dir=data_dir)
            return {"action": action, **res}

        if action == "transfer":
            tid = _extract_single_txn_id(args)
            pid = _optional_exact_int(args.get("paired_bank_txn_id"), "paired_bank_txn_id")
            res = mark_transfer(
                slug, tid, paired_bank_txn_id=pid, actor=actor, data_dir=data_dir
            )
            return {"action": action, **res}

        if action == "split":
            tid = _extract_single_txn_id(args)
            splits = args.get("splits")
            if not isinstance(splits, list) or len(splits) < 2:
                raise ValueError("splits must be an array of at least 2 split objects for action='split'.")
            for idx, item in enumerate(splits):
                if not isinstance(item, dict):
                    raise ValueError(f"splits[{idx}] must be an object.")
                _require_exact_int(item.get("signed_cents"), f"splits[{idx}].signed_cents")
                if item.get("vendor_id") is not None:
                    _require_exact_int(item.get("vendor_id"), f"splits[{idx}].vendor_id")
            res = split_transaction(slug, tid, splits, actor=actor, data_dir=data_dir)
            return {"action": action, **res}

        if action == "ask_client":
            ids = _extract_txn_ids(args)
            question = str(args.get("question") or "").strip()
            if not question:
                raise ValueError("question is required for action='ask_client'.")
            res = flag_ask_client(slug, ids, question, actor=actor, data_dir=data_dir)
            return {"action": action, **res}

        if action == "resolve_answer":
            tid = _extract_single_txn_id(args)
            answer = str(args.get("answer") or "").strip()
            if not answer:
                raise ValueError("answer is required for action='resolve_answer'.")
            target_acct = (
                str(args["target_account_code"]).strip()
                if args.get("target_account_code") is not None and str(args["target_account_code"]).strip()
                else None
            )
            vid = _optional_exact_int(args.get("vendor_id"), "vendor_id")
            res = resolve_client_answer(
                slug,
                tid,
                answer,
                target_account_code=target_acct,
                vendor_id=vid,
                actor=actor,
                data_dir=data_dir,
            )
            return {"action": action, **res}

        if action == "import_client_answers":
            has_csv = args.get("csv_text") is not None
            has_path = args.get("file_path") is not None
            has_ans = args.get("answers") is not None
            if sum([has_csv, has_path, has_ans]) != 1:
                raise ValueError(
                    "Provide exactly one of 'csv_text', 'file_path' (inside inbox_dir), or 'answers' for action='import_client_answers'."
                )
            csv_txt: Optional[str] = None
            if has_csv:
                csv_txt = str(args["csv_text"])
            elif has_path:
                resolved_csv = _resolve_confined_inbox_file(args["file_path"], inbox_dir)
                fsize = resolved_csv.stat().st_size
                if fsize > MAX_FEED_FILE_BYTES:
                    raise ValueError(f"Client answers CSV file exceeds 25 MiB limit ({fsize} bytes).")
                csv_txt = resolved_csv.read_text(encoding="utf-8-sig")
            res = import_ask_client_answers(
                slug,
                csv_text=csv_txt,
                answers=args.get("answers") if has_ans else None,
                actor=actor,
                data_dir=data_dir,
            )
            return {"action": action, **res}

        # exclude_duplicate
        ids = _extract_txn_ids(args)
        reason = str(args.get("reason") or "").strip()
        if not reason:
            raise ValueError("reason is required for action='exclude_duplicate'.")
        res = exclude_duplicate(slug, ids, reason, actor=actor, data_dir=data_dir)
        return {"action": action, **res}

    if name == "smb_import_client_answers":
        slug = _require_slug(args)
        actor = str(args.get("actor") or "agent").strip() or "agent"
        raw_csv = args.get("csv_content") if args.get("csv_content") is not None else args.get("csv_text")
        has_csv = raw_csv is not None
        has_path = args.get("file_path") is not None
        if sum([has_csv, has_path]) != 1:
            raise ValueError(
                "Provide exactly one of 'csv_content' (or 'csv_text') or 'file_path' (inside inbox_dir) for smb_import_client_answers."
            )
        src_name = str(args.get("source_filename") or "").strip() or "client_answers.csv"
        if has_csv:
            csv_payload: Any = str(raw_csv)
        else:
            resolved_csv = _resolve_confined_inbox_file(args["file_path"], inbox_dir)
            fsize = resolved_csv.stat().st_size
            if fsize > MAX_FEED_FILE_BYTES:
                raise ValueError(f"Client answers CSV file exceeds 25 MiB limit ({fsize} bytes).")
            csv_payload = resolved_csv.read_bytes()
            if not args.get("source_filename"):
                src_name = resolved_csv.name
        return import_client_answers(
            slug,
            csv_payload,
            actor=actor,
            source_filename=src_name,
            data_dir=data_dir,
        )

    if name == "smb_promote_qa_rule":
        slug = _require_slug(args)
        qa_id = _require_exact_int(args.get("qa_id"), "qa_id")
        account_code = str(args.get("account_code") or "").strip()
        if not account_code:
            raise ValueError("account_code is required for smb_promote_qa_rule.")
        actor = str(args.get("actor") or "agent").strip() or "agent"
        return promote_client_answer_to_rule(
            slug,
            qa_id,
            account_code,
            actor=actor,
            data_dir=data_dir,
        )

    if name == "smb_save_draft_reconciliation":
        slug = _require_slug(args)
        ba_id = _require_exact_int(args.get("bank_account_id"), "bank_account_id")
        o_cents = _require_exact_int(args.get("opening_cents"), "opening_cents")
        c_cents = _require_exact_int(args.get("closing_cents"), "closing_cents")
        batch_id = _optional_exact_int(args.get("batch_id"), "batch_id")
        p_start = str(args.get("period_start") or "").strip()
        p_end = str(args.get("period_end") or "").strip()
        actor = str(args.get("prepared_by") or args.get("actor") or "agent").strip() or "agent"
        note = str(args.get("note") or "")
        return save_draft_reconciliation(
            slug,
            ba_id,
            period_start=p_start,
            period_end=p_end,
            opening_cents=o_cents,
            closing_cents=c_cents,
            batch_id=batch_id,
            reconciled_by=actor,
            prepared_by=actor,
            note=note,
            data_dir=data_dir,
        )

    if name == "smb_export_packet":
        slug = _require_slug(args)
        if args.get("output_path") is not None:
            raise PermissionError(
                "Access denied: arbitrary output_path is not permitted. "
                f"Packets are strictly confined to books/{slug}/exports/ (use optional basename 'filename')."
            )
        ty = _optional_exact_int(args.get("tax_year"), "tax_year")
        if ty is None:
            ty = _workspace_default_tax_year(slug, data_dir)
        req_ready = to_bool(args.get("require_ready", False))
        exp_fmt = str(args.get("format") or "zip").strip().lower()
        if exp_fmt == "xlsx":
            raw_fn = args.get("filename")
            if raw_fn is not None and not str(raw_fn).lower().endswith(".xlsx"):
                raw_fn = f"{raw_fn}.xlsx"
            paths = resolve_workspace_paths(slug, data_dir=data_dir)
            if raw_fn:
                leaf = Path(str(raw_fn)).name
                if leaf != str(raw_fn) or "/" in str(raw_fn) or "\\" in str(raw_fn) or ".." in leaf:
                    raise PermissionError(f"Invalid export filename: {raw_fn!r}")
                xlsx_dest = (paths.exports_dir / leaf).resolve()
                xlsx_dest.relative_to(paths.exports_dir.resolve())
            else:
                xlsx_dest = paths.exports_dir / f"{paths.slug}_ty{ty}_workpapers.xlsx"
            if req_ready:
                rchk = get_close_readiness(slug, tax_year=ty, data_dir=data_dir)
                if not rchk["ready"]:
                    raise ValueError(
                        f"Year-end workpapers for '{slug}' TY{ty} are {rchk['verdict']}: "
                        f"{', '.join(rchk['blockers'])}"
                    )
            return export_workpapers_xlsx(slug, tax_year=ty, output_path=xlsx_dest, data_dir=data_dir)
        confined_dest = _resolve_confined_export_path(slug, args.get("filename"), data_dir)
        return build_year_end_packet(
            slug,
            tax_year=ty,
            output_path=confined_dest,
            require_ready=req_ready,
            data_dir=data_dir,
        )

    # -------------------------------------------------------------------------
    # Tier C — Irreversible GL Posting / Final Close / Locks / Policy
    # (Reachable ONLY when allow_ledger_writes=True)
    # -------------------------------------------------------------------------
    if name == "smb_signoff_review":
        slug = _require_slug(args)
        ids = _extract_txn_ids(args)
        reviewer = str(args.get("reviewer") or "").strip()
        if not reviewer:
            raise ValueError("reviewer is required for smb_signoff_review.")
        note = str(args.get("note") or "")
        return signoff_review_transactions(
            slug, ids, reviewer=reviewer, note=note, data_dir=data_dir
        )

    if name == "smb_post_ready":
        slug = _require_slug(args)
        batch_id = _optional_exact_int(args.get("batch_id"), "batch_id")
        raw_ids = args.get("bank_txn_ids")
        txn_ids: Optional[List[int]] = None
        if raw_ids is not None:
            if not isinstance(raw_ids, list):
                raise ValueError("bank_txn_ids must be an array of integers.")
            txn_ids = [_require_exact_int(x, f"bank_txn_ids[{i}]") for i, x in enumerate(raw_ids)]
        actor = str(args.get("actor") or "cpa").strip() or "cpa"
        return post_ready_transactions(
            slug,
            batch_id=batch_id,
            bank_txn_ids=txn_ids,
            actor=actor,
            data_dir=data_dir,
        )

    if name == "smb_finalize_reconciliation":
        slug = _require_slug(args)
        ba_id = _require_exact_int(args.get("bank_account_id"), "bank_account_id")
        o_cents = _require_exact_int(args.get("opening_cents"), "opening_cents")
        c_cents = _require_exact_int(args.get("closing_cents"), "closing_cents")
        batch_id = _optional_exact_int(args.get("batch_id"), "batch_id")
        p_start = str(args.get("period_start") or "").strip()
        p_end = str(args.get("period_end") or "").strip()
        actor = str(args.get("reconciled_by") or args.get("actor") or "cpa").strip() or "cpa"
        note = str(args.get("note") or "")
        return finalize_reconciliation(
            slug,
            ba_id,
            period_start=p_start,
            period_end=p_end,
            opening_cents=o_cents,
            closing_cents=c_cents,
            batch_id=batch_id,
            reconciled_by=actor,
            note=note,
            data_dir=data_dir,
        )

    if name == "smb_lock_period":
        slug = _require_slug(args)
        paths = resolve_workspace_paths(slug, data_dir=data_dir)
        if not paths.books_db.is_file():
            raise FileNotFoundError(f"Workspace '{slug}' ledger not found: {paths.books_db}")
        event_type = str(args.get("event_type") or "").strip()
        lock_through = str(args.get("lock_through_date") or "").strip()
        reason = str(args.get("reason") or "").strip()
        actor = str(args.get("actor") or "cpa").strip() or "cpa"
        return set_period_lock(
            paths.books_db,
            event_type,
            lock_through,
            reason,
            actor=actor,
        )

    if name == "smb_set_policy":
        slug = _require_slug(args)
        paths = resolve_workspace_paths(slug, data_dir=data_dir)
        if not paths.books_db.is_file():
            raise FileNotFoundError(f"Workspace '{slug}' ledger not found: {paths.books_db}")
        actor = str(args.get("actor") or "cpa").strip() or "cpa"
        has_signoff = "require_two_step_signoff" in args
        tax_keys = {"filing_status", "prior_year_tax_cents", "prior_year_agi_cents", "w2_wages_cents", "is_sstb"}
        has_tax_prof = bool(tax_keys & set(args.keys()))
        has_est_pmt = args.get("est_tax_payment") is not None
        if not (has_signoff or has_tax_prof or has_est_pmt):
            raise ValueError(
                "Provide at least one of 'require_two_step_signoff', tax_profile fields "
                "('is_sstb', 'prior_year_tax_cents', 'prior_year_agi_cents', 'w2_wages_cents', 'filing_status'), "
                "or 'est_tax_payment'."
            )
        out: Dict[str, Any] = {"slug": slug}
        ty = _optional_exact_int(args.get("tax_year"), "tax_year")
        if ty is None:
            ty = _workspace_default_tax_year(slug, data_dir)
        if has_signoff:
            pol = set_workspace_policy(
                paths.books_db,
                require_two_step_signoff=to_bool(args["require_two_step_signoff"]),
                actor=actor,
            )
            out.update(pol)
        if has_tax_prof:
            sstb_arg: Any = _UNSET
            if "is_sstb" in args:
                sstb_arg = None if args["is_sstb"] is None else to_bool(args["is_sstb"])
            out["tax_profile"] = upsert_tax_profile(
                slug,
                tax_year=ty,
                filing_status=str(args["filing_status"]) if args.get("filing_status") is not None else None,
                prior_year_tax_cents=_optional_exact_int(args.get("prior_year_tax_cents"), "prior_year_tax_cents"),
                prior_year_agi_cents=_optional_exact_int(args.get("prior_year_agi_cents"), "prior_year_agi_cents"),
                w2_wages_cents=_optional_exact_int(args.get("w2_wages_cents"), "w2_wages_cents"),
                is_sstb=sstb_arg,
                data_dir=data_dir,
            )
        if has_est_pmt:
            pmt = args["est_tax_payment"]
            if not isinstance(pmt, dict):
                raise ValueError("est_tax_payment must be an object.")
            out["est_tax_payment"] = add_est_tax_payment(
                slug,
                tax_year=ty,
                quarter=_require_exact_int(pmt.get("quarter"), "est_tax_payment.quarter"),
                paid_date=str(pmt.get("paid_date") or ""),
                amount_cents=_require_exact_int(pmt.get("amount_cents"), "est_tax_payment.amount_cents"),
                jurisdiction=str(pmt.get("jurisdiction") or "federal"),
                reference=str(pmt.get("reference") or ""),
                data_dir=data_dir,
            )
        return out

    raise ValueError(f"Unhandled SMB agent tool: {name!r}")


# =============================================================================
# Unified Profile-Aware JSON-RPC 2.0 Dispatcher (Shared by Stdio & HTTP)
# =============================================================================


def get_tools_for_profile(profile: str = "smb-agent") -> List[Dict[str, Any]]:
    """Return the MCP tool list for `profile` ('core', 'smb-agent', or 'full')."""
    prof = str(profile or "smb-agent").strip().lower()
    if prof not in VALID_MCP_PROFILES:
        raise ValueError(
            f"Invalid MCP profile {profile!r}. Choose from: {sorted(VALID_MCP_PROFILES)}"
        )
    if prof == "core":
        return list(MCP_TOOLS)
    if prof == "smb-agent":
        return list(SMB_AGENT_MCP_TOOLS)
    return list(MCP_TOOLS) + list(SMB_AGENT_MCP_TOOLS)


def handle_agent_jsonrpc_message(
    req: Any,
    *,
    profile: str = "smb-agent",
    allow_ledger_writes: bool = False,
    data_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
    default_ledger_path: Optional[Path] = None,
    default_rag_path: Optional[Path] = None,
    default_protocol_version: str = DEFAULT_HTTP_PROTOCOL_VERSION,
) -> Optional[Dict[str, Any]]:
    """
    Process a single JSON-RPC 2.0 frame for `profile` (`core`, `smb-agent`, or `full`).
    Returns a JSON-RPC response dict, or `None` for notifications (no `id` or `notifications/*`).
    """
    prof = str(profile or "smb-agent").strip().lower()
    if prof not in VALID_MCP_PROFILES:
        raise ValueError(
            f"Invalid MCP profile {profile!r}. Choose from: {sorted(VALID_MCP_PROFILES)}"
        )
    smb_enabled = prof in ("smb-agent", "full")
    core_enabled = prof in ("core", "full")

    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }

    has_id = "id" in req and req["id"] is not None
    req_id = req.get("id")
    method = req.get("method")
    if not isinstance(method, str) or not method:
        if has_id:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }
        return None

    # JSON-RPC 2.0 notifications MUST NOT receive a response frame
    if not has_id or method.startswith("notifications/"):
        return None

    params = req.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
        }

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        negotiated = (
            client_ver
            if isinstance(client_ver, str) and client_ver in SUPPORTED_MCP_PROTOCOL_VERSIONS
            else default_protocol_version
        )
        capabilities: Dict[str, Any] = {"tools": {}, "prompts": {}}
        if smb_enabled:
            capabilities["resources"] = {}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": capabilities,
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": get_tools_for_profile(prof)},
        }

    if method == "prompts/list":
        prompts: List[Dict[str, Any]] = []
        if core_enabled:
            prompts.append(
                {
                    "name": "cpa_workbench_prompt",
                    "description": (
                        "Battle-tested LocalCPA system prompt enforcing zero mental math, "
                        "mandatory JE tie-outs, authoritative citations, and strict missing-data abstention."
                    ),
                }
            )
        if smb_enabled:
            prompts.extend(SMB_AGENT_PROMPTS)
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": prompts}}

    if method == "prompts/get":
        pname = str(params.get("name") or "")
        if core_enabled and pname == "cpa_workbench_prompt":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "description": "LocalCPA system prompt",
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": load_system_prompt()},
                        }
                    ],
                },
            }
        if smb_enabled:
            prompt_res = get_smb_agent_prompt(pname)
            if prompt_res is not None:
                return {"jsonrpc": "2.0", "id": req_id, "result": prompt_res}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Unknown prompt: {pname}"},
        }

    if method == "resources/list":
        resources = list(SMB_AGENT_RESOURCES) if smb_enabled else []
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        if smb_enabled:
            res_body = read_smb_agent_resource(uri)
            if res_body is not None:
                return {"jsonrpc": "2.0", "id": req_id, "result": res_body}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Unknown resource: {uri}"},
        }

    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments")
        if targs is None:
            targs = {}
        try:
            if tname in SMB_AGENT_TOOL_NAMES:
                if not smb_enabled:
                    res: Dict[str, Any] = {
                        "error": (
                            f"SMB agent tool '{tname}' is not enabled in profile '{prof}'. "
                            "Start the server with profile 'smb-agent' or 'full'."
                        )
                    }
                else:
                    res = handle_smb_agent_tool_call(
                        tname,
                        targs,
                        allow_ledger_writes=allow_ledger_writes,
                        data_dir=data_dir,
                        inbox_dir=inbox_dir,
                    )
            elif core_enabled:
                res = handle_core_tool_call(
                    tname,
                    targs,
                    allow_ledger_writes=allow_ledger_writes,
                    default_ledger_path=default_ledger_path,
                    default_rag_path=default_rag_path,
                    data_dir=data_dir,
                )
            else:
                res = {"error": f"Unknown tool: {tname}"}
            is_err = isinstance(res, dict) and "error" in res
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": is_err,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


# =============================================================================
# Streamable HTTP MCP Server (`create_mcp_http_server` & `serve_mcp_http`)
# =============================================================================


def is_loopback_host(host: str) -> bool:
    """Return True iff `host` is a loopback literal (`localhost`, `127.x.x.x`, `::1`)."""
    h = (host or "").strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


MAX_MCP_SESSIONS = 256
MAX_JSONRPC_BATCH_SIZE = 50
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def _is_allowed_origin(origin: Optional[str], allowed_origins: Optional[FrozenSet[str]] = None) -> bool:
    """
    Validate HTTP `Origin` header for DNS-rebinding & cross-port browser CSRF protection:
      - Missing/empty Origin: allowed (CLI, Grok Bot, curl, native MCP clients).
      - Exact match against `allowed_origins` (bound loopback host:port): allowed.
      - Any cross-site or cross-port localhost Origin (e.g. `http://localhost:3000`): rejected (`403`).
    """
    if origin is None or not origin.strip():
        return True
    cleaned = origin.strip().lower()
    if cleaned == "null":
        return False
    if allowed_origins is not None:
        return cleaned in allowed_origins
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    return is_loopback_host(parsed.hostname)


class LocalCPAMcpHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    profile: str = "smb-agent"
    smb_enabled: bool = True
    writes_enabled: bool = False
    allow_lan: bool = False
    tool_count: int = len(SMB_AGENT_MCP_TOOLS)
    bearer_token: str = ""
    max_body_bytes: int = MAX_HTTP_BODY_BYTES
    allowed_hosts: FrozenSet[str] = frozenset()
    allowed_origins: FrozenSet[str] = frozenset()
    sessions: "OrderedDict[str, None]"
    sessions_lock: threading.Lock


def create_mcp_http_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8743,
    profile: str = "smb-agent",
    allow_ledger_writes: bool = False,
    allow_lan: bool = False,
    bearer_token: Optional[str] = None,
    data_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
    default_ledger_path: Optional[Path] = None,
    default_rag_path: Optional[Path] = None,
    dispatch_message: Optional[Callable[[Any], Optional[Dict[str, Any]]]] = None,
    tool_count: Optional[int] = None,
    max_body_bytes: int = MAX_HTTP_BODY_BYTES,
) -> LocalCPAMcpHttpServer:
    """
    Create a stdlib `ThreadingHTTPServer` implementing MCP Streamable HTTP (`POST /mcp`,
    `DELETE /mcp`, `GET /health`).

    Loopback Enforcement:
      - Refuses binding to non-loopback hosts unless `allow_lan=True` AND a non-empty
        `bearer_token` is provided.
    """
    prof = str(profile or "smb-agent").strip().lower()
    if prof not in VALID_MCP_PROFILES:
        raise ValueError(
            f"Invalid MCP profile {profile!r}. Choose from: {sorted(VALID_MCP_PROFILES)}"
        )

    clean_token = (bearer_token or "").strip()
    if not is_loopback_host(host):
        if not allow_lan:
            raise ValueError(
                f"Privacy guard: refusing to bind MCP HTTP server to non-loopback host {host!r}. "
                "Bind to 127.0.0.1 (default), or pass allow_lan=True together with a strong bearer_token."
            )
        if not clean_token:
            raise ValueError(
                f"Security guard: non-loopback bind to {host!r} with allow_lan=True "
                "requires a non-empty bearer_token."
            )

    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int) or max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be a positive integer.")

    smb_enabled = prof in ("smb-agent", "full")
    eff_tool_count = tool_count if tool_count is not None else len(get_tools_for_profile(prof))

    if dispatch_message is not None:
        dispatcher = dispatch_message
    else:

        def dispatcher(frame: Any) -> Optional[Dict[str, Any]]:
            return handle_agent_jsonrpc_message(
                frame,
                profile=prof,
                allow_ledger_writes=allow_ledger_writes,
                data_dir=data_dir,
                inbox_dir=inbox_dir,
                default_ledger_path=default_ledger_path,
                default_rag_path=default_rag_path,
                default_protocol_version=DEFAULT_HTTP_PROTOCOL_VERSION,
            )

    class _McpHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(
            self,
            payload: Any,
            status: int = HTTPStatus.OK,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if int(status) >= 400:
                self.close_connection = True
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_empty(
            self,
            status: int,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _check_host(self) -> bool:
            srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if not host_hdr:
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32003, "message": "Forbidden: missing Host header"},
                    },
                    HTTPStatus.FORBIDDEN,
                )
                return False
            if not srv.allow_lan and host_hdr not in srv.allowed_hosts:
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32003, "message": f"Forbidden Host: {host_hdr!r}"},
                    },
                    HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        def _check_origin_and_auth(self) -> bool:
            if not self._check_host():
                return False
            srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
            origin = self.headers.get("Origin")
            if not _is_allowed_origin(origin, srv.allowed_origins):
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32003,
                            "message": f"Forbidden Origin: {origin!r}",
                        },
                    },
                    HTTPStatus.FORBIDDEN,
                )
                return False

            if srv.bearer_token:
                auth_header = self.headers.get("Authorization", "")
                parts = auth_header.split(" ", 1)
                supplied = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
                if not supplied or not hmac.compare_digest(
                    supplied.encode("utf-8"), srv.bearer_token.encode("utf-8")
                ):
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32001,
                                "message": "Unauthorized: valid Authorization: Bearer <token> header required.",
                            },
                        },
                        HTTPStatus.UNAUTHORIZED,
                        extra_headers={"WWW-Authenticate": "Bearer"},
                    )
                    return False
            return True

        def _read_body_bounded(self) -> Optional[bytes]:
            srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
            raw_len = self.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    length = int(raw_len.strip())
                except ValueError:
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Invalid Content-Length header."},
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return None
                if length < 0:
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Negative Content-Length header."},
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return None
                if length > srv.max_body_bytes:
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32013,
                                "message": f"Request body exceeds maximum allowed size ({srv.max_body_bytes} bytes).",
                            },
                        },
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    )
                    return None
                return self.rfile.read(length)

            # Reject missing Content-Length on HTTP/1.1 keep-alive connections (411 Length Required)
            self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32600,
                        "message": "Length Required: Content-Length header is required on POST /mcp.",
                    },
                },
                HTTPStatus.LENGTH_REQUIRED,
            )
            return None

        def _register_session(self, incoming_session: str) -> str:
            srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
            with srv.sessions_lock:
                if incoming_session and _SAFE_SESSION_RE.fullmatch(incoming_session) and incoming_session in srv.sessions:
                    srv.sessions.move_to_end(incoming_session)
                    return incoming_session
                session_id = secrets.token_hex(16)
                srv.sessions[session_id] = None
                while len(srv.sessions) > MAX_MCP_SESSIONS:
                    srv.sessions.popitem(last=False)
                return session_id

        def do_GET(self) -> None:
            if not self._check_host():
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
                self._send_json(
                    {
                        "status": "ok",
                        "server": "local-cpa",
                        "version": __version__,
                        "transport": "streamable-http",
                        "profile": srv.profile,
                        "smb_enabled": srv.smb_enabled,
                        "writes_enabled": srv.writes_enabled,
                        "tool_count": srv.tool_count,
                    },
                    HTTPStatus.OK,
                )
                return
            if path == "/mcp":
                self._send_json(
                    {"error": "Method Not Allowed: use POST /mcp for JSON-RPC requests or DELETE /mcp to close a session."},
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    extra_headers={"Allow": "POST, DELETE"},
                )
                return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path != "/mcp":
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
                return
            if not self._check_origin_and_auth():
                return
            srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
            sess = (self.headers.get("Mcp-Session-Id") or "").strip()
            if sess:
                with srv.sessions_lock:
                    srv.sessions.pop(sess, None)
            self._send_empty(HTTPStatus.NO_CONTENT)

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path != "/mcp":
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
                return
            if not self._check_origin_and_auth():
                return

            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Unsupported Media Type: Content-Type must be application/json."},
                    },
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                )
                return

            body = self._read_body_bounded()
            if body is None:
                return

            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    },
                    HTTPStatus.BAD_REQUEST,
                )
                return

            srv: LocalCPAMcpHttpServer = self.server  # type: ignore[assignment]
            incoming_session = (self.headers.get("Mcp-Session-Id") or "").strip()
            extra_headers: Dict[str, str] = {}

            if isinstance(payload, dict):
                if payload.get("method") == "initialize":
                    session_id = self._register_session(incoming_session)
                    extra_headers["Mcp-Session-Id"] = session_id
                elif incoming_session:
                    with srv.sessions_lock:
                        if incoming_session in srv.sessions:
                            srv.sessions.move_to_end(incoming_session)
                            extra_headers["Mcp-Session-Id"] = incoming_session
                        else:
                            self._send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": payload.get("id"),
                                    "error": {
                                        "code": -32004,
                                        "message": "Session not found or expired. Re-initialize to obtain a new Mcp-Session-Id.",
                                    },
                                },
                                HTTPStatus.NOT_FOUND,
                            )
                            return

                resp = dispatcher(payload)
                if resp is None:
                    self._send_empty(HTTPStatus.ACCEPTED, extra_headers=extra_headers)
                else:
                    self._send_json(resp, HTTPStatus.OK, extra_headers=extra_headers)
                return

            if isinstance(payload, list):
                if not payload:
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Invalid Request: empty JSON-RPC batch"},
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return

                if len(payload) > MAX_JSONRPC_BATCH_SIZE:
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": f"Invalid Request: JSON-RPC batch exceeds maximum of {MAX_JSONRPC_BATCH_SIZE} items",
                            },
                        },
                        HTTPStatus.BAD_REQUEST,
                    )
                    return

                has_init = any(isinstance(item, dict) and item.get("method") == "initialize" for item in payload)
                if has_init:
                    session_id = self._register_session(incoming_session)
                    extra_headers["Mcp-Session-Id"] = session_id
                elif incoming_session:
                    with srv.sessions_lock:
                        if incoming_session in srv.sessions:
                            srv.sessions.move_to_end(incoming_session)
                            extra_headers["Mcp-Session-Id"] = incoming_session
                        else:
                            self._send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": None,
                                    "error": {
                                        "code": -32004,
                                        "message": "Session not found or expired. Re-initialize to obtain a new Mcp-Session-Id.",
                                    },
                                },
                                HTTPStatus.NOT_FOUND,
                            )
                            return

                responses: List[Dict[str, Any]] = []
                for item in payload:
                    r = dispatcher(item)
                    if r is not None:
                        responses.append(r)

                if not responses:
                    self._send_empty(HTTPStatus.ACCEPTED, extra_headers=extra_headers)
                else:
                    self._send_json(responses, HTTPStatus.OK, extra_headers=extra_headers)
                return

            self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request: expected JSON object or batch array"},
                },
                HTTPStatus.BAD_REQUEST,
            )

    srv = LocalCPAMcpHttpServer((host, port), _McpHttpHandler)
    actual_port = srv.server_address[1]
    hosts_set = {
        f"127.0.0.1:{actual_port}",
        f"localhost:{actual_port}",
        f"[::1]:{actual_port}",
    }
    if actual_port == 80:
        hosts_set.update({"127.0.0.1", "localhost", "[::1]"})
    if allow_lan and host not in ("0.0.0.0", "::"):
        hosts_set.add(f"{host.lower()}:{actual_port}")
    origins_set = {f"http://{h}" for h in hosts_set} | {f"https://{h}" for h in hosts_set}

    srv.profile = prof
    srv.smb_enabled = smb_enabled
    srv.writes_enabled = bool(allow_ledger_writes)
    srv.allow_lan = bool(allow_lan)
    srv.tool_count = eff_tool_count
    srv.bearer_token = clean_token
    srv.max_body_bytes = max_body_bytes
    srv.allowed_hosts = frozenset(hosts_set)
    srv.allowed_origins = frozenset(origins_set)
    srv.sessions = OrderedDict()
    srv.sessions_lock = threading.Lock()
    return srv


def serve_mcp_http(
    *,
    host: str = "127.0.0.1",
    port: int = 8743,
    profile: str = "smb-agent",
    allow_ledger_writes: bool = False,
    allow_lan: bool = False,
    bearer_token: Optional[str] = None,
    data_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
    default_ledger_path: Optional[Path] = None,
    default_rag_path: Optional[Path] = None,
    dispatch_message: Optional[Callable[[Any], Optional[Dict[str, Any]]]] = None,
    tool_count: Optional[int] = None,
    max_body_bytes: int = MAX_HTTP_BODY_BYTES,
) -> None:
    """Start the LocalCPA Streamable HTTP MCP server and block until Ctrl+C."""
    srv = create_mcp_http_server(
        host=host,
        port=port,
        profile=profile,
        allow_ledger_writes=allow_ledger_writes,
        allow_lan=allow_lan,
        bearer_token=bearer_token,
        data_dir=data_dir,
        inbox_dir=inbox_dir,
        default_ledger_path=default_ledger_path,
        default_rag_path=default_rag_path,
        dispatch_message=dispatch_message,
        tool_count=tool_count,
        max_body_bytes=max_body_bytes,
    )
    actual_port = srv.server_address[1]
    if allow_lan and not is_loopback_host(host):
        print(
            f"WARNING: LocalCPA MCP HTTP server listening on non-loopback {host}:{actual_port} "
            "(Bearer token required; put behind TLS before exposing outside a trusted LAN).",
            file=sys.stderr,
            flush=True,
        )
    print(
        f"LocalCPA Streamable HTTP MCP server listening on http://{host}:{actual_port}/mcp "
        f"(profile={srv.profile}, writes={'enabled' if srv.writes_enabled else 'draft-only'}, "
        f"tools={srv.tool_count}) · Ctrl+C to stop",
        file=sys.stderr,
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped LocalCPA Streamable HTTP MCP server.", file=sys.stderr, flush=True)
    finally:
        srv.server_close()
