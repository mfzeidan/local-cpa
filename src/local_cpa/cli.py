"""Unified CLI (`local-cpa`) for LocalCPA: local browser UI, setup wizard, doctor, calculators, immutable ledger, Hybrid RAG, and MCP server."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, get_default_ledger_path, get_default_rag_db_path
from .calc import TOOL_DEFINITIONS, dispatch_calc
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
    trial_balance,
    verify_chain,
)
from .mcp_server import load_system_prompt, main as mcp_main
from .rag import ingest_path, rag_stats, search_index
from .setup_wizard import configure_mcp_client, run_doctor
from .web import serve_web


def main() -> None:
    p = argparse.ArgumentParser(
        prog="local-cpa",
        description="LocalCPA: 100% local deterministic accounting, US GAAP, GASB, Single Audit & Tax workbench.",
    )
    p.add_argument("--version", action="version", version=f"local-cpa {__version__}")
    sub = p.add_subparsers(dest="group", required=True)

    # --- web ---
    sp_web = sub.add_parser("web", help="Launch the zero-dependency offline browser workbench (http://127.0.0.1:8742)")
    sp_web.add_argument("--host", default="127.0.0.1")
    sp_web.add_argument("--port", type=int, default=8742)
    sp_web.add_argument("--no-browser", action="store_true")
    sp_web.add_argument("--allow-remote-unsafe", action="store_true", help="Explicitly opt into binding a non-loopback host")
    sp_web.add_argument("--ledger", type=Path, default=None)
    sp_web.add_argument("--rag-db", type=Path, default=None)

    # --- doctor ---
    sp_doc = sub.add_parser("doctor", help="Check LocalCPA health, ledger hash chain, RAG index, and local LLM servers")
    sp_doc.add_argument("--no-probe", action="store_true", help="Skip localhost LLM port probing")

    # --- setup ---
    sp_set = sub.add_parser("setup", help="Auto-configure an MCP client (Claude Desktop, Cursor, omp) with LocalCPA")
    sp_set.add_argument("--client", required=True, choices=["claude", "cursor", "omp", "print"])
    sp_set.add_argument("--dry-run", action="store_true", help="Preview changes without writing config file")

    # --- mcp ---
    sub.add_parser("mcp", help="Run the stdio JSON-RPC MCP server")

    # --- prompt ---
    sub.add_parser("prompt", help="Print the battle-tested LocalCPA system prompt")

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
    sp.add_argument("--template", choices=["gasb-municipal", "commercial"], default="gasb-municipal")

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

    sp = aud_sub.add_parser("gl", help="Run AU-C 240 Journal Entry Testing on a LocalCPA ledger or GL CSV")
    sp.add_argument("--db", type=Path, default=get_default_ledger_path())
    sp.add_argument("--csv-file", type=Path, default=None)
    sp.add_argument("--round-threshold", default="1000")

    args = p.parse_args()

    if args.group == "web":
        serve_web(
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
            ledger_path=args.ledger,
            rag_path=args.rag_db,
            allow_remote_unsafe=args.allow_remote_unsafe,
        )
        return

    if args.group == "doctor":
        print(json.dumps(run_doctor(probe_llms=not args.no_probe), indent=2))
        return

    if args.group == "setup":
        print(json.dumps(configure_mcp_client(args.client, dry_run=args.dry_run), indent=2))
        return

    if args.group == "mcp":
        mcp_main()
        return

    if args.group == "prompt":
        print(load_system_prompt())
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
            res = audit_bank_csv(txt, opening_balance=args.opening, closing_balance=args.closing, large_round_threshold=args.round_threshold)
        else:
            if args.csv_file:
                txt = args.csv_file.expanduser().read_text(encoding="utf-8-sig")
                res = audit_gl_anomalies(csv_text=txt, round_dollar_threshold=args.round_threshold)
            else:
                res = audit_gl_anomalies(db_path=args.db, round_dollar_threshold=args.round_threshold)
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
