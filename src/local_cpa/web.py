"""
LocalCPA Zero-Dependency Local Browser Workbench (`local-cpa web`).
- Pure Python stdlib (`http.server` + `urllib`) — zero npm, zero CDN, works 100% air-gapped/offline
- Strictly binds to 127.0.0.1 (IRC § 7216 privacy by default)
- 4 tabs: Deterministic Calculators (17), Immutable Ledger + GASB Budgets & Exports, Hybrid Standards RAG, Private Local LLM Chat with automatic tool-calling
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    post_budget,
    post_entry,
    trial_balance,
    verify_chain,
)
from .mcp_server import MCP_TOOLS, handle_tool_call, load_system_prompt
from .rag import rag_stats, search_index
from .setup_wizard import detect_local_llm_endpoints

MAX_BODY_BYTES = 1_048_576  # 1 MiB

CALC_EXAMPLES: Dict[str, Dict[str, Any]] = {
    "calc_single_audit": {
        "total_federal_awards": 30000000,
        "low_risk_auditee": True,
        "post_2024_rules": True,
        "programs": [
            {"aln": "20.205", "name": "Highway Planning & Construction", "expenditures": 1400000},
            {"aln": "14.218", "name": "CDBG Entitlement Grants", "expenditures": 420000},
        ],
    },
    "calc_gasb34": {
        "fund_change": 125000,
        "cap_outlay": 480000,
        "depr": 190000,
        "bond_proceeds": 300000,
        "principal_repaid": 85000,
        "unavail_rev_delta": 22000,
    },
    "calc_lease": {"pmt": 75000, "years": 5, "rate": 0.06, "due": True, "idc": 4000, "incentive": 1500, "std": "ASC 842", "schedule": True},
    "calc_sbita": {"pmt": 60000, "years": 4, "rate": 0.05, "prelim": 10000, "impl": 28000, "training": 7500},
    "calc_asc805_ppa": {"purchase_price": 5000000, "fair_value_assets": 4800000, "assumed_liabilities": 900000, "acquisition_fees": 150000},
    "calc_asc740_tax": {"pretax_book_income": 500000, "statutory_rate": 0.21, "perm_favorable": 20000, "perm_unfavorable": 30000, "temp_taxable": 40000, "temp_deductible": 10000},
    "calc_asc606_ssp": {
        "transaction_price": 90000,
        "obligations": [
            {"name": "Software License", "ssp": 60000, "pct_complete": 100},
            {"name": "12-Month Support", "ssp": 40000, "pct_complete": 25},
        ],
    },
    "calc_tax1040": {"agi": 240000, "year": 2026, "status": "mfj", "itemized_other": 18000, "salt_paid": 32000},
    "calc_macrs": {"cost": 250000, "recovery_years": 5, "year": 1, "convention": "MQ", "quarter": 4},
    "calc_bond": {"face": 1000000, "stated_rate": 0.06, "market_rate": 0.08, "years": 5, "freq": 2, "period": 1},
    "calc_gasb_tax": {"gross_levy": 2000000, "allowance": 40000, "collected_fy": 1700000, "collected_60d": 120000},
    "calc_bank_recon": {"bank_bal": 50000, "book_bal": 52000, "dit": 8000, "osc": 4500, "bank_fee": 150, "unrecorded_deposit": 1650},
    "calc_cecl": {"buckets": [{"amount": 150000, "rate": 0.01}, {"amount": 40000, "rate": 0.05}], "unadj_bal": 1200, "unadj_side": "credit"},
    "calc_asc230": {"net_income": 210000, "depr": 45000, "gain_sale": 12000, "loss_sale": 3000, "ar_delta": 18000, "ap_delta": 9000},
    "calc_depreciation": {"cost": 100000, "salvage": 10000, "useful_life": 5, "method": "ddb", "year": 1},
    "check_je": {
        "lines": [
            {"side": "DR", "account": "Right-of-Use Lease Asset", "amount": 250000},
            {"side": "CR", "account": "Lease Liability", "amount": 250000},
        ]
    },
    "calc_expr": {"expr": "pv_annuity(50,000, 0.06, 5)"},
}


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _openai_tool_schemas() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["inputSchema"],
            },
        }
        for t in MCP_TOOLS
    ]


def run_local_llm_chat(
    base_url: str,
    model: str,
    user_message: str,
    history: Optional[List[Dict[str, Any]]] = None,
    ledger_path: Optional[Path] = None,
    rag_path: Optional[Path] = None,
    max_turns: int = 4,
) -> Dict[str, Any]:
    """Run a strictly-loopback multi-turn tool-calling chat against local llama.cpp / Ollama / LM Studio."""
    if not _is_loopback_url(base_url):
        raise ValueError("Privacy guard: LocalCPA chat only connects to loopback URLs (127.0.0.1 / localhost).")

    endpoint = base_url.rstrip("/") + "/chat/completions"
    messages: List[Dict[str, Any]] = [{"role": "system", "content": load_system_prompt()}]
    for h in (history or [])[-8:]:
        if h.get("role") in ("user", "assistant") and isinstance(h.get("content"), str):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_message})

    tools = _openai_tool_schemas()
    tool_trace: List[Dict[str, Any]] = []

    for _ in range(max_turns):
        payload = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "temperature": 0,
            "max_tokens": 4096,
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as r:
            resp = json.loads(r.read().decode("utf-8"))

        msg = resp["choices"][0]["message"]
        tcalls = msg.get("tool_calls") or []
        if not tcalls:
            return {"reply": msg.get("content") or "", "tool_trace": tool_trace}

        # Strip reasoning_content on assistant tool-call turns (prevents llama.cpp Jinja duplication)
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tcalls})
        for tc in tcalls:
            fn = tc["function"]["name"]
            raw_args = tc["function"].get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                parsed_args = {}
            if fn.startswith("ledger_") and ledger_path and "db_path" not in parsed_args:
                parsed_args["db_path"] = str(ledger_path)
            if fn.startswith("rag_") and rag_path and "db_path" not in parsed_args:
                parsed_args["db_path"] = str(rag_path)
            result = handle_tool_call(fn, parsed_args)
            tool_trace.append({"tool": fn, "args": parsed_args, "result": result})
            messages.append({"role": "tool", "tool_call_id": tc.get("id", fn), "content": json.dumps(result)})

    return {"reply": "Reached maximum tool-call turns; inspect tool_trace above.", "tool_trace": tool_trace}


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>LocalCPA — Offline Accounting, GASB &amp; Audit Workbench</title>
<style>
  :root {
    --bg: #f6f7f9; --card: #ffffff; --ink: #111827; --muted: #4b5563;
    --line: #e5e7eb; --accent: #0f4c81; --accent2: #0b3a63;
    --ok: #065f46; --ok-bg: #ecfdf5; --warn: #92400e; --warn-bg: #fffbeb;
    --err: #991b1b; --err-bg: #fef2f2;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: var(--sans); background: var(--bg); color: var(--ink); }
  header {
    background: var(--ink); color: #fff; padding: 14px 24px;
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px;
  }
  .brand { font-weight: 700; font-size: 18px; letter-spacing: -0.01em; }
  .pill { font-size: 12px; padding: 4px 10px; border-radius: 999px; background: #065f46; color: #ecfdf5; font-weight: 600; }
  nav { display: flex; gap: 6px; background: #fff; border-bottom: 1px solid var(--line); padding: 8px 24px; flex-wrap: wrap; }
  nav button {
    border: 1px solid transparent; background: transparent; padding: 8px 14px; border-radius: 8px;
    cursor: pointer; font-weight: 600; color: var(--muted); font-size: 14px;
  }
  nav button.active { background: #eff6ff; color: var(--accent); border-color: #bfdbfe; }
  main { max-width: 1120px; margin: 22px auto; padding: 0 20px 60px; }
  .panel { display: none; }
  .panel.active { display: block; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 18px; }
  h2 { margin: 0 0 12px; font-size: 16px; }
  label { display: block; font-size: 13px; font-weight: 600; color: var(--muted); margin: 10px 0 4px; }
  select, input, textarea {
    width: 100%; padding: 9px 11px; border: 1px solid #d1d5db; border-radius: 8px;
    font-family: var(--sans); font-size: 14px; background: #fff;
  }
  textarea { font-family: var(--mono); font-size: 13px; min-height: 190px; }
  button.primary {
    margin-top: 12px; background: var(--accent); color: #fff; border: none; padding: 10px 16px;
    border-radius: 8px; font-weight: 600; cursor: pointer; font-size: 14px;
  }
  button.primary:hover { background: var(--accent2); }
  button.sec {
    margin-top: 8px; background: #fff; color: var(--ink); border: 1px solid #d1d5db;
    padding: 8px 12px; border-radius: 8px; font-weight: 600; cursor: pointer; font-size: 13px; margin-right: 6px;
  }
  pre {
    background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 8px; overflow-x: auto;
    font-family: var(--mono); font-size: 12.5px; line-height: 1.45; margin: 10px 0 0; white-space: pre-wrap;
  }
  .badge-ok { display: inline-block; padding: 3px 9px; border-radius: 6px; background: var(--ok-bg); color: var(--ok); font-weight: 700; font-size: 12px; }
  .badge-err { display: inline-block; padding: 3px 9px; border-radius: 6px; background: var(--err-bg); color: var(--err); font-weight: 700; font-size: 12px; }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; margin-top: 10px; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--line); }
  th.num, td.num { text-align: right; font-family: var(--mono); }
  .hint { font-size: 12.5px; color: var(--muted); margin: 4px 0 10px; }
  .hit { border: 1px solid var(--line); border-radius: 8px; padding: 12px; margin-top: 10px; background: #fafafa; }
  .hit-meta { font-size: 12px; font-weight: 600; color: var(--accent); margin-bottom: 6px; }
  footer { text-align: center; font-size: 12px; color: var(--muted); margin-top: 28px; }
</style>
</head>
<body>
<header>
  <div>
    <span class="brand">LocalCPA</span>
    <span style="opacity:.75;font-size:13px;margin-left:10px;">Deterministic GAAP · GASB · Single Audit · Tax Workbench</span>
  </div>
  <span class="pill">100% LOCAL · ZERO CLOUD EGRESS</span>
</header>

<nav>
  <button class="active" data-tab="calc">1. Calculators (17)</button>
  <button data-tab="ledger">2. Immutable Ledger &amp; GASB</button>
  <button data-tab="rag">3. Standards Search</button>
  <button data-tab="chat">4. Private Local AI Chat</button>
</nav>

<main>
  <!-- TAB 1: CALCULATORS -->
  <section id="tab-calc" class="panel active">
    <div class="grid">
      <div class="card">
        <h2>Deterministic Python Decimal Calculator</h2>
        <p class="hint">Exact 28-digit Decimal math with balanced journal entries. Select any standard below and edit inputs.</p>
        <label for="calc-op">Calculator</label>
        <select id="calc-op"></select>
        <div id="calc-desc" class="hint"></div>
        <label for="calc-json">Parameters (JSON)</label>
        <textarea id="calc-json"></textarea>
        <button class="primary" id="calc-run">Run Calculation</button>
      </div>
      <div class="card">
        <h2>Auditable Output &amp; Journal Entry Tie-Out</h2>
        <div id="calc-status"></div>
        <pre id="calc-out">Click "Run Calculation" to see exact Decimal results.</pre>
      </div>
    </div>
  </section>

  <!-- TAB 2: LEDGER -->
  <section id="tab-ledger" class="panel">
    <div class="grid">
      <div class="card">
        <h2>Immutable NoCRUD SQLite Ledger</h2>
        <p class="hint">Integer-cent arithmetic, SQLite triggers forbidding UPDATE/DELETE, SHA-256 hash chain, and GASB budgetary encumbrances.</p>
        <div>
          <button class="sec" onclick="ledgerInit('gasb-municipal')">Init GASB Municipal</button>
          <button class="sec" onclick="ledgerInit('commercial')">Init Commercial GAAP</button>
          <button class="sec" onclick="refreshLedger()">Refresh &amp; Verify Chain</button>
        </div>
        <div id="ledger-status" style="margin-top:12px;"></div>
        <label for="post-json">Post Balanced Journal Entry (JSON)</label>
        <textarea id="post-json" style="min-height:150px;">{
  "entry_date": "2026-07-01",
  "fund_code": "GF",
  "description": "Property tax collection",
  "reference": "TAX-001",
  "lines": [
    {"account_code": "1010", "side": "DR", "amount": 250000},
    {"account_code": "4010", "side": "CR", "amount": 250000}
  ]
}</textarea>
        <button class="primary" id="ledger-post-btn">Post Immutable Entry</button>
      </div>
      <div class="card">
        <h2>Trial Balance &amp; Workpaper Exports</h2>
        <div>
          <button class="sec" onclick="exportLedger('beancount')">Export Beancount</button>
          <button class="sec" onclick="exportLedger('csv')">Export CSV</button>
          <button class="sec" onclick="exportLedger('markdown')">Export Markdown TB</button>
        </div>
        <div id="tb-container"></div>
        <pre id="ledger-export-out" style="display:none;"></pre>
      </div>
    </div>
  </section>

  <!-- TAB 3: RAG -->
  <section id="tab-rag" class="panel">
    <div class="card">
      <h2>Local Hybrid Standards Search (BM25 + Bigram TF-IDF RRF)</h2>
      <div id="rag-stats" class="hint">Loading index status...</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <input id="rag-q" style="flex:1;min-width:240px;" placeholder="e.g. 2 CFR 200.501 Single Audit threshold, GASB 96 training costs, IRC 168 MACRS..." />
        <select id="rag-dom" style="width:150px;">
          <option value="all">All Domains</option>
          <option value="fasb">FASB / SEC</option>
          <option value="gasb">GASB / Single Audit</option>
          <option value="tax">IRS / Tax</option>
          <option value="audit">Audit</option>
        </select>
        <button class="primary" style="margin-top:0;" id="rag-btn">Search</button>
      </div>
      <div id="rag-results"></div>
    </div>
  </section>

  <!-- TAB 4: LOCAL AI CHAT -->
  <section id="tab-chat" class="panel">
    <div class="card">
      <h2>Private Local LLM Chat (Loopback Only · Automatic Deterministic Tool-Calling)</h2>
      <p class="hint">Connects strictly to <code>127.0.0.1</code> (<code>llama.cpp</code>, <code>Ollama</code>, or <code>LM Studio</code>). Recommended: Stock <code>Qwen3-14B Q8_0</code> or <code>Qwen3.8-27B Q6_K</code>.</p>
      <div class="grid" style="margin-bottom:10px;">
        <div>
          <label for="llm-url">Local Endpoint (127.0.0.1 only)</label>
          <input id="llm-url" value="http://127.0.0.1:18080/v1" />
        </div>
        <div>
          <label for="llm-model">Model Alias / Name</label>
          <input id="llm-model" value="qwen3" />
        </div>
      </div>
      <div id="llm-detected" class="hint"></div>
      <label for="chat-input">Ask an accounting, GASB, Single Audit, or tax question</label>
      <textarea id="chat-input" style="min-height:90px;font-family:var(--sans);" placeholder="e.g. Our city expended $30M in federal awards and is a low-risk auditee. What is our 2024 Single Audit Type A threshold and minimum coverage?"></textarea>
      <button class="primary" id="chat-send">Ask Local LLM</button>
      <div id="chat-out" style="margin-top:14px;"></div>
    </div>
  </section>

  <footer>
    LocalCPA is open-source software built for CPAs &amp; accounting teams (Apache-2.0) — not a licensed CPA firm and not legal/tax/attestation advice. Review all draft outputs before sign-off.
  </footer>
</main>

<script>
let CALC_META = {};
let CHAT_HISTORY = [];

function esc(s) {
  return String(s).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

document.querySelectorAll("nav button").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("nav button").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "ledger") refreshLedger();
    if (btn.dataset.tab === "rag") loadRagStats();
    if (btn.dataset.tab === "chat") detectLlms();
  });
});

async function api(path, body) {
  const opts = body ? { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body) } : {};
  const r = await fetch(path, opts);
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

async function initCalcTab() {
  const data = await api("/api/calc/list");
  const sel = document.getElementById("calc-op");
  data.tools.forEach(t => {
    CALC_META[t.name] = t;
    const o = document.createElement("option");
    o.value = t.name;
    o.textContent = t.name;
    sel.appendChild(o);
  });
  sel.addEventListener("change", () => {
    const t = CALC_META[sel.value];
    document.getElementById("calc-desc").textContent = t.description;
    document.getElementById("calc-json").value = JSON.stringify(t.example || {}, null, 2);
  });
  sel.dispatchEvent(new Event("change"));
}

document.getElementById("calc-run").addEventListener("click", async () => {
  const op = document.getElementById("calc-op").value;
  const st = document.getElementById("calc-status");
  const out = document.getElementById("calc-out");
  try {
    const params = JSON.parse(document.getElementById("calc-json").value);
    const res = await api("/api/calc/run", { op, params });
    if (res.je_check) {
      st.innerHTML = res.je_check.balanced
        ? '<span class="badge-ok">JE BALANCED (Dr == Cr)</span>'
        : '<span class="badge-err">JE OUT OF BALANCE</span>';
    } else if (res.balanced !== undefined) {
      st.innerHTML = res.balanced
        ? '<span class="badge-ok">BALANCED</span>'
        : '<span class="badge-err">UNBALANCED</span>';
    } else {
      st.innerHTML = '<span class="badge-ok">EXACT DECIMAL RESULT</span>';
    }
    out.textContent = JSON.stringify(res, null, 2);
  } catch (e) {
    st.innerHTML = '<span class="badge-err">ERROR</span>';
    out.textContent = e.message;
  }
});

async function ledgerInit(template) {
  const res = await api("/api/ledger/init", { template });
  document.getElementById("ledger-status").innerHTML =
    '<span class="badge-ok">INITIALIZED: ' + esc(res.template) + ' (' + res.funds + ' funds, ' + res.accounts + ' accounts)</span>';
  refreshLedger();
}

async function refreshLedger() {
  try {
    const data = await api("/api/ledger/summary");
    const c = data.chain;
    const tb = data.trial_balance;
    document.getElementById("ledger-status").innerHTML =
      (c.valid ? '<span class="badge-ok">HASH CHAIN VERIFIED (' + c.entries_verified + ' entries · ' + esc(c.head_hash) + ')</span>'
               : '<span class="badge-err">CHAIN ERROR: ' + esc(c.error) + '</span>') +
      ' ' +
      (tb.balanced ? '<span class="badge-ok">TRIAL BALANCE TIED</span>' : '<span class="badge-err">OUT OF BALANCE</span>');

    let html = '<table><thead><tr><th>Code</th><th>Account</th><th class="num">Debit</th><th class="num">Credit</th></tr></thead><tbody>';
    tb.accounts.forEach(a => {
      html += '<tr><td>' + esc(a.account_code) + '</td><td>' + esc(a.account_name) + '</td>' +
        '<td class="num">' + (a.debit_balance ? '$' + a.debit_balance.toLocaleString(undefined,{minimumFractionDigits:2}) : '') + '</td>' +
        '<td class="num">' + (a.credit_balance ? '$' + a.credit_balance.toLocaleString(undefined,{minimumFractionDigits:2}) : '') + '</td></tr>';
    });
    html += '<tr><th colspan="2">TOTAL</th><th class="num">$' + tb.total_debit.toLocaleString(undefined,{minimumFractionDigits:2}) +
      '</th><th class="num">$' + tb.total_credit.toLocaleString(undefined,{minimumFractionDigits:2}) + '</th></tr></tbody></table>';
    document.getElementById("tb-container").innerHTML = html;
  } catch (e) {
    document.getElementById("ledger-status").innerHTML = '<span class="badge-err">' + esc(e.message) + '</span>';
  }
}

document.getElementById("ledger-post-btn").addEventListener("click", async () => {
  try {
    const body = JSON.parse(document.getElementById("post-json").value);
    await api("/api/ledger/post", body);
    refreshLedger();
  } catch (e) {
    alert("Post rejected: " + e.message);
  }
});

async function exportLedger(format) {
  const res = await api("/api/ledger/export?format=" + encodeURIComponent(format));
  const pre = document.getElementById("ledger-export-out");
  pre.style.display = "block";
  pre.textContent = res.content;
}

async function loadRagStats() {
  const st = await api("/api/rag/stats");
  document.getElementById("rag-stats").textContent = st.exists
    ? "Index ready: " + st.documents + " documents, " + st.chunks + " chunks (" + st.db + ")"
    : "No index built yet. Run: local-cpa rag fetch-public --html-only";
}

document.getElementById("rag-btn").addEventListener("click", async () => {
  const query = document.getElementById("rag-q").value.trim();
  const domain = document.getElementById("rag-dom").value;
  if (!query) return;
  const res = await api("/api/rag/search", { query, domain, top_k: 6 });
  const box = document.getElementById("rag-results");
  if (!res.hits.length) { box.innerHTML = '<p class="hint">No matching passages found.</p>'; return; }
  box.innerHTML = res.hits.map(h =>
    '<div class="hit"><div class="hit-meta">' + esc(h.title) + ' (p.' + esc(h.page) + ') · ' + esc(h.domain) +
    (h.citations ? ' · cites: ' + esc(h.citations) : '') + '</div><div>' + esc(h.content.slice(0, 900)) + '</div></div>'
  ).join("");
});

async function detectLlms() {
  const res = await api("/api/llms");
  const el = document.getElementById("llm-detected");
  if (res.endpoints.length) {
    document.getElementById("llm-url").value = res.endpoints[0].base_url;
    el.innerHTML = '<span class="badge-ok">DETECTED LOCAL LLM: ' + esc(res.endpoints.map(e => e.name).join(", ")) + '</span>';
  } else {
    el.textContent = "No local LLM detected on localhost yet (start llama.cpp, Ollama, or LM Studio).";
  }
}

document.getElementById("chat-send").addEventListener("click", async () => {
  const msg = document.getElementById("chat-input").value.trim();
  if (!msg) return;
  const out = document.getElementById("chat-out");
  out.innerHTML = '<p class="hint">Thinking locally &amp; calling deterministic tools...</p>';
  try {
    const res = await api("/api/chat", {
      base_url: document.getElementById("llm-url").value.trim(),
      model: document.getElementById("llm-model").value.trim(),
      message: msg,
      history: CHAT_HISTORY,
    });
    CHAT_HISTORY.push({ role: "user", content: msg }, { role: "assistant", content: res.reply });
    let html = '<div class="hit"><div class="hit-meta">Assistant Reply</div><div style="white-space:pre-wrap;">' + esc(res.reply) + '</div></div>';
    if (res.tool_trace && res.tool_trace.length) {
      html += '<pre>' + esc(JSON.stringify(res.tool_trace, null, 2)) + '</pre>';
    }
    out.innerHTML = html;
  } catch (e) {
    out.innerHTML = '<span class="badge-err">' + esc(e.message) + '</span>';
  }
});

initCalcTab();
</script>
</body>
</html>
"""


