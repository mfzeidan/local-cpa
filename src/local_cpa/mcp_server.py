"""
LocalCPA Zero-Dependency Stdio & Streamable HTTP MCP Server (JSON-RPC 2.0, MCP 2024-11-05).
- 45 core deterministic tools (typed Python Decimal GAAP / GASB / Single Audit / Tax calculators,
  append-only SQLite double-entry ledger & GASB encumbrance tools, intake/audit & workbook
  inspection tools, and local Hybrid BM25 + Bigram TF-IDF RRF standards RAG tools)
- 25 opt-in Zero-Screen SMB Agent tools (`--profile smb-agent` or `--profile full` for all 70)
- Built-in CPA system prompt via MCP prompts/list & prompts/get
- Strict path confinement (all db_path arguments confined inside LOCAL_CPA_HOME)
- Safe stdio write default: direct ledger writes are blocked unless `--allow-direct-post`
  or `LOCAL_CPA_MCP_ALLOW_WRITES=1` is explicitly enabled
- Hardened JSON-RPC 2.0 framing (handles malformed frames, ping, and silent notifications cleanly)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, get_data_dir, get_default_ledger_path, get_default_rag_db_path
from .calc import TOOL_DEFINITIONS as CALC_TOOLS, dispatch_calc, to_bool
from .intake import INTAKE_TOOL_DEFINITIONS, audit_bank_csv, audit_gl_anomalies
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
    trial_balance,
    verify_chain,
)
from .rag import rag_stats, search_index
from .workbook_audit import (
    WORKBOOK_TOOL_DEFINITIONS,
    inspect_workbook,
    query_sheet_exact,
    reconcile_workbook_sheets,
)

SERVER_INFO = {"name": "local-cpa", "version": __version__}

LEDGER_WRITE_TOOLS = {
    "ledger_init",
    "ledger_post",
    "ledger_reverse",
    "ledger_post_budget",
    "ledger_encumber",
    "ledger_liquidate_encumbrance",
}

LEDGER_AND_RAG_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "ledger_init",
        "description": "Initialize an append-only SQLite double-entry ledger with Commercial US GAAP ('commercial'), GASB Municipal Fund Accounting ('gasb-municipal'), or Small Business Schedule C / 1120-S / 1065 / Schedule E ('schedule-c-cash', 's-corp-1120s', 'partnership-1065', 'schedule-e-rental') chart of accounts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "template": {
                    "type": "string",
                    "enum": [
                        "gasb-municipal",
                        "commercial",
                        "schedule-c-cash",
                        "s-corp-1120s",
                        "partnership-1065",
                        "schedule-e-rental",
                    ],
                    "default": "gasb-municipal",
                },
                "db_path": {"type": "string", "description": "Optional filename/path strictly inside LOCAL_CPA_HOME"},
            },
        },
    },
    {
        "name": "ledger_post",
        "description": "Post an atomic, balanced, hash-chained journal entry to the append-only ledger. Unbalanced entries or invalid YYYY-MM-DD dates are rejected.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_date": {"type": "string", "description": "YYYY-MM-DD"},
                "fund_code": {"type": "string", "description": "Fund code (e.g. MAIN, GF, SRF, CPF, DSF, EF)"},
                "description": {"type": "string"},
                "reference": {"type": "string", "default": ""},
                "lines": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "account_code": {"type": "string"},
                            "side": {"type": "string", "enum": ["DR", "CR"]},
                            "amount": {"type": "number"},
                            "debit": {"type": "number"},
                            "credit": {"type": "number"},
                            "memo": {"type": "string"},
                        },
                        "required": ["account_code"],
                    },
                },
                "db_path": {"type": "string"},
            },
            "required": ["entry_date", "fund_code", "description", "lines"],
        },
    },
    {
        "name": "ledger_reverse",
        "description": "Post a single-use reversing journal entry for a prior entry_id (never updates or deletes history; each entry can only be reversed once).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "integer"},
                "reversal_date": {"type": "string", "description": "YYYY-MM-DD"},
                "reason": {"type": "string", "default": "Correction"},
                "db_path": {"type": "string"},
            },
            "required": ["entry_id", "reversal_date"],
        },
    },
    {
        "name": "ledger_trial_balance",
        "description": "Generate a Trial Balance from the ledger (read-only; optionally filtered by fund_code and as_of YYYY-MM-DD).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "fund_code": {"type": "string"},
                "as_of": {"type": "string"},
                "include_budgetary": {"type": "boolean", "default": False},
                "db_path": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_verify_chain",
        "description": "Verify the hash chain and double-entry balance of every entry in an existing ledger (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {"db_path": {"type": "string"}},
        },
    },
    {
        "name": "ledger_gasb34_bridge",
        "description": "Compute the GASB 34 reconciliation from Governmental Funds Net Change in Fund Balances to Government-Wide Change in Net Position directly from posted ledger entries (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "depreciation": {"type": "number", "default": 0.0},
                "prior_unavail_inflow": {"type": "number", "default": 0.0},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "db_path": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_post_budget",
        "description": "Post a GASB legally adopted annual budget (Estimated Revenues, Appropriations, Budgetary Fund Balance).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_date": {"type": "string"},
                "fund_code": {"type": "string", "default": "GF"},
                "estimated_revenues": {"type": "number"},
                "appropriations": {"type": "number"},
                "reference": {"type": "string", "default": "ADOPTED-BUDGET"},
                "db_path": {"type": "string"},
            },
            "required": ["entry_date", "estimated_revenues", "appropriations"],
        },
    },
    {
        "name": "ledger_encumber",
        "description": "Record a GASB governmental purchase-order encumbrance (DR Encumbrances / CR Reserve for Encumbrances).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_date": {"type": "string"},
                "fund_code": {"type": "string", "default": "GF"},
                "amount": {"type": "number"},
                "po_number": {"type": "string"},
                "description": {"type": "string"},
                "db_path": {"type": "string"},
            },
            "required": ["entry_date", "amount", "po_number", "description"],
        },
    },
    {
        "name": "ledger_liquidate_encumbrance",
        "description": "Atomically liquidate an existing GASB PO encumbrance and record the actual expenditure. Rejects unencumbered POs or over-liquidation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_date": {"type": "string"},
                "fund_code": {"type": "string", "default": "GF"},
                "encumbered_amount": {"type": "number"},
                "actual_amount": {"type": "number"},
                "expenditure_account": {"type": "string", "description": "e.g. '5010', '5020', '5800'"},
                "po_number": {"type": "string"},
                "description": {"type": "string"},
                "payable_or_cash_account": {"type": "string", "default": "2010"},
                "db_path": {"type": "string"},
            },
            "required": ["entry_date", "encumbered_amount", "actual_amount", "expenditure_account", "po_number", "description"],
        },
    },
    {
        "name": "ledger_budget_vs_actual",
        "description": "Generate a GASB Budget-vs-Actual schedule (optionally bounded by start_date / end_date YYYY-MM-DD; read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "fund_code": {"type": "string", "default": "GF"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "db_path": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_export",
        "description": "Export the ledger as Git-diffable Beancount ('beancount'), formula-safe CSV ('csv'), or Markdown Trial Balance ('markdown') (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["beancount", "csv", "markdown"], "default": "beancount"},
                "fund_code": {"type": "string"},
                "as_of": {"type": "string"},
                "db_path": {"type": "string"},
            },
        },
    },
    {
        "name": "rag_search",
        "description": "Search the local public-domain accounting, tax, audit, and OMB 2 CFR Part 200 standards index using Hybrid BM25 + Bigram TF-IDF RRF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "default": 6},
                "domain": {"type": "string", "enum": ["all", "fasb", "gasb", "tax", "audit", "general"], "default": "all"},
                "db_path": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "rag_stats",
        "description": "Return document and chunk counts for the local standards RAG index.",
        "inputSchema": {
            "type": "object",
            "properties": {"db_path": {"type": "string"}},
        },
    },
]

MCP_TOOLS: List[Dict[str, Any]] = CALC_TOOLS + LEDGER_AND_RAG_TOOLS + INTAKE_TOOL_DEFINITIONS + WORKBOOK_TOOL_DEFINITIONS
_CALC_NAMES = {t["name"] for t in CALC_TOOLS}


def load_system_prompt() -> str:
    p = Path(__file__).resolve().parent / "prompts" / "cpa_system_prompt.md"
    if p.is_file():
        return p.read_text(encoding="utf-8")
    return "You are LocalCPA, a rigorous local accounting assistant. Offload all calculations to deterministic tools."


def resolve_confined_db_path(
    raw: Optional[str],
    default_path: Path,
    allow_unconfined: bool = False,
    *,
    data_dir: Optional[Path] = None,
) -> Path:
    """
    Confine any model/client-supplied db_path strictly inside LOCAL_CPA_HOME (or explicit data_dir).
    Prevents arbitrary directory/file creation or path traversal outside the LocalCPA workspace.
    """
    if not raw:
        return default_path
    root = (Path(data_dir).expanduser() if data_dir is not None else get_data_dir()).resolve()
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = (root / cand).resolve()
    else:
        cand = cand.resolve()
    if not allow_unconfined:
        try:
            cand.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"Access denied: db_path '{raw}' must stay inside LOCAL_CPA_HOME ({root})."
            ) from exc
    return cand


def resolve_confined_workbook_path(
    raw: Optional[str],
    *,
    allow_unconfined: bool = False,
    data_dir: Optional[Path] = None,
) -> Path:
    """
    Confine any model/client-supplied workbook path strictly inside LOCAL_CPA_HOME (or explicit data_dir).
    Prevents arbitrary host file reads or path traversal outside the LocalCPA workspace.
    """
    if not raw or not isinstance(raw, str) or not raw.strip():
        raise ValueError("Missing required argument: 'path'.")
    root = (Path(data_dir).expanduser() if data_dir is not None else get_data_dir()).resolve()
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = (root / cand).resolve()
    else:
        cand = cand.resolve()
    if not allow_unconfined:
        try:
            cand.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"Access denied: path '{raw}' must stay inside LOCAL_CPA_HOME ({root})."
            ) from exc
    return cand


def handle_tool_call(
    name: str,
    args: Dict[str, Any],
    *,
    allow_ledger_writes: bool = True,
    allow_unconfined_paths: bool = False,
    default_ledger_path: Optional[Path] = None,
    default_rag_path: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    if not isinstance(args, dict):
        return {"error": "Tool arguments must be a JSON object."}

    if name in _CALC_NAMES or name == "acct_calc":
        return dispatch_calc(name, args)

    if not allow_ledger_writes and name in LEDGER_WRITE_TOOLS:
        return {
            "error": (
                f"Tool '{name}' is blocked in read-only mode (allow_ledger_writes=False). "
                "Start the MCP server with --allow-direct-post (or LOCAL_CPA_MCP_ALLOW_WRITES=1) "
                "or enable ledger writes explicitly to post."
            )
        }

    eff_data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else None
    base_ledger = default_ledger_path or (
        eff_data_dir / "ledger.sqlite" if eff_data_dir is not None else get_default_ledger_path()
    )
    base_rag = default_rag_path or (
        eff_data_dir / "rag_index.sqlite" if eff_data_dir is not None else get_default_rag_db_path()
    )

    if name.startswith("ledger_"):
        db = resolve_confined_db_path(
            args.get("db_path"),
            base_ledger,
            allow_unconfined=allow_unconfined_paths,
            data_dir=eff_data_dir,
        )
        if name == "ledger_init":
            return init_ledger(db, template=args.get("template", "gasb-municipal"))
        if name == "ledger_post":
            return post_entry(
                db,
                args["entry_date"],
                args["fund_code"],
                args["description"],
                args["lines"],
                reference=args.get("reference", ""),
            )
        if name == "ledger_reverse":
            return reverse_entry(db, int(args["entry_id"]), args["reversal_date"], args.get("reason", "Correction"))
        if name == "ledger_trial_balance":
            return trial_balance(
                db,
                fund_code=args.get("fund_code"),
                as_of=args.get("as_of"),
                include_budgetary=to_bool(args.get("include_budgetary", False)),
            )
        if name == "ledger_verify_chain":
            return verify_chain(db)
        if name == "ledger_gasb34_bridge":
            return gasb34_bridge_from_ledger(
                db,
                depreciation=args.get("depreciation", "0"),
                prior_unavail_inflow=args.get("prior_unavail_inflow", "0"),
                start_date=args.get("start_date"),
                end_date=args.get("end_date"),
            )
        if name == "ledger_post_budget":
            return post_budget(
                db,
                args["entry_date"],
                args.get("fund_code", "GF"),
                args["estimated_revenues"],
                args["appropriations"],
                reference=args.get("reference", "ADOPTED-BUDGET"),
            )
        if name == "ledger_encumber":
            return encumber(
                db,
                args["entry_date"],
                args.get("fund_code", "GF"),
                args["amount"],
                args["po_number"],
                args["description"],
            )
        if name == "ledger_liquidate_encumbrance":
            return liquidate_encumbrance(
                db,
                args["entry_date"],
                args.get("fund_code", "GF"),
                args["encumbered_amount"],
                args["actual_amount"],
                args["expenditure_account"],
                args["po_number"],
                args["description"],
                payable_or_cash_account=args.get("payable_or_cash_account", "2010"),
            )
        if name == "ledger_budget_vs_actual":
            return budget_vs_actual(
                db,
                fund_code=args.get("fund_code", "GF"),
                start_date=args.get("start_date"),
                end_date=args.get("end_date"),
            )
        if name == "ledger_export":
            fmt = str(args.get("format", "beancount")).lower()
            fc = args.get("fund_code")
            if fmt == "beancount":
                return {"format": "beancount", "content": export_beancount(db, fund_code=fc)}
            if fmt == "csv":
                return {"format": "csv", "content": export_csv(db, fund_code=fc)}
            if fmt == "markdown":
                return {"format": "markdown", "content": export_trial_balance_md(db, fund_code=fc, as_of=args.get("as_of"))}
            return {"error": f"Unsupported export format: {fmt}"}

    if name.startswith("rag_"):
        rdb = resolve_confined_db_path(
            args.get("db_path"),
            base_rag,
            allow_unconfined=allow_unconfined_paths,
            data_dir=eff_data_dir,
        )
        if name == "rag_search":
            hits = search_index(
                query=args["query"],
                db_path=rdb,
                top_k=int(args.get("top_k", 6)),
                domain=args.get("domain", "all"),
                hybrid=True,
            )
            return {"hits": hits, "count": len(hits)}
        if name == "rag_stats":
            return rag_stats(rdb)

    if name == "audit_bank_csv":
        try:
            if "csv_text" not in args:
                return {"error": "Missing required argument: 'csv_text'."}
            return audit_bank_csv(
                csv_text=args["csv_text"],
                opening_balance=args.get("opening_balance"),
                closing_balance=args.get("closing_balance"),
                large_round_threshold=args.get("large_round_threshold", 1000),
                max_exceptions=args.get("max_exceptions", 200),
            )
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
    if name == "audit_gl_anomalies":
        csv_text = args.get("csv_text")
        db = (
            None
            if csv_text is not None
            else resolve_confined_db_path(
                args.get("db_path"),
                base_ledger,
                allow_unconfined=allow_unconfined_paths,
                data_dir=eff_data_dir,
            )
        )
        try:
            return audit_gl_anomalies(
                db_path=db,
                csv_text=csv_text,
                round_dollar_threshold=args.get("round_dollar_threshold", 1000),
                max_exceptions=args.get("max_exceptions", 200),
            )
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    if name == "workbook_inspect":
        try:
            wb_path = resolve_confined_workbook_path(
                args.get("path"), allow_unconfined=allow_unconfined_paths, data_dir=eff_data_dir
            )
            return inspect_workbook(
                wb_path,
                preview_rows=args.get("preview_rows", 10),
            )
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    if name == "workbook_query":
        try:
            wb_path = resolve_confined_workbook_path(
                args.get("path"), allow_unconfined=allow_unconfined_paths, data_dir=eff_data_dir
            )
            return query_sheet_exact(
                wb_path,
                sheet=args.get("sheet"),
                filters=args.get("filters"),
                contains=args.get("contains"),
                group_by=args.get("group_by"),
                sum_columns=args.get("sum_columns"),
                limit=args.get("limit", 100),
            )
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    if name == "workbook_reconcile":
        try:
            wb_path = resolve_confined_workbook_path(
                args.get("path"), allow_unconfined=allow_unconfined_paths, data_dir=eff_data_dir
            )
            right_raw = args.get("right_path")
            right_wb_path = (
                resolve_confined_workbook_path(
                    right_raw, allow_unconfined=allow_unconfined_paths, data_dir=eff_data_dir
                )
                if right_raw is not None
                else None
            )
            for req_key in ("left_sheet", "right_sheet", "left_key", "right_key", "left_amount", "right_amount"):
                if req_key not in args:
                    return {"error": f"Missing required argument: '{req_key}'."}
            return reconcile_workbook_sheets(
                wb_path,
                left_sheet=args["left_sheet"],
                right_sheet=args["right_sheet"],
                left_key=args["left_key"],
                right_key=args["right_key"],
                left_amount=args["left_amount"],
                right_amount=args["right_amount"],
                right_path=right_wb_path,
            )
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    return {"error": f"Unknown tool: {name}"}


def _send(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle_jsonrpc_message(
    req: Any,
    *,
    allow_ledger_writes: bool = True,
    data_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Process one parsed JSON-RPC 2.0 frame. Returns response dict, or None for notifications."""
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object"}}

    has_id = "id" in req and req["id"] is not None
    req_id = req.get("id")
    method = req.get("method")
    if not isinstance(method, str) or not method:
        if has_id:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request: missing method"}}
        return None

    # JSON-RPC 2.0 notifications (no id, or notifications/*) MUST NOT receive a response
    if not has_id or method.startswith("notifications/"):
        return None

    params = req.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: expected JSON object"}}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "prompts/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "prompts": [
                    {
                        "name": "cpa_workbench_prompt",
                        "description": "Battle-tested LocalCPA system prompt enforcing zero mental math, mandatory JE tie-outs, authoritative citations, and strict missing-data abstention.",
                    }
                ]
            },
        }
    if method == "prompts/get":
        if params.get("name") == "cpa_workbench_prompt":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "description": "LocalCPA system prompt",
                    "messages": [{"role": "user", "content": {"type": "text", "text": load_system_prompt()}}],
                },
            }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Unknown prompt"}}
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        try:
            res = handle_tool_call(tname, targs, allow_ledger_writes=allow_ledger_writes, data_dir=data_dir)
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

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main(argv: Optional[List[str]] = None) -> None:
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    # When launched via `localcpa mcp`, sys.argv[1] is the parent subcommand "mcp"
    if argv is None and raw_argv and raw_argv[0] == "mcp":
        raw_argv = raw_argv[1:]

    parser = argparse.ArgumentParser(
        prog="localcpa-mcp",
        description=(
            "LocalCPA JSON-RPC 2.0 MCP server (stdio or Streamable HTTP; "
            "read-only ledger writes by default, opt-in zero-screen SMB agent mode)."
        ),
    )
    parser.add_argument(
        "--allow-direct-post",
        action="store_true",
        default=False,
        help="Explicitly allow direct ledger write / finalization tools via MCP.",
    )
    parser.add_argument(
        "--enable-smb",
        action="store_true",
        default=False,
        help="Enable opt-in Zero-Screen SMB Agent tools alongside the 45 core tools (sets profile=full).",
    )
    parser.add_argument(
        "--profile",
        choices=["core", "smb-agent", "full"],
        default=None,
        help="MCP tool profile: 'core' (default 45 tools), 'smb-agent' (25 zero-screen SMB tools), or 'full' (all 70).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport: 'stdio' (default) or 'http' (Streamable HTTP on 127.0.0.1 for Grok Bot / remote-style clients).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for --transport http (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8743, help="Bind port for --transport http (default: 8743).")
    parser.add_argument(
        "--allow-lan",
        action="store_true",
        default=False,
        help="Allow binding --transport http to a non-loopback interface (requires --bearer-token or --generate-token).",
    )
    parser.add_argument(
        "--bearer-token",
        default=None,
        help="Optional Bearer token required in Authorization header for --transport http (or set LOCAL_CPA_MCP_TOKEN).",
    )
    parser.add_argument(
        "--generate-token",
        action="store_true",
        default=False,
        help="Auto-generate a random 256-bit Bearer token for --transport http (default unless --allow-unauthenticated-loopback is set).",
    )
    parser.add_argument(
        "--allow-unauthenticated-loopback",
        action="store_true",
        default=False,
        help="Disable automatic Bearer token generation on 127.0.0.1 for --transport http (not recommended).",
    )
    parser.add_argument(
        "--inbox-dir",
        type=Path,
        default=None,
        help="Optional confined local directory from which SMB agent tools may import CSV/JSON/receipt files by path.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override LOCAL_CPA_HOME directory for SMB workspaces.",
    )
    parsed = parser.parse_args(raw_argv)

    env_writes = os.environ.get("LOCAL_CPA_MCP_ALLOW_WRITES", "").strip().lower()
    allow_writes = bool(parsed.allow_direct_post) or env_writes in ("1", "true", "yes")

    env_smb = os.environ.get("LOCAL_CPA_MCP_ENABLE_SMB", "").strip().lower()
    env_profile = os.environ.get("LOCAL_CPA_MCP_PROFILE", "").strip().lower()
    if parsed.profile is not None:
        profile = parsed.profile
    elif parsed.enable_smb or env_smb in ("1", "true", "yes"):
        profile = "full"
    elif env_profile in ("core", "smb-agent", "full"):
        profile = env_profile
    else:
        profile = "core"

    if parsed.transport == "http":
        import secrets
        from .agent_mcp import serve_mcp_http

        env_token = os.environ.get("LOCAL_CPA_MCP_TOKEN", "").strip()
        cli_token = (parsed.bearer_token or "").strip()
        token = cli_token or env_token or None
        token_generated = False
        if not token and (parsed.generate_token or not parsed.allow_unauthenticated_loopback):
            token = secrets.token_urlsafe(32)
            token_generated = True
            print(f"Generated LocalCPA MCP Bearer token: {token}", file=sys.stderr, flush=True)
        elif token:
            source = "--bearer-token" if cli_token else "LOCAL_CPA_MCP_TOKEN"
            print(
                f"LocalCPA MCP Bearer auth enabled (token supplied via {source}; hidden from stderr).",
                file=sys.stderr,
                flush=True,
            )
        print(
            "IRC § 7216 Privacy Notice: Sending identifiable client Tax Return Information to any cloud LLM "
            "(Grok Bot, Claude, ChatGPT) triggers standalone written taxpayer consent (Rev. Proc. 2013-14). "
            "Use local 127.0.0.1 models (Ollama / llama.cpp) for zero-consent CPA firm work.",
            file=sys.stderr,
            flush=True,
        )
        if token_generated:
            auth_flag = f' --header "Authorization: Bearer {token}"'
        elif token:
            auth_flag = ' --header "Authorization: Bearer $LOCAL_CPA_MCP_TOKEN"'
        else:
            auth_flag = ""
        print(
            f"Grok CLI / Bot setup: grok mcp add --transport http{auth_flag} localcpa http://{parsed.host}:{parsed.port}/mcp",
            file=sys.stderr,
            flush=True,
        )
        serve_mcp_http(
            host=parsed.host,
            port=parsed.port,
            profile=profile,
            allow_ledger_writes=allow_writes,
            allow_lan=bool(parsed.allow_lan),
            bearer_token=token,
            data_dir=parsed.data_dir,
            inbox_dir=parsed.inbox_dir,
        )
        return

    if profile == "core" and parsed.data_dir is None and parsed.inbox_dir is None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            resp = handle_jsonrpc_message(req, allow_ledger_writes=allow_writes)
            if resp is not None:
                _send(resp)
        return

    from .agent_mcp import handle_agent_jsonrpc_message

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        resp = handle_agent_jsonrpc_message(
            req,
            profile=profile,
            allow_ledger_writes=allow_writes,
            data_dir=parsed.data_dir,
            inbox_dir=parsed.inbox_dir,
        )
        if resp is not None:
            _send(resp)


if __name__ == "__main__":
    main()
