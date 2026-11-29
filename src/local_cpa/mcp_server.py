"""
LocalCPA Zero-Dependency Stdio MCP Server (JSON-RPC 2.0, MCP 2024-11-05).
Exposes:
  - 17 dedicated typed deterministic Python Decimal GAAP / GASB / Single Audit / Tax calculators
  - 11 immutable NoCRUD SQLite double-entry ledger, GASB encumbrance, and workpaper export tools
  - 2 local Hybrid BM25 + Bigram TF-IDF RRF standards RAG tools
  - Built-in CPA system prompt via MCP prompts/list & prompts/get
100% local, zero cloud egress, zero external dependencies.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from . import __version__, get_default_ledger_path, get_default_rag_db_path
from .calc import TOOL_DEFINITIONS as CALC_TOOLS, dispatch_calc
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

SERVER_INFO = {"name": "local-cpa", "version": __version__}

LEDGER_AND_RAG_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "ledger_init",
        "description": "Initialize an immutable NoCRUD SQLite double-entry ledger with Commercial US GAAP ('commercial') or GASB Municipal Fund Accounting ('gasb-municipal') chart of accounts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "template": {"type": "string", "enum": ["gasb-municipal", "commercial"], "default": "gasb-municipal"},
                "db_path": {"type": "string", "description": "Optional custom path to SQLite ledger file"},
            },
        },
    },
    {
        "name": "ledger_post",
        "description": "Post an atomic, balanced, SHA-256 hash-chained journal entry to the immutable ledger. Unbalanced entries are rejected.",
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
        "description": "Post an immutable reversing journal entry for a prior entry_id (never updates or deletes history).",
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
        "description": "Generate a Trial Balance from the immutable ledger (optionally filtered by fund_code and as_of date).",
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
        "description": "Cryptographically verify the entire SHA-256 hash chain and double-entry balance of every entry in the ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {"db_path": {"type": "string"}},
        },
    },
    {
        "name": "ledger_gasb34_bridge",
        "description": "Compute the GASB 34 reconciliation from Governmental Funds Net Change in Fund Balances to Government-Wide Change in Net Position directly from posted ledger entries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "depreciation": {"type": "number", "default": 0.0},
                "prior_unavail_inflow": {"type": "number", "default": 0.0},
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
        "description": "Liquidate a GASB PO encumbrance at its original encumbered amount and record the actual expenditure at the invoice amount.",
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
        "description": "Generate a GASB Budget-vs-Actual schedule showing Adopted Appropriations, Actual Expenditures, Outstanding Encumbrances, and Available Unencumbered Balance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "fund_code": {"type": "string", "default": "GF"},
                "db_path": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_export",
        "description": "Export the immutable ledger as Git-diffable Beancount plain-text ('beancount'), audit-ready General Ledger CSV ('csv'), or Markdown Trial Balance ('markdown').",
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

MCP_TOOLS: List[Dict[str, Any]] = CALC_TOOLS + LEDGER_AND_RAG_TOOLS
_CALC_NAMES = {t["name"] for t in CALC_TOOLS}


def load_system_prompt() -> str:
    p = Path(__file__).resolve().parent / "prompts" / "cpa_system_prompt.md"
    if p.is_file():
        return p.read_text(encoding="utf-8")
    return "You are LocalCPA, a rigorous local accounting assistant. Offload all calculations to deterministic tools."


def _ledger_db(args: Dict[str, Any]) -> Path:
    return Path(args["db_path"]).expanduser() if args.get("db_path") else get_default_ledger_path()


def _rag_db(args: Dict[str, Any]) -> Path:
    return Path(args["db_path"]).expanduser() if args.get("db_path") else get_default_rag_db_path()


def handle_tool_call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name in _CALC_NAMES or name == "acct_calc":
        return dispatch_calc(name, args)

    if name == "ledger_init":
        return init_ledger(_ledger_db(args), template=args.get("template", "gasb-municipal"))
    if name == "ledger_post":
        return post_entry(
            _ledger_db(args),
            args["entry_date"],
            args["fund_code"],
            args["description"],
            args["lines"],
            reference=args.get("reference", ""),
        )
    if name == "ledger_reverse":
        return reverse_entry(_ledger_db(args), int(args["entry_id"]), args["reversal_date"], args.get("reason", "Correction"))
    if name == "ledger_trial_balance":
        return trial_balance(
            _ledger_db(args),
            fund_code=args.get("fund_code"),
            as_of=args.get("as_of"),
            include_budgetary=bool(args.get("include_budgetary", False)),
        )
    if name == "ledger_verify_chain":
        return verify_chain(_ledger_db(args))
    if name == "ledger_gasb34_bridge":
        return gasb34_bridge_from_ledger(
            _ledger_db(args),
            depreciation=float(args.get("depreciation", 0.0)),
            prior_unavail_inflow=float(args.get("prior_unavail_inflow", 0.0)),
        )
    if name == "ledger_post_budget":
        return post_budget(
            _ledger_db(args),
            args["entry_date"],
            args.get("fund_code", "GF"),
            args["estimated_revenues"],
            args["appropriations"],
            reference=args.get("reference", "ADOPTED-BUDGET"),
        )
    if name == "ledger_encumber":
        return encumber(
            _ledger_db(args),
            args["entry_date"],
            args.get("fund_code", "GF"),
            args["amount"],
            args["po_number"],
            args["description"],
        )
    if name == "ledger_liquidate_encumbrance":
        return liquidate_encumbrance(
            _ledger_db(args),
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
        return budget_vs_actual(_ledger_db(args), fund_code=args.get("fund_code", "GF"))
    if name == "ledger_export":
        fmt = str(args.get("format", "beancount")).lower()
        db = _ledger_db(args)
        fc = args.get("fund_code")
        if fmt == "beancount":
            return {"format": "beancount", "content": export_beancount(db, fund_code=fc)}
        if fmt == "csv":
            return {"format": "csv", "content": export_csv(db, fund_code=fc)}
        if fmt == "markdown":
            return {"format": "markdown", "content": export_trial_balance_md(db, fund_code=fc, as_of=args.get("as_of"))}
        return {"error": f"Unsupported export format: {fmt}"}

    if name == "rag_search":
        hits = search_index(
            query=args["query"],
            db_path=_rag_db(args),
            top_k=int(args.get("top_k", 6)),
            domain=args.get("domain", "all"),
            hybrid=True,
        )
        return {"hits": hits, "count": len(hits)}
    if name == "rag_stats":
        return rag_stats(_rag_db(args))

    return {"error": f"Unknown tool: {name}"}


def _send(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}, "prompts": {}},
                    "serverInfo": SERVER_INFO,
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
        elif method == "prompts/list":
            _send({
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
            })
        elif method == "prompts/get":
            if params.get("name") == "cpa_workbench_prompt":
                _send({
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
                })
            else:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Unknown prompt"}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                res = handle_tool_call(tname, targs)
                is_err = isinstance(res, dict) and "error" in res
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                        "isError": is_err,
                    },
                })
            except Exception as exc:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                        "isError": True,
                    },
                })
        elif req_id is not None:
            _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()