def create_server(
    host: str = "127.0.0.1",
    port: int = 8742,
    ledger_path: Optional[Path] = None,
    rag_path: Optional[Path] = None,
) -> ThreadingHTTPServer:
    ldb = Path(ledger_path) if ledger_path else get_default_ledger_path()
    rdb = Path(rag_path) if rag_path else get_default_rag_db_path()

    class LocalCPAHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return  # Keep terminal output quiet and clean

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            clen = int(self.headers.get("Content-Length", "0"))
            if clen <= 0 or clen > MAX_BODY_BYTES:
                raise ValueError("Invalid or oversized request body")
            return json.loads(self.rfile.read(clen).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            p = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if p == "/":
                    raw = HTML_PAGE.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif p == "/api/health":
                    self._send_json({"ok": True, "name": "local-cpa", "version": __version__})
                elif p == "/api/calc/list":
                    tools = [
                        {"name": t["name"], "description": t["description"], "example": CALC_EXAMPLES.get(t["name"], {})}
                        for t in CALC_TOOLS
                    ]
                    self._send_json({"tools": tools})
                elif p == "/api/ledger/summary":
                    self._send_json({"chain": verify_chain(ldb), "trial_balance": trial_balance(ldb)})
                elif p == "/api/ledger/export":
                    fmt = (qs.get("format", ["beancount"])[0]).lower()
                    if fmt == "beancount":
                        content = export_beancount(ldb)
                    elif fmt == "csv":
                        content = export_csv(ldb)
                    elif fmt == "markdown":
                        content = export_trial_balance_md(ldb)
                    else:
                        self._send_json({"error": f"Unknown format: {fmt}"}, HTTPStatus.BAD_REQUEST)
                        return
                    self._send_json({"format": fmt, "content": content})
                elif p == "/api/rag/stats":
                    self._send_json(rag_stats(rdb))
                elif p == "/api/llms":
                    self._send_json({"endpoints": detect_local_llm_endpoints()})
                else:
                    self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        def do_POST(self) -> None:  # noqa: N802
            p = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json()
                if p == "/api/calc/run":
                    res = dispatch_calc(body["op"], body.get("params") or {})
                    status = HTTPStatus.BAD_REQUEST if "error" in res else HTTPStatus.OK
                    self._send_json(res, status)
                elif p == "/api/ledger/init":
                    self._send_json(init_ledger(ldb, template=body.get("template", "gasb-municipal")))
                elif p == "/api/ledger/post":
                    self._send_json(
                        post_entry(
                            ldb,
                            body["entry_date"],
                            body["fund_code"],
                            body["description"],
                            body["lines"],
                            reference=body.get("reference", ""),
                        )
                    )
                elif p == "/api/ledger/budget":
                    self._send_json(
                        post_budget(ldb, body["entry_date"], body.get("fund_code", "GF"), body["estimated_revenues"], body["appropriations"])
                    )
                elif p == "/api/ledger/encumber":
                    self._send_json(
                        encumber(ldb, body["entry_date"], body.get("fund_code", "GF"), body["amount"], body["po_number"], body["description"])
                    )
                elif p == "/api/ledger/budget-vs-actual":
                    self._send_json(budget_vs_actual(ldb, fund_code=body.get("fund_code", "GF")))
                elif p == "/api/ledger/gasb34-bridge":
                    self._send_json(
                        gasb34_bridge_from_ledger(ldb, float(body.get("depreciation", 0.0)), float(body.get("prior_unavail_inflow", 0.0)))
                    )
                elif p == "/api/rag/search":
                    hits = search_index(body["query"], db_path=rdb, top_k=int(body.get("top_k", 6)), domain=body.get("domain", "all"))
                    self._send_json({"hits": hits, "count": len(hits)})
                elif p == "/api/chat":
                    res = run_local_llm_chat(
                        base_url=body["base_url"],
                        model=body.get("model", "qwen3"),
                        user_message=body["message"],
                        history=body.get("history"),
                        ledger_path=ldb,
                        rag_path=rdb,
                    )
                    self._send_json(res)
                else:
                    self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return ThreadingHTTPServer((host, port), LocalCPAHandler)


def serve_web(
    host: str = "127.0.0.1",
    port: int = 8742,
    open_browser: bool = True,
    ledger_path: Optional[Path] = None,
    rag_path: Optional[Path] = None,
) -> None:
    srv = create_server(host=host, port=port, ledger_path=ledger_path, rag_path=rag_path)
    url = f"http://{host}:{srv.server_address[1]}"
    print(f"LocalCPA Workbench running at {url} (100% local · Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped LocalCPA Workbench.")
    finally:
        srv.server_close()
