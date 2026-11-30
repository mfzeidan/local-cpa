#!/usr/bin/env python3
"""
LocalCPA Technical Accounting, Tax & GASB A/B Benchmark (N = 100 Exact-Math Problems).

Compares the exact same local stock LLM in two controlled modes:
  - `--mode naked`: Pure LLM reasoning with ZERO tools (`think=false`, `temperature=0`).
  - `--mode tools`: LocalCPA deterministic calculators via `run_local_llm_chat(..., no_think=True)`.
  - `--mode both`:  Runs both arms back-to-back and writes a reproducible JSON receipt.

Covers 10 institutional CPA/Tax/GASB domains × 10 deterministic seeded variations = 100 problems:
  1. ASC 842 Lease Liability (`calc_lease`)
  2. ASC 835-30 Effective-Interest Bond Pricing (`calc_bond`)
  3. IRS Pub. 946 MACRS Depreciation (`calc_macrs`)
  4. Federal Form 1040 Ordinary Bracket Tax (`calc_tax1040`)
  5. IRS Schedule SE Self-Employment Tax (`calc_schedule_se`)
  6. IRC § 1(h) LTCG + 3.8% NIIT (`calc_cap_gains`)
  7. IRC § 199A QBI Deduction (`calc_qbi_199a`)
  8. GASB 34 Government-Wide Conversion Bridge (`calc_gasb34`)
  9. OMB 2 CFR Part 200 Single Audit Type A Threshold (`calc_single_audit`)
 10. ASC 230 Indirect Operating Cash Flows (`calc_asc230`)

Zero third-party dependencies (pure Python stdlib).

Usage:
  PYTHONPATH=src python3 benchmarks/calc_ab_100.py --self-check
  PYTHONPATH=src python3 benchmarks/calc_ab_100.py \
      --base-url http://127.0.0.1:11434/v1 \
      --model qwen3:8b \
      --mode both \
      --out benchmarks/results/calc_ab_100_qwen3_8b.json
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from local_cpa.calc import dispatch_calc
from local_cpa.classifier import _build_strict_loopback_opener, assert_allowed_llm_url
from local_cpa.web import run_local_llm_chat

_THINK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_NUM_RE = re.compile(r"-?\$?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|-?\$?\d+(?:\.\d{1,2})?")


def _to_cents(val: Any) -> int:
    d = Decimal(str(val).replace("$", "").replace(",", "").strip())
    return int((d * Decimal("100")).quantize(Decimal("1")))


def _fmt_dollars(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    d, r = divmod(abs(int(cents)), 100)
    return f"{sign}${d:,}.{r:02d}"


def _extract_cents_candidates(text: str) -> List[int]:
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


def _matches_cents(text: str, expected_cents: int, *, tol_cents: int = 150) -> bool:
    for c in _extract_cents_candidates(text):
        if abs(c - expected_cents) <= tol_cents:
            return True
    return False


def generate_100_cases(seed: int = 2026) -> List[Dict[str, Any]]:
    """Deterministically generate 100 exact-math accounting/tax/GASB problems with exact ground truth."""
    rng = random.Random(seed)
    cases: List[Dict[str, Any]] = []

    # 1. ASC 842 Lease Liability (10)
    for i in range(1, 11):
        pmt = rng.choice([12500, 18400, 24000, 31500, 42000, 55000, 68500, 75000])
        years = rng.randint(4, 10)
        rate_pct = rng.choice(["4.5", "5.25", "6.0", "6.5", "7.25", "8.0"])
        due = (i % 2 == 0)
        rate_dec = str(Decimal(rate_pct) / Decimal("100"))
        res = dispatch_calc("calc_lease", {"pmt": pmt, "years": years, "rate": rate_dec, "due": due})
        exp_cents = _to_cents(res["lease_liability"])
        timing = "at the beginning of each year (annuity due)" if due else "at the end of each year (ordinary annuity)"
        cases.append({
            "id": f"LEASE-{i:02d}",
            "domain": "ASC 842 Lease",
            "tool": "calc_lease",
            "prompt": (
                f"Under ASC 842, calculate the exact initial Lease Liability for a {years}-year lease "
                f"with annual payments of ${pmt:,} paid {timing}, using an incremental borrowing rate of {rate_pct}%."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 2. ASC 835-30 Bond Pricing (10)
    for i in range(1, 11):
        face = rng.choice([100000, 250000, 500000, 1000000, 2000000])
        stated = rng.choice(["4.0", "5.0", "5.5", "6.0", "7.0"])
        market = rng.choice(["4.5", "5.25", "6.5", "7.5", "8.0"])
        if market == stated:
            market = "6.5" if stated != "6.5" else "7.5"
        years = rng.choice([5, 7, 10])
        res = dispatch_calc("calc_bond", {
            "face": face,
            "stated_rate": str(Decimal(stated) / Decimal("100")),
            "market_rate": str(Decimal(market) / Decimal("100")),
            "years": years,
            "freq": 2,
        })
        exp_cents = _to_cents(res["issue_price"])
        cases.append({
            "id": f"BOND-{i:02d}",
            "domain": "ASC 835 Bond",
            "tool": "calc_bond",
            "prompt": (
                f"Under ASC 835-30, calculate the exact issue price of a ${face:,} face-value bond with a "
                f"{stated}% stated annual coupon paid semi-annually, maturing in {years} years, priced to yield {market}%."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 3. IRS MACRS Depreciation (10)
    for i in range(1, 11):
        cost = rng.choice([48500, 62000, 84500, 115000, 142000, 210000, 325000])
        rec_yrs = rng.choice([5, 7])
        yr = rng.randint(1, rec_yrs)
        conv = "MQ" if i % 2 == 0 else "HY"
        qtr = rng.randint(1, 4) if conv == "MQ" else 1
        params: Dict[str, Any] = {"cost": cost, "recovery_years": rec_yrs, "year": yr, "convention": conv}
        if conv == "MQ":
            params["quarter"] = qtr
        res = dispatch_calc("calc_macrs", params)
        exp_cents = _to_cents(res["depreciation"])
        conv_desc = f"Mid-Quarter (Q{qtr}) convention" if conv == "MQ" else "Half-Year convention"
        cases.append({
            "id": f"MACRS-{i:02d}",
            "domain": "IRS MACRS",
            "tool": "calc_macrs",
            "prompt": (
                f"Using IRS Pub. 946 MACRS GDS tables (200% DB), calculate the exact Year {yr} MACRS depreciation "
                f"deduction for a ${cost:,} {rec_yrs}-year property placed in service under the {conv_desc}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 4. Federal Form 1040 Ordinary Bracket Tax (10)
    for i in range(1, 11):
        year = 2026 if i % 2 == 0 else 2025
        status = rng.choice(["single", "mfj", "hoh"])
        ti = rng.choice([78500, 112400, 148000, 195000, 265000, 340000, 485000])
        res = dispatch_calc("calc_tax1040", {"taxable_income": ti, "year": year, "status": status})
        exp_cents = _to_cents(res["ordinary_income_tax"])
        status_label = {"single": "Single", "mfj": "Married Filing Jointly", "hoh": "Head of Household"}[status]
        cases.append({
            "id": f"T1040-{i:02d}",
            "domain": "Form 1040 Tax",
            "tool": "calc_tax1040",
            "prompt": (
                f"For Tax Year {year}, calculate the exact federal ordinary-income bracket tax for a "
                f"{status_label} filer with Taxable Income of ${ti:,} (no capital gains or credits)."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 5. IRS Schedule SE Self-Employment Tax (10)
    for i in range(1, 11):
        year = 2026 if i % 2 == 0 else 2025
        profit = rng.choice([65000, 95000, 128000, 165000, 215000, 285000])
        w2 = rng.choice([0, 0, 45000, 90000, 130000])
        res = dispatch_calc("calc_schedule_se", {
            "net_schedule_c_profit": profit,
            "w2_ss_wages": w2,
            "w2_medicare_wages": w2,
            "year": year,
            "status": "single",
        })
        exp_cents = _to_cents(res["total_se_tax"])
        w2_txt = f" and W-2 wages of ${w2:,}" if w2 > 0 else " and $0 W-2 wages"
        cases.append({
            "id": f"SE-{i:02d}",
            "domain": "Schedule SE",
            "tool": "calc_schedule_se",
            "prompt": (
                f"For Tax Year {year}, calculate the exact total Self-Employment Tax (Schedule SE, excluding Additional Medicare) "
                f"for a Single filer with Schedule C net profit of ${profit:,}{w2_txt}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 6. IRC § 1(h) LTCG + 3.8% NIIT (10)
    for i in range(1, 11):
        year = 2026 if i % 2 == 0 else 2025
        status = rng.choice(["single", "mfj"])
        ord_ti = rng.choice([45000, 85000, 145000, 210000, 320000])
        ltcg = rng.choice([35000, 60000, 95000, 140000, 220000])
        magi = ord_ti + ltcg + 15000
        res = dispatch_calc("calc_cap_gains", {
            "ordinary_taxable_income": ord_ti,
            "preferential_income": ltcg,
            "year": year,
            "status": status,
            "magi": magi,
            "net_investment_income": ltcg,
        })
        exp_cents = _to_cents(res["total_cap_gains_and_niit"])
        status_label = "Single" if status == "single" else "Married Filing Jointly"
        cases.append({
            "id": f"CG-{i:02d}",
            "domain": "Cap Gains & NIIT",
            "tool": "calc_cap_gains",
            "prompt": (
                f"For Tax Year {year}, calculate the exact combined federal Long-Term Capital Gains tax plus 3.8% NIIT "
                f"for a {status_label} filer with ordinary taxable income of ${ord_ti:,}, long-term capital gains "
                f"(and net investment income) of ${ltcg:,}, and MAGI of ${magi:,}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 7. IRC § 199A QBI Deduction (10)
    for i in range(1, 11):
        year = 2026 if i % 2 == 0 else 2025
        status = rng.choice(["single", "mfj"])
        qbi = rng.choice([120000, 180000, 240000, 310000, 420000])
        ti = qbi + rng.choice([30000, 65000, 110000])
        w2 = rng.choice([40000, 85000, 120000, 160000])
        ubia = rng.choice([0, 50000, 200000])
        sstb = (i % 3 == 0)
        res = dispatch_calc("calc_qbi_199a", {
            "qbi": qbi,
            "taxable_income_before_qbi": ti,
            "w2_wages": w2,
            "ubia": ubia,
            "is_sstb": sstb,
            "year": year,
            "status": status,
        })
        exp_cents = _to_cents(res["qbi_deduction"])
        status_label = "Single" if status == "single" else "Married Filing Jointly"
        sstb_txt = "an SSTB (specified service trade or business)" if sstb else "a non-SSTB business"
        cases.append({
            "id": f"QBI-{i:02d}",
            "domain": "IRC § 199A QBI",
            "tool": "calc_qbi_199a",
            "prompt": (
                f"For Tax Year {year}, calculate the exact IRC § 199A QBI deduction for a {status_label} filer "
                f"operating {sstb_txt} with QBI of ${qbi:,}, taxable income before QBI of ${ti:,} (no capital gains), "
                f"W-2 wages of ${w2:,}, and UBIA of qualified property of ${ubia:,}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 8. GASB 34 Gov-Wide Conversion Bridge (10)
    for i in range(1, 11):
        fc = rng.choice([-450000, 820000, 1450000, 2300000, 3100000])
        cap = rng.choice([950000, 1600000, 2800000, 4200000])
        depr = rng.choice([620000, 1150000, 1850000, 2400000])
        bonds = rng.choice([0, 1500000, 3000000, 5000000])
        princ = rng.choice([400000, 850000, 1250000, 1900000])
        unavail = rng.choice([-120000, 0, 185000, 340000])
        res = dispatch_calc("calc_gasb34", {
            "fund_change": fc,
            "cap_outlay": cap,
            "depr": depr,
            "bond_proceeds": bonds,
            "principal_repaid": princ,
            "unavail_rev_delta": unavail,
        })
        exp_cents = _to_cents(res["gw_change_in_net_position"])
        cases.append({
            "id": f"GASB34-{i:02d}",
            "domain": "GASB 34 Bridge",
            "tool": "calc_gasb34",
            "prompt": (
                f"Under GASB 34, compute the exact Government-Wide Change in Net Position given: "
                f"Governmental Funds net change in fund balance = ${fc:,}, capital outlays = ${cap:,}, "
                f"depreciation expense = ${depr:,}, new bond proceeds = ${bonds:,}, "
                f"bond principal repaid = ${princ:,}, and net change in unavailable property tax revenues = ${unavail:,}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 9. OMB Single Audit Type A Threshold (10)
    for i in range(1, 11):
        awards = rng.choice([
            2400000, 18500000, 25000000, 34000000, 62000000,
            100000000, 185000000, 550000000, 1200000000, 4500000000,
        ])
        low_risk = (i % 2 == 0)
        res = dispatch_calc("calc_single_audit", {
            "total_federal_awards": awards,
            "low_risk_auditee": low_risk,
            "post_2024_rules": True,
        })
        exp_cents = _to_cents(res["type_a_threshold"])
        risk_txt = "a low-risk auditee" if low_risk else "a non-low-risk auditee"
        cases.append({
            "id": f"SA-{i:02d}",
            "domain": "OMB Single Audit",
            "tool": "calc_single_audit",
            "prompt": (
                f"Under the 2024 Revised OMB Uniform Guidance (2 CFR § 200.518), calculate the exact "
                f"Type A program dollar threshold for {risk_txt} with total federal awards expended of ${awards:,}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    # 10. ASC 230 Operating Cash Flows (10)
    for i in range(1, 11):
        ni = rng.choice([185000, 340000, 520000, 780000, 1150000])
        depr = rng.choice([45000, 82000, 125000, 195000])
        gain = rng.choice([0, 18000, 35000])
        loss = rng.choice([0, 12000, 24000])
        ar_d = rng.choice([-32000, 28000, 64000])
        inv_d = rng.choice([-41000, 19000, 53000])
        ap_d = rng.choice([-25000, 22000, 48000])
        res = dispatch_calc("calc_asc230", {
            "net_income": ni,
            "depr": depr,
            "gain_sale": gain,
            "loss_sale": loss,
            "ar_delta": ar_d,
            "inv_delta": inv_d,
            "ap_delta": ap_d,
        })
        exp_cents = _to_cents(res["operating_cash_flow"])
        cases.append({
            "id": f"ASC230-{i:02d}",
            "domain": "ASC 230 Cash Flow",
            "tool": "calc_asc230",
            "prompt": (
                f"Under ASC 230 (indirect method), calculate exact Net Cash Provided by Operating Activities given: "
                f"Net Income = ${ni:,}, Depreciation = ${depr:,}, Gain on sale of equipment = ${gain:,}, "
                f"Loss on sale of asset = ${loss:,}, change in Accounts Receivable = ${ar_d:+,}, "
                f"change in Inventory = ${inv_d:+,}, and change in Accounts Payable = ${ap_d:+,}."
            ),
            "expected_cents": exp_cents,
            "expected_display": _fmt_dollars(exp_cents),
        })

    assert len(cases) == 100, f"Expected 100 cases, got {len(cases)}"
    return cases


def _call_naked_llm(
    *,
    base_url: str,
    model: str,
    question: str,
    timeout_s: float = 90.0,
    allow_private_lan: bool = False,
) -> Tuple[str, int]:
    assert_allowed_llm_url(base_url, allow_private_lan=allow_private_lan)
    opener = _build_strict_loopback_opener()
    parsed = urllib.parse.urlparse(base_url.strip())
    messages = [
        {
            "role": "system",
            "content": "You are a US CPA. Calculate and state the exact final dollar answer clearly.",
        },
        {"role": "user", "content": question},
    ]
    t0 = time.monotonic()
    if parsed.port == 11434 or parsed.path.rstrip("/").endswith("/api"):
        ollama_url = f"{parsed.scheme}://{parsed.netloc}/api/chat"
        payload = {
            "model": model,
            "messages": messages,
            "think": False,
            "stream": False,
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 512},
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
    payload = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 512}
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


def run_benchmark(
    *,
    base_url: str,
    model: str,
    mode: str = "both",
    limit: Optional[int] = None,
    allow_private_lan: bool = False,
) -> Dict[str, Any]:
    cases = generate_100_cases()
    if limit is not None:
        cases = cases[:limit]

    arms = ["naked", "tools"] if mode == "both" else [mode]
    arm_results: Dict[str, Any] = {}

    for arm in arms:
        rows: List[Dict[str, Any]] = []
        by_domain: Dict[str, Dict[str, int]] = {}
        passed_count = 0
        total_ms = 0

        for idx, case in enumerate(cases, start=1):
            dom = case["domain"]
            by_domain.setdefault(dom, {"passed": 0, "total": 0})
            by_domain[dom]["total"] += 1
            try:
                if arm == "naked":
                    reply, latency_ms = _call_naked_llm(
                        base_url=base_url,
                        model=model,
                        question=case["prompt"],
                        allow_private_lan=allow_private_lan,
                    )
                    tools_used: List[str] = []
                else:
                    t0 = time.monotonic()
                    chat_res = run_local_llm_chat(
                        base_url=base_url,
                        model=model,
                        user_message=case["prompt"],
                        allow_private_lan=allow_private_lan,
                        no_think=True,
                        max_turns=3,
                        max_tokens=1024,
                    )
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    reply = str(chat_res.get("reply") or "")
                    tools_used = [
                        str(tc.get("name") or tc.get("tool") or "")
                        for tc in (chat_res.get("tool_calls") or [])
                    ]
                ok = _matches_cents(reply, int(case["expected_cents"]))
                err = ""
            except Exception as exc:
                reply = ""
                latency_ms = 0
                tools_used = []
                ok = False
                err = str(exc)

            if ok:
                passed_count += 1
                by_domain[dom]["passed"] += 1
            total_ms += latency_ms
            if idx % 10 == 0 or idx == len(cases):
                print(
                    f"[{arm.upper()}] {idx:3d}/{len(cases)} | running={passed_count}/{idx} "
                    f"({100.0*passed_count/idx:.1f}%) | last={case['id']} {'PASS' if ok else 'FAIL'}",
                    flush=True,
                )
            rows.append({
                "id": case["id"],
                "domain": dom,
                "expected": case["expected_display"],
                "passed": ok,
                "latency_ms": latency_ms,
                "tools_used": tools_used,
                "error": err,
            })

        arm_results[arm] = {
            "passed": passed_count,
            "total": len(cases),
            "accuracy_pct": round(100.0 * passed_count / len(cases), 1) if cases else 0.0,
            "total_latency_s": round(total_ms / 1000.0, 1),
            "by_domain": by_domain,
            "cases": rows,
        }

    return {
        "benchmark": "local-cpa-calc-ab-100-v1",
        "model": model,
        "base_url": base_url,
        "mode": mode,
        "case_count": len(cases),
        "results": arm_results,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="LocalCPA N=100 Technical Accounting/Tax/GASB A/B Benchmark")
    p.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    p.add_argument("--model", default="qwen3:8b")
    p.add_argument("--mode", choices=["naked", "tools", "both"], default="both")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--allow-private-lan", action="store_true")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--self-check", action="store_true")
    args = p.parse_args(argv)

    if args.self_check:
        cases = generate_100_cases()
        domains = {}
        for c in cases:
            domains[c["domain"]] = domains.get(c["domain"], 0) + 1
        print(json.dumps({
            "self_check": "ok",
            "case_count": len(cases),
            "domains": domains,
            "sample": [{"id": c["id"], "expected": c["expected_display"]} for c in cases[::10]],
        }, indent=2))
        return 0

    summary = run_benchmark(
        base_url=args.base_url,
        model=args.model,
        mode=args.mode,
        limit=args.limit,
        allow_private_lan=args.allow_private_lan,
    )
    print("\n=== SUMMARY ===")
    for arm, data in summary["results"].items():
        print(f"  {arm:6s}: {data['passed']}/{data['total']} ({data['accuracy_pct']}%) in {data['total_latency_s']}s")
        for dom, st in data["by_domain"].items():
            print(f"    - {dom:20s}: {st['passed']}/{st['total']}")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote receipt: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
