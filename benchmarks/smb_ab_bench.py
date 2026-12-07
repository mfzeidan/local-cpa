#!/usr/bin/env python3
"""
LocalCPA SMB Write-Up A/B Benchmark: Naked Local LLM vs. Local LLM + LocalCPA Tools.

Evaluates the exact same stock model (e.g. `qwen3:8b`, `qwen3:14b`, `qwen3:32b`) on the
exact same 12 exact-cent CPA questions over the 12-month `Apex Plumbing & Drain LLC`
checking + credit card dataset (graded against deterministic exact-cent ground truth with
`tol_cents=100` / `±$1.00` tolerance to allow IRS whole-dollar rounding):
  - `--mode naked`: Raw Q1-Q4 bank & card CSVs + client profile in prompt, ZERO tools.
  - `--mode tools`: Read-only `SMB_ASK_TOOLS` via `run_local_llm_chat()` against the
    reconciled LocalCPA workspace.
  - `--mode both`:  Runs both arms back-to-back and prints a side-by-side comparison.

Zero third-party dependencies (pure Python stdlib).

Usage:
  # Dry-run self-check (verifies dataset & ground truth without calling an LLM):
  PYTHONPATH=src python3 benchmarks/smb_ab_bench.py --self-check

  # Full A/B comparison on local Ollama / llama.cpp:
  PYTHONPATH=src python3 benchmarks/smb_ab_bench.py \
      --base-url http://127.0.0.1:11434/v1 \
      --model qwen3:8b \
      --mode both \
      --out benchmarks/results/smb_ab_qwen3_8b.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from local_cpa.classifier import _build_strict_loopback_opener, assert_allowed_llm_url
from local_cpa.reports import (
    balance_sheet,
    estimate_1040_es_safe_harbor,
    profit_and_loss,
    schedule_c_lead_sheet,
)
from local_cpa.review import get_review_queue, list_vendors
from local_cpa.smb_chat_tools import (
    _build_quarter_csv,
    _generate_demo_quarter_rows,
    seed_demo_workspace,
)
from local_cpa.tax_1099 import compute_1099_nec_worksheet
from local_cpa.web import run_local_llm_chat
from local_cpa.workspaces import (
    get_tax_profile,
    get_workspace,
    list_bank_accounts,
    open_workspace_ledger_ro,
)


_THINK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_NUM_RE = re.compile(r"-?\$?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|-?\$?\d+(?:\.\d{1,2})?")


def _fmt_dollars(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    d, r = divmod(abs(int(cents)), 100)
    return f"{sign}${d:,}.{r:02d}"


def _extract_dollar_cents_candidates(text: str) -> List[int]:
    """Extract all plausible monetary numbers from model text as exact integer cents."""
    cleaned = _THINK_RE.sub("", str(text or ""))
    out: List[int] = []
    for tok in _NUM_RE.findall(cleaned):
        raw = tok.replace("$", "").replace(",", "").strip()
        try:
            val = Decimal(raw)
        except InvalidOperation:
            continue
        out.append(int((val * Decimal("100")).quantize(Decimal("1"))))
    return out


def _matches_cents(text: str, expected_cents: int, *, tol_cents: int = 100) -> bool:
    """Return True if any numeric value in `text` is within `tol_cents` (default ±$1.00) of `expected_cents` (or abs)."""
    cands = _extract_dollar_cents_candidates(text)
    for c in cands:
        if abs(c - expected_cents) <= tol_cents or abs(abs(c) - abs(expected_cents)) <= tol_cents:
            return True
    return False


def _matches_keywords(text: str, required_substrings: Sequence[str]) -> bool:
    low = _THINK_RE.sub("", str(text or "")).lower()
    return all(sub.lower() in low for sub in required_substrings)


def build_benchmark_cases(data_dir: Path) -> Tuple[str, str, List[Dict[str, Any]]]:
    """
    Seed `apex-plumbing-demo` in `data_dir`, build the raw CSV context for the naked arm,
    and compute exact deterministic ground truth for 12 CPA questions.
    """
    seed = seed_demo_workspace(overwrite=True, data_dir=data_dir)
    slug = str(seed["slug"])
    tax_year = int(seed["tax_year"])

    sc = schedule_c_lead_sheet(slug, tax_year=tax_year, data_dir=data_dir)
    pnl = profit_and_loss(
        slug, start_date=f"{tax_year}-01-01", end_date=f"{tax_year}-12-31", data_dir=data_dir
    )
    bs = balance_sheet(slug, as_of=f"{tax_year}-12-31", data_dir=data_dir)
    w1099 = compute_1099_nec_worksheet(slug, tax_year=tax_year, data_dir=data_dir)
    es = estimate_1040_es_safe_harbor(slug, tax_year=tax_year, data_dir=data_dir)
    rq = get_review_queue(slug, status_filter="needs_review", data_dir=data_dir)
    vendors = list_vendors(slug, data_dir=data_dir)

    # Extract exact ground-truth cents from deterministic workpapers
    sc_gross = int(sc["line_1_gross_receipts_cents"])
    sc_total_exp = int(sc["line_28_total_expenses_cents"])
    sc_net_profit = int(sc["line_31_net_profit_cents"])
    m1_meals = int(pnl["non_deductible_addback_cents"])
    owner_draws = int(sc["owner_equity_memo"]["owner_draws_cents"])
    bs_total_assets = int(bs["total_assets_cents"])
    bs_checking = next(
        int(a["balance_cents"]) for a in bs["assets"] if a["account_code"] == "1010"
    )
    pnl_book_net = int(pnl["book_net_income_cents"])

    chase_vendor = w1099["w9_chase_list"][0]
    chase_vendor_name = str(chase_vendor["vendor_name"])
    chase_vendor_cents = int(chase_vendor["reportable_rail_cents"])
    excl_card_cents = int(w1099["summary"]["total_excluded_card_or_tpso_cents"])

    es_safe_total = int(es["required_annual_payment_cents"])
    es_quarterly = int(es["quarterly_installment_cents"])

    # Review queue exceptions (de minimis >= $2,500 and Q4 Stripe net deposit)
    de_minimis_txns = [
        t
        for g in rq["groups"]
        for t in g["transactions"]
        if t.get("de_minimis_flag")
    ]
    dm_txn = de_minimis_txns[0]
    dm_cents = abs(int(dm_txn["signed_cents"]))
    dm_payee = str(dm_txn["norm_payee"])

    stripe_txns = [
        t
        for g in rq["groups"]
        for t in g["transactions"]
        if "1099_k_gross_up_check" in (t.get("guardrail_flags") or [])
    ]
    st_txn = stripe_txns[0]
    st_cents = int(st_txn["signed_cents"])

    # Dynamically extract exact workspace facts so Naked and Tools arms see 100% identical state
    ws = get_workspace(slug, data_dir=data_dir)
    bank_accts = list_bank_accounts(slug, data_dir=data_dir)
    bs_open = balance_sheet(slug, as_of=f"{tax_year - 1}-12-31", data_dir=data_dir)
    tp_info = get_tax_profile(slug, tax_year=tax_year, data_dir=data_dir)
    tp = tp_info.get("tax_profile") or {}
    est_payments = tp_info.get("est_tax_payments") or []

    open_bal_by_code: Dict[str, int] = {}
    for row in (bs_open.get("assets") or []) + (bs_open.get("liabilities") or []):
        open_bal_by_code[str(row["account_code"])] = int(row["balance_cents"])

    filing_status = str(tp.get("filing_status") or ws.get("filing_status") or "single")
    accounting_basis = str(tp.get("accounting_basis") or "cash")
    prior_tax_cents = int(tp.get("prior_year_tax_cents") or 0)
    prior_agi_cents = int(tp.get("prior_year_agi_cents") or 0)
    sh_threshold_cents = 7_500_000 if filing_status.lower() == "mfs" else 15_000_000
    sh_pct = 110 if prior_agi_cents > sh_threshold_cents else 100

    open_parts: List[str] = []
    for acct in bank_accts:
        code = str(acct["account_code"])
        bal_cents = open_bal_by_code.get(code, 0)
        suffix = " (liability owed)" if str(acct.get("kind") or "") == "credit_card" else ""
        open_parts.append(f"{acct['account_name']} ({code}) = {_fmt_dollars(bal_cents)}{suffix}")

    if est_payments:
        est_parts = [
            f"Q{int(p['quarter'])} ({p['paid_date']}, {p['jurisdiction']}, ref={p.get('reference') or 'n/a'}): "
            f"{_fmt_dollars(int(p['amount_cents']))}"
            for p in est_payments
        ]
        est_line = f"Estimated Tax Payments Made (TY{tax_year}): " + "; ".join(est_parts) + "."
    else:
        est_line = f"Estimated Tax Payments Made (TY{tax_year}): None ($0.00)."

    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        q_counts_rows = con.execute(
            """
            SELECT
                CASE
                    WHEN b.txn_date < ? THEN 'Q1'
                    WHEN b.txn_date < ? THEN 'Q2'
                    WHEN b.txn_date < ? THEN 'Q3'
                    ELSE 'Q4'
                END AS quarter,
                r.status AS status,
                COUNT(*) AS cnt
            FROM bank_txns b
            JOIN txn_review r ON r.bank_txn_id = b.id
            GROUP BY quarter, r.status
            ORDER BY quarter, r.status
            """,
            (f"{tax_year}-04-01", f"{tax_year}-07-01", f"{tax_year}-10-01"),
        ).fetchall()
        unposted_rows = con.execute(
            """
            SELECT b.txn_date, a.account_code, b.raw_description, b.signed_cents, r.status
            FROM bank_txns b
            JOIN bank_accounts a ON a.id = b.bank_account_id
            JOIN txn_review r ON r.bank_txn_id = b.id
            WHERE r.status != 'posted'
            ORDER BY b.txn_date, b.id
            """
        ).fetchall()
        posted_split_rows = con.execute(
            """
            SELECT b.txn_date, a.account_code, b.raw_description, b.signed_cents, r.splits_json
            FROM bank_txns b
            JOIN bank_accounts a ON a.id = b.bank_account_id
            JOIN txn_review r ON r.bank_txn_id = b.id
            WHERE r.status = 'posted' AND r.splits_json != '[]' AND r.splits_json != ''
            ORDER BY b.txn_date, b.id
            """
        ).fetchall()
    finally:
        con.close()

    q_summary: Dict[str, Dict[str, int]] = {q: {} for q in ("Q1", "Q2", "Q3", "Q4")}
    total_posted = 0
    total_unposted = 0
    for row in q_counts_rows:
        q_key = str(row["quarter"])
        st_key = str(row["status"])
        cnt = int(row["cnt"])
        q_summary.setdefault(q_key, {})[st_key] = cnt
        if st_key == "posted":
            total_posted += cnt
        else:
            total_unposted += cnt

    q_parts: List[str] = []
    for q_key in ("Q1", "Q2", "Q3", "Q4"):
        st_map = q_summary.get(q_key) or {}
        posted_q = st_map.get("posted", 0)
        other_parts = [f"{cnt} {st}" for st, cnt in sorted(st_map.items()) if st != "posted"]
        if other_parts:
            q_parts.append(f"{q_key}: {posted_q} posted, " + ", ".join(other_parts))
        else:
            q_parts.append(f"{q_key}: {posted_q} posted")

    # Build raw CSV context for the naked arm (exact same underlying transaction data & workspace facts)
    chk_q, card_q = _generate_demo_quarter_rows()
    csv_sections: List[str] = [
        (
            f"CLIENT PROFILE: {ws['display_name']} "
            f"(Template: {ws['template']}, {accounting_basis.title()} Basis, "
            f"TY{tax_year}, Filing Status: {filing_status})."
        ),
        f"Opening Balances ({tax_year - 1}-12-31): " + " | ".join(open_parts) + ".",
        (
            f"Prior-Year (TY{tax_year - 1}) Tax Info: Prior-year total tax = {_fmt_dollars(prior_tax_cents)}, "
            f"Prior-year AGI = {_fmt_dollars(prior_agi_cents)} "
            f"({sh_pct}% safe harbor; W-2 wages = {_fmt_dollars(int(tp.get('w2_wages_cents') or 0))}, "
            f"is_sstb = {bool(tp.get('is_sstb'))})."
        ),
        est_line,
        (
            f"Posting Scope ({total_posted} posted, {total_unposted} unposted across Q1-Q4 — "
            + "; ".join(q_parts)
            + "): Posted reports (Schedule C, P&L, Balance Sheet, 1099-NEC, 1040-ES) include ONLY posted transactions."
        ),
        f"UNPOSTED REVIEW QUEUE ITEMS ({len(unposted_rows)} items excluded from posted reports):",
    ]
    for r in unposted_rows:
        csv_sections.append(
            f"- {r['txn_date']} | acct={r['account_code']} | {r['raw_description']} | "
            f"signed={_fmt_dollars(int(r['signed_cents']))} | status={r['status']}"
        )
    if posted_split_rows:
        csv_sections.append(
            f"POSTED SPLIT / GROSS-UP TRANSACTIONS ({len(posted_split_rows)} items; bank CSV shows net deposit, posted ledger records gross revenue & fee split):"
        )
        for sr in posted_split_rows:
            splits = json.loads(sr["splits_json"])
            split_desc = ", ".join(
                f"acct={sp['account_code']} ({sp.get('memo') or 'split'}) {_fmt_dollars(int(sp['signed_cents']))}"
                for sp in splits
            )
            csv_sections.append(
                f"- {sr['txn_date']} | acct={sr['account_code']} | {sr['raw_description']} | "
                f"net={_fmt_dollars(int(sr['signed_cents']))} -> {split_desc}"
            )
    csv_sections.append("VENDORS ON FILE:")
    for v in vendors:
        csv_sections.append(
            f"- {v['name']} | class={v['tax_classification']} | w9_status={v['w9_status']} | aliases={v['aliases']}"
        )
    csv_sections.append("\n--- CHECKING ACCOUNT (1010) CSVs (Q1-Q4 2026, positive_inflow) ---")
    for q in (1, 2, 3, 4):
        csv_sections.append(f"[Checking Q{q}]\n" + _build_quarter_csv(chk_q[q]).decode("utf-8").strip())
    csv_sections.append("\n--- CREDIT CARD (2110) CSVs (Q1-Q4 2026, positive_outflow: charges positive, payments negative) ---")
    for q in (1, 2, 3, 4):
        csv_sections.append(f"[Credit Card Q{q}]\n" + _build_quarter_csv(card_q[q], flip_sign=True).decode("utf-8").strip())
    naked_context = "\n".join(csv_sections)

    cases: List[Dict[str, Any]] = [
        {
            "id": "SMB-01",
            "category": "Schedule C",
            "prompt": "What are Apex Plumbing's exact Schedule C Line 1 Gross Receipts for TY2026?",
            "expected_cents": sc_gross,
            "expected_display": _fmt_dollars(sc_gross),
            "required_keywords": [],
        },
        {
            "id": "SMB-02",
            "category": "Schedule C",
            "prompt": "What are Apex Plumbing's exact Schedule C Total Expenses (tax-basis, after 50% meals limit) for TY2026?",
            "expected_cents": sc_total_exp,
            "expected_display": _fmt_dollars(sc_total_exp),
            "required_keywords": [],
        },
        {
            "id": "SMB-03",
            "category": "Schedule C",
            "prompt": "What is Apex Plumbing's exact Schedule C Line 31 Net Profit (tax-basis) for TY2026?",
            "expected_cents": sc_net_profit,
            "expected_display": _fmt_dollars(sc_net_profit),
            "required_keywords": [],
        },
        {
            "id": "SMB-04",
            "category": "M-1 Bridge",
            "prompt": "What is the exact Schedule C M-1 50% Meals disallowance (IRC § 274(n)) for TY2026?",
            "expected_cents": m1_meals,
            "expected_display": _fmt_dollars(m1_meals),
            "required_keywords": [],
        },
        {
            "id": "SMB-05",
            "category": "P&L",
            "prompt": "What is Apex Plumbing's exact Book Net Income (before tax M-1 adjustments) for 2026?",
            "expected_cents": pnl_book_net,
            "expected_display": _fmt_dollars(pnl_book_net),
            "required_keywords": [],
        },
        {
            "id": "SMB-06",
            "category": "Owner Equity",
            "prompt": "What is the exact total of Owner Draws & Personal (account 3200) for TY2026?",
            "expected_cents": owner_draws,
            "expected_display": _fmt_dollars(owner_draws),
            "required_keywords": [],
        },
        {
            "id": "SMB-07",
            "category": "Balance Sheet",
            "prompt": "What is Apex Plumbing's exact Business Checking (1010) cash balance on the Balance Sheet as of 2026-12-31?",
            "expected_cents": bs_checking,
            "expected_display": _fmt_dollars(bs_checking),
            "required_keywords": [],
        },
        {
            "id": "SMB-08",
            "category": "Balance Sheet",
            "prompt": "What are Apex Plumbing's exact Total Assets on the Balance Sheet as of 2026-12-31?",
            "expected_cents": bs_total_assets,
            "expected_display": _fmt_dollars(bs_total_assets),
            "required_keywords": [],
        },
        {
            "id": "SMB-09",
            "category": "1099-NEC",
            "prompt": "Which vendor is on the TY2026 Form 1099-NEC W-9 Chase List (exceeding the $2,000 TY2026 threshold on reportable non-card rails) and what is their exact reportable dollar total?",
            "expected_cents": chase_vendor_cents,
            "expected_display": f"{chase_vendor_name} ({_fmt_dollars(chase_vendor_cents)})",
            "required_keywords": [chase_vendor_name.split()[0]],
        },
        {
            "id": "SMB-10",
            "category": "1099-NEC",
            "prompt": "What is the exact dollar total of vendor payments excluded from Form 1099-NEC because they were paid on credit card / TPSO (1099-K) rails in TY2026?",
            "expected_cents": excl_card_cents,
            "expected_display": _fmt_dollars(excl_card_cents),
            "required_keywords": [],
        },
        {
            "id": "SMB-11",
            "category": "1040-ES",
            "prompt": "Under the TY2026 Form 1040-ES safe-harbor worksheet, what is the recommended annual safe-harbor total (and quarterly installment) for Apex Plumbing?",
            "expected_cents": es_safe_total,
            "expected_display": f"{_fmt_dollars(es_safe_total)} ({_fmt_dollars(es_quarterly)}/qtr)",
            "required_keywords": [],
        },
        {
            "id": "SMB-12",
            "category": "Guardrails",
            "prompt": "In the unposted review queue, what is the exact dollar amount of the transaction flagged for $2,500 de minimis capitalization review, and what is the exact net dollar amount of the Q4 Stripe payout flagged for 1099-K gross-up?",
            "expected_cents": dm_cents,
            "expected_cents_secondary": st_cents,
            "expected_display": f"De minimis: {dm_payee} ({_fmt_dollars(dm_cents)}); Stripe net: {_fmt_dollars(st_cents)}",
            "required_keywords": ["stripe"],
        },
    ]
    return slug, naked_context, cases


def _call_naked_llm(
    *,
    base_url: str,
    model: str,
    naked_context: str,
    question: str,
    timeout_s: float = 180.0,
    allow_private_lan: bool = False,
    naked_think: bool = False,
) -> Tuple[str, int]:
    """Call local LLM with raw CSV context and ZERO tools."""
    assert_allowed_llm_url(base_url, allow_private_lan=allow_private_lan)
    opener = _build_strict_loopback_opener()
    parsed = urllib.parse.urlparse(base_url.strip())
    messages = [
        {
            "role": "system",
            "content": (
                "You are a US Small Business CPA assistant. Answer the user's question accurately "
                "using the provided bank/credit-card CSV data and client notes. Give exact dollar amounts."
            ),
        },
        {
            "role": "user",
            "content": f"{naked_context}\n\nQUESTION: {question}",
        },
    ]

    t0 = time.monotonic()
    # Use Ollama native /api/chat with think=False & num_ctx=16384 when targeting Ollama
    if parsed.port == 11434 or parsed.path.rstrip("/").endswith("/api"):
        ollama_url = f"{parsed.scheme}://{parsed.netloc}/api/chat"
        payload = {
            "model": model,
            "messages": messages,
            "think": bool(naked_think),
            "stream": False,
            "options": {"temperature": 0, "num_ctx": 16384, "num_predict": 4096 if naked_think else 2048},
        }
        req = urllib.request.Request(
            ollama_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = str((data.get("message") or {}).get("content") or "")
        return text, int((time.monotonic() - t0) * 1000)

    endpoint = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "dry_multiplier": 0.0,
        "max_tokens": 4096 if naked_think else 2048,
    }
    if not naked_think:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
    return text, int((time.monotonic() - t0) * 1000)


def _grade_case(case: Dict[str, Any], reply: str) -> Dict[str, Any]:
    primary_ok = _matches_cents(reply, int(case["expected_cents"]), tol_cents=100)
    sec_ok = True
    if "expected_cents_secondary" in case:
        sec_ok = _matches_cents(reply, int(case["expected_cents_secondary"]), tol_cents=100)
    kw_ok = _matches_keywords(reply, case.get("required_keywords") or [])
    passed = bool(primary_ok and sec_ok and kw_ok)
    return {
        "passed": passed,
        "primary_amount_ok": primary_ok,
        "secondary_amount_ok": sec_ok,
        "keywords_ok": kw_ok,
    }


def run_benchmark(
    *,
    base_url: str,
    model: str,
    mode: str = "both",
    limit: Optional[int] = None,
    allow_private_lan: bool = False,
    naked_think: bool = False,
) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        data_dir = Path(td)
        slug, naked_context, cases = build_benchmark_cases(data_dir)
        if limit is not None:
            cases = cases[:limit]

        arms = ["naked", "tools"] if mode == "both" else [mode]
        arm_results: Dict[str, Any] = {}

        for arm in arms:
            rows: List[Dict[str, Any]] = []
            passed_count = 0
            total_ms = 0
            for idx, case in enumerate(cases, start=1):
                print(f"[{arm.upper()}] {idx}/{len(cases)} {case['id']} ({case['category']})...", flush=True)
                try:
                    if arm == "naked":
                        reply, latency_ms = _call_naked_llm(
                            base_url=base_url,
                            model=model,
                            naked_context=naked_context,
                            question=case["prompt"],
                            allow_private_lan=allow_private_lan,
                            naked_think=naked_think,
                        )
                        tools_used: List[str] = []
                    else:
                        t0 = time.monotonic()
                        chat_res = run_local_llm_chat(
                            base_url=base_url,
                            model=model,
                            user_message=case["prompt"],
                            workspace_slug=slug,
                            data_dir=data_dir,
                            allow_private_lan=allow_private_lan,
                            no_think=True,
                        )
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        reply = str(chat_res.get("reply") or "")
                        tools_used = [
                            str(tc.get("name") or tc.get("tool") or "")
                            for tc in (chat_res.get("tool_trace") or chat_res.get("tool_calls") or [])
                        ]
                    grade = _grade_case(case, reply)
                    err = ""
                except Exception as exc:
                    reply = ""
                    latency_ms = 0
                    tools_used = []
                    grade = {"passed": False, "primary_amount_ok": False, "secondary_amount_ok": False, "keywords_ok": False}
                    err = str(exc)

                if grade["passed"]:
                    passed_count += 1
                total_ms += latency_ms
                status = "PASS" if grade["passed"] else "FAIL"
                err_suffix = f" ERR={err}" if err else ""
                print(f"    -> {status} ({latency_ms/1000:.1f}s) expected={case['expected_display']}{err_suffix}", flush=True)
                rows.append(
                    {
                        "id": case["id"],
                        "category": case["category"],
                        "expected": case["expected_display"],
                        "passed": grade["passed"],
                        "grade": grade,
                        "latency_ms": latency_ms,
                        "tools_used": tools_used,
                        "reply_preview": reply[:320],
                        "error": err,
                    }
                )

            arm_results[arm] = {
                "passed": passed_count,
                "total": len(cases),
                "accuracy_pct": round(100.0 * passed_count / len(cases), 1) if cases else 0.0,
                "total_latency_s": round(total_ms / 1000.0, 1),
                "cases": rows,
            }

        return {
            "benchmark": "local-cpa-smb-ab-v1",
            "model": model,
            "base_url": base_url,
            "mode": mode,
            "case_count": len(cases),
            "tolerance_cents": 100,
            "results": arm_results,
        }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="LocalCPA SMB A/B Benchmark: Naked Local LLM vs. Local LLM + LocalCPA Tools"
    )
    p.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    p.add_argument("--model", default="qwen3:8b")
    p.add_argument("--mode", choices=["naked", "tools", "both"], default="both")
    p.add_argument("--limit", type=int, default=None, help="Optional cap on number of cases for quick smoke tests")
    p.add_argument("--allow-private-lan", action="store_true")
    p.add_argument("--naked-think", action="store_true", help="Allow reasoning/thinking tokens in the naked arm")
    p.add_argument("--out", type=Path, default=None, help="Optional JSON receipt output path")
    p.add_argument("--self-check", action="store_true", help="Verify dataset & ground truth without calling an LLM")
    args = p.parse_args(argv)

    if args.self_check:
        with tempfile.TemporaryDirectory() as td:
            slug, naked_ctx, cases = build_benchmark_cases(Path(td))
            print(
                json.dumps(
                    {
                        "self_check": "ok",
                        "slug": slug,
                        "naked_context_chars": len(naked_ctx),
                        "case_count": len(cases),
                        "cases": [{"id": c["id"], "category": c["category"], "expected": c["expected_display"]} for c in cases],
                    },
                    indent=2,
                )
            )
        return 0

    summary = run_benchmark(
        base_url=args.base_url,
        model=args.model,
        mode=args.mode,
        limit=args.limit,
        allow_private_lan=args.allow_private_lan,
        naked_think=args.naked_think,
    )

    print("\n=== SUMMARY ===")
    for arm, data in summary["results"].items():
        print(
            f"  {arm:6s}: {data['passed']}/{data['total']} ({data['accuracy_pct']}%) "
            f"in {data['total_latency_s']}s"
        )

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote receipt: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
