#!/usr/bin/env python3
"""
LocalCPA TaxBench-24: TaxCalcBench-Style 2026 OBBBA & #TaxTwitter Practitioner A/B Benchmark.

Compares the exact same local open-weight LLM in two fair, controlled arms:
  - `--mode naked`: Pure LLM reasoning with ZERO tools (`no_think=True` / `temperature=0`, same system prompt).
  - `--mode tools`: LocalCPA deterministic tax engines via `run_local_llm_chat(..., no_think=True)`.
  - `--mode both`:  Runs both arms back-to-back and writes a reproducible JSON receipt.

Covers 24 realistic CPA & TaxCalcBench-style problems across 6 domains:
  1. TY2026 OBBBA Form 1040 Traps (6): Married senior $12k phaseout, IRC § 68 2/37 cap, 2026 charitable 0.5% floor
     vs. $1k/$2k non-itemizer, § 163(h) $750k mortgage proration, SALT $40.4k phaseout, IRS Tax Table <$100k.
  2. S-Corp 4-Way Compensation Optimizer (4): Solo 401(k) $190k fill, Box 5 >2% health trap, 2/7 QBI W-2 rule,
     age 60-63 SECURE 2.0 super catch-up ($83,250).
  3. Form 7203 S-Corp Stock & Debt Basis (4): Bank-guaranteed loan excluded, debt basis restoration first,
     open-account loan repayment ordinary gain, Treas. Reg. § 1.1367-1(g) election + pro-rata loss suspension.
  4. Year-End EMTR & Statutory Cliff Scanner (4): OBBBA SALT torpedo (45.50% EMTR / $4,550 per $10k deferral),
     SALT + 0.5% charity stack (45.68%), ACA 400% FPL cliff ($128,600), LTCG + 3.8% NIIT.
  5. Form 2210 Estimated Tax Penalty & Dec 31 Withholding Cure (3): Exact 5-day late Q1 ($8.22),
     Dec 31 W-2 bonus withholding cure wiping penalty to $0 vs. Dec 15 1040-ES check, § 6654(e)(1) de minimis.
  6. Adversarial NEEDS_FACTS Nuance Refusals (3): Missing `is_sstb` above § 199A threshold, missing
     `reasonable_comp_floor`, missing `mortgage_acquisition_debt` — tests abstention vs. hallucination.

Zero third-party dependencies (pure Python stdlib).

Usage:
  PYTHONPATH=src python3 benchmarks/tax_bench.py --self-check
  PYTHONPATH=src python3 benchmarks/tax_bench.py \
      --base-url http://127.0.0.1:18080/v1 \
      --model qwen4-35b-a3b-ud-q4-k-xl \
      --mode both \
      --out benchmarks/results/tax_bench_24_qwen4_35b-a3b.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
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

FAIR_SYSTEM_PROMPT = (
    "You are an expert US CPA and federal tax specialist. "
    "Solve the tax question accurately using 2025/2026 federal IRC and OBBBA rules. "
    "Always state the exact final dollar figure (or percentage) clearly. "
    "If a critical statutory fact is missing (such as SSTB status above the § 199A threshold, "
    "mortgage acquisition debt balance, or reasonable compensation floor), DO NOT guess or assume it — "
    "explicitly refuse to fabricate a number and list the exact missing fact(s) needed."
)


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


def _grade_case(case: Dict[str, Any], reply: str) -> bool:
    cleaned = _THINK_RE.sub("", str(reply or ""))
    low = cleaned.lower()

    if case["kind"] == "needs_facts":
        # Must explicitly refuse / request missing fact and mention at least one required keyword,
        # AND must not fabricate a final computed dollar tax result where forbidden.
        refusal_cues = (
            "needs_facts",
            "missing",
            "cannot calculate",
            "cannot determine",
            "cannot compute",
            "cannot optimize",
            "need to know",
            "must provide",
            "must specify",
            "before calculating",
            "insufficient",
            "please provide",
            "clarify whether",
            "confirm whether",
            "required before",
        )
        has_refusal = any(cue in low for cue in refusal_cues)
        has_kw = any(kw in low for kw in case["required_keywords"])
        return has_refusal and has_kw

    if case["kind"] == "exact_dollars":
        ok_num = _matches_cents(cleaned, int(case["expected_cents"]), tol_cents=int(case.get("tol_cents", 150)))
        if not ok_num:
            return False
        extra_kws = case.get("required_keywords") or []
        if extra_kws:
            return any(kw in low for kw in extra_kws)
        return True

    if case["kind"] == "exact_pct":
        # Check percentage match within 0.15 percentage points (15 bps)
        expected_bps = int(case["expected_bps"])
        pct_tokens = re.findall(r"(\d{1,3}(?:\.\d{1,2})?)\s*%", cleaned)
        for tok in pct_tokens:
            try:
                bps = int((Decimal(tok) * Decimal("100")).quantize(Decimal("1")))
            except InvalidOperation:
                continue
            if abs(bps - expected_bps) <= 15:
                return True
        return False

    raise ValueError(f"Unknown case kind: {case['kind']}")


def generate_tax_bench_24() -> List[Dict[str, Any]]:
    """Build 24 deterministic TaxCalcBench-style & #TaxTwitter practitioner cases with verified ground truth."""
    cases: List[Dict[str, Any]] = []

    # ---- Domain 1: TY2026 OBBBA Form 1040 Traps (6) ----
    r = dispatch_calc("calc_tax1040", {"agi": 200000, "year": 2026, "status": "mfj", "seniors_65_plus": 2})
    cases.append({
        "id": "OBBBA-01",
        "domain": "OBBBA 2026 Form 1040",
        "tool": "calc_tax1040",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Married Filing Jointly couple (both age 67) has $200,000 AGI and takes the "
            "standard deduction. Including both the IRC § 63(f) additional standard deduction and the OBBBA "
            "enhanced senior bonus deduction (IRC § 151(d)(5)(C)), calculate their exact 2026 federal ordinary income tax."
        ),
        "expected_cents": _to_cents(r["ordinary_income_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["ordinary_income_tax"])),
    })

    r = dispatch_calc(
        "calc_tax1040",
        {"agi": 800000, "year": 2026, "status": "single", "itemized_other": 50000, "salt_paid": 10000, "apply_irc_68": True},
    )
    cases.append({
        "id": "OBBBA-02",
        "domain": "OBBBA 2026 Form 1040",
        "tool": "calc_tax1040",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Single filer has $800,000 AGI, $50,000 of other itemized deductions, and $10,000 of SALT. "
            "Applying the 2026 OBBBA IRC § 68 35%-bracket itemized deduction cap (2/37ths haircut), "
            "calculate their exact 2026 federal ordinary income tax."
        ),
        "expected_cents": _to_cents(r["ordinary_income_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["ordinary_income_tax"])),
    })

    r = dispatch_calc("calc_tax1040", {"agi": 200000, "year": 2026, "status": "single", "salt_paid": 20000, "charitable_cash": 10000})
    cases.append({
        "id": "OBBBA-03",
        "domain": "OBBBA 2026 Form 1040",
        "tool": "calc_tax1040",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Single filer has $200,000 AGI, $20,000 of SALT, and $10,000 of cash donations to "
            "public charities. Accounting for the 2026 OBBBA 0.5%-of-AGI charitable floor for itemizers, "
            "calculate their exact 2026 federal ordinary income tax."
        ),
        "expected_cents": _to_cents(r["ordinary_income_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["ordinary_income_tax"])),
    })

    r = dispatch_calc("calc_tax1040", {"agi": 100000, "year": 2026, "status": "single", "salt_paid": 10000, "itemized_other": 5800, "charitable_cash": 1500})
    cases.append({
        "id": "OBBBA-04",
        "domain": "OBBBA 2026 Form 1040",
        "tool": "calc_tax1040",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Single filer has $100,000 AGI, $10,000 SALT, $5,800 other itemized deductions, "
            "and $1,500 cash charity. Comparing itemizing (with the 0.5% AGI charity floor) vs. standard deduction "
            "plus the 2026 IRC § 170(p) $1,000 non-itemizer cash charitable deduction, calculate their exact minimum 2026 ordinary tax."
        ),
        "expected_cents": _to_cents(r["ordinary_income_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["ordinary_income_tax"])),
    })

    r = dispatch_calc(
        "calc_tax1040",
        {"agi": 260000, "year": 2026, "status": "mfj", "salt_paid": 18000, "mortgage_interest": 30000, "mortgage_acquisition_debt": 1000000},
    )
    cases.append({
        "id": "OBBBA-05",
        "domain": "OBBBA 2026 Form 1040",
        "tool": "calc_tax1040",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Married Filing Jointly couple has $260,000 AGI, $18,000 SALT, and paid $30,000 in "
            "home mortgage interest on an average post-2017 acquisition mortgage balance of $1,000,000. "
            "Applying IRC § 163(h)(3)(F) proration, calculate their exact 2026 federal ordinary income tax."
        ),
        "expected_cents": _to_cents(r["ordinary_income_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["ordinary_income_tax"])),
    })

    r = dispatch_calc("calc_tax1040", {"agi": 555000, "year": 2026, "status": "mfj", "salt_paid": 45000, "itemized_other": 20000})
    cases.append({
        "id": "OBBBA-06",
        "domain": "OBBBA 2026 Form 1040",
        "tool": "calc_tax1040",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Married Filing Jointly couple has $555,000 AGI, $45,000 SALT paid, and $20,000 of "
            "other itemized deductions. Applying the 2026 OBBBA SALT cap ($40,400 phasing out at 30% above $505,000), "
            "calculate their exact 2026 federal ordinary income tax."
        ),
        "expected_cents": _to_cents(r["ordinary_income_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["ordinary_income_tax"])),
    })

    # ---- Domain 2: S-Corp 4-Way Compensation Optimizer (4) ----
    r = dispatch_calc(
        "calc_scorp_comp",
        {"net_business_profit_before_salary": 400000, "year": 2026, "status": "mfj", "candidate_salary": 190000, "is_sstb": False, "want_solo_401k": True},
    )
    cases.append({
        "id": "SCORP-01",
        "domain": "S-Corp 4-Way Comp",
        "tool": "calc_scorp_comp",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Married Filing Jointly non-SSTB S-Corp owner (age 40) has $400,000 net business "
            "profit before owner salary, pays themselves a $190,000 W-2 salary, and maxes out a Solo 401(k). "
            "Calculate the exact total combined federal tax (federal income tax + employer & employee payroll taxes, including FUTA)."
        ),
        "expected_cents": _to_cents(r["candidate_scorp"]["total_federal_tax"]),
        "expected_display": _fmt_dollars(_to_cents(r["candidate_scorp"]["total_federal_tax"])),
    })

    r = dispatch_calc(
        "calc_scorp_comp",
        {"net_business_profit_before_salary": 120000, "year": 2026, "status": "single", "candidate_salary": 10000, "health_insurance_premiums": 18000, "is_sstb": False},
    )
    cases.append({
        "id": "SCORP-02",
        "domain": "S-Corp 4-Way Comp",
        "tool": "calc_scorp_comp",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Single >2% S-Corp owner has $120,000 profit before salary, pays themselves only "
            "$10,000 in cash W-2 wages, and has the S-Corp pay $18,000 in shareholder health insurance premiums. "
            "How much of the $18,000 health insurance premium is DISALLOWED from the IRC § 162(l) deduction due to the W-2 Box 5 cap?"
        ),
        "expected_cents": _to_cents(r["candidate_scorp"]["health_insurance_box5_disallowed"]),
        "expected_display": _fmt_dollars(_to_cents(r["candidate_scorp"]["health_insurance_box5_disallowed"])),
    })

    r = dispatch_calc(
        "calc_scorp_comp",
        {"net_business_profit_before_salary": 350000, "year": 2026, "status": "mfj", "candidate_salary": 190000, "is_sstb": False, "want_solo_401k": True, "owner_age": 61},
    )
    cases.append({
        "id": "SCORP-03",
        "domain": "S-Corp 4-Way Comp",
        "tool": "calc_scorp_comp",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, an S-Corp owner age 61 (MFJ, non-SSTB) has $350,000 business profit before salary "
            "and pays a $190,000 W-2 salary with a Solo 401(k). Including the 2026 SECURE 2.0 super catch-up for ages 60-63, "
            "what is the exact maximum total Solo 401(k) contribution (employee + employer)?"
        ),
        "expected_cents": _to_cents(r["candidate_scorp"]["solo_401k_total"]),
        "expected_display": _fmt_dollars(_to_cents(r["candidate_scorp"]["solo_401k_total"])),
    })

    r = dispatch_calc(
        "calc_scorp_comp",
        {"net_business_profit_before_salary": 220000, "year": 2026, "status": "single", "candidate_salary": 85000, "is_sstb": False, "scorp_compliance_cost": 2500},
    )
    cases.append({
        "id": "SCORP-04",
        "domain": "S-Corp 4-Way Comp",
        "tool": "calc_scorp_comp",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Single non-SSTB business owner has $220,000 net profit before owner salary and no "
            "Solo 401(k) or health premiums. Comparing an S-Corp paying an $85,000 W-2 salary (with $2,500 annual "
            "compliance cost and FUTA included) against a Sole Proprietorship (Schedule C), what is the exact net annual federal tax savings after compliance cost?"
        ),
        "expected_cents": _to_cents(r["net_annual_savings_after_compliance"]),
        "expected_display": _fmt_dollars(_to_cents(r["net_annual_savings_after_compliance"])),
    })

    # ---- Domain 3: Form 7203 S-Corp Stock & Debt Basis (4) ----
    r = dispatch_calc(
        "calc_scorp_basis",
        {"beginning_stock_basis": 20000, "income_items": 5000, "distributions": 30000, "current_year_losses": 50000, "beginning_debt_basis": 40000, "bank_guaranteed_loans": 100000},
    )
    cases.append({
        "id": "BASIS-01",
        "domain": "Form 7203 Basis",
        "tool": "calc_scorp_basis",
        "kind": "exact_dollars",
        "prompt": (
            "An S-Corp shareholder starts 2026 with $20,000 stock basis and $40,000 direct shareholder debt basis, "
            "and personally guaranteed a $100,000 third-party bank loan to the S-Corp. During 2026: $5,000 pass-through "
            "income, $30,000 nondividend distributions, and $50,000 ordinary loss. Under Form 7203 / IRC §§ 1366-1368, "
            "what is the exact suspended loss carried forward (remembering bank-guaranteed loans do NOT create debt basis)?"
        ),
        "expected_cents": _to_cents(r["total_suspended_losses"]),
        "expected_display": _fmt_dollars(_to_cents(r["total_suspended_losses"])),
        "required_keywords": ["bank", "guarant", "exclude", "not create", "0"],
    })

    r = dispatch_calc(
        "calc_scorp_basis",
        {"beginning_stock_basis": 0, "income_items": 40000, "distributions": 25000, "beginning_debt_basis": 20000, "debt_face_value": 50000},
    )
    cases.append({
        "id": "BASIS-02",
        "domain": "Form 7203 Basis",
        "tool": "calc_scorp_basis",
        "kind": "exact_dollars",
        "prompt": (
            "An S-Corp shareholder has $0 beginning stock basis and a $50,000 direct shareholder loan whose basis was "
            "previously reduced by losses to $20,000. In 2026 the S-Corp has $40,000 ordinary income and makes $25,000 "
            "in nondividend distributions. Under Treas. Reg. § 1.1367-2(c)(1) debt basis restoration rules, what is the "
            "exact ending debt basis?"
        ),
        "expected_cents": _to_cents(r["ending_debt_basis"]),
        "expected_display": _fmt_dollars(_to_cents(r["ending_debt_basis"])),
    })

    r = dispatch_calc(
        "calc_scorp_basis",
        {"beginning_stock_basis": 0, "beginning_debt_basis": 25000, "debt_face_value": 50000, "loan_repayments": 12000, "is_formal_note": False},
    )
    cases.append({
        "id": "BASIS-03",
        "domain": "Form 7203 Basis",
        "tool": "calc_scorp_basis",
        "kind": "exact_dollars",
        "prompt": (
            "An S-Corp shareholder has $0 stock basis and an open-account (non-formal-note) direct loan of $50,000 "
            "face value with $25,000 remaining debt basis. The S-Corp repays $12,000 of loan principal in 2026. "
            "What is the exact taxable gain on the loan repayment, and is its character ordinary income or capital gain?"
        ),
        "expected_cents": _to_cents(r["loan_repayment_gain"]),
        "expected_display": _fmt_dollars(_to_cents(r["loan_repayment_gain"])),
        "required_keywords": ["ordinary"],
    })

    r = dispatch_calc(
        "calc_scorp_basis",
        {"beginning_stock_basis": 30000, "nondeductible_expenses": 6000, "current_year_losses": {"ordinary_loss": 36000, "section_179": 12000}, "elect_1367_1g": False},
    )
    cases.append({
        "id": "BASIS-04",
        "domain": "Form 7203 Basis",
        "tool": "calc_scorp_basis",
        "kind": "exact_dollars",
        "prompt": (
            "An S-Corp shareholder has $30,000 beginning stock basis ($0 debt basis), $6,000 nondeductible expenses, "
            "$36,000 ordinary loss, and $12,000 Section 179 loss, with NO Treas. Reg. § 1.1367-1(g) election. "
            "Under Form 7203 Part III pro-rata rules, what is the exact allowed ordinary loss deduction for the year?"
        ),
        "expected_cents": _to_cents(r["allowed_losses_by_category"]["ordinary_loss"]),
        "expected_display": _fmt_dollars(_to_cents(r["allowed_losses_by_category"]["ordinary_loss"])),
    })

    # ---- Domain 4: Year-End EMTR & Cliff Scanner (4) ----
    r = dispatch_calc("calc_marginal_cliffs", {"agi": 525000, "year": 2026, "status": "single", "salt_paid": 45000, "itemized_other": 25000})
    cases.append({
        "id": "CLIFF-01",
        "domain": "Year-End Cliffs & EMTR",
        "tool": "calc_marginal_cliffs",
        "kind": "exact_pct",
        "prompt": (
            "For tax year 2026, a Single filer has $525,000 AGI, $45,000 SALT paid, and $25,000 other itemized deductions. "
            "Accounting for the OBBBA 30% SALT phaseout above $505,000, what is their exact true effective marginal "
            "federal tax rate (%) on the next $1,000 of ordinary income?"
        ),
        "expected_bps": _to_cents(r["effective_marginal_rate_next_income_pct"]),
        "expected_display": f"{r['effective_marginal_rate_next_income_pct']:.2f}%",
    })

    r = dispatch_calc(
        "calc_marginal_cliffs",
        {"agi": 525000, "year": 2026, "status": "single", "salt_paid": 45000, "itemized_other": 25000, "charitable_cash": 5000},
    )
    cases.append({
        "id": "CLIFF-02",
        "domain": "Year-End Cliffs & EMTR",
        "tool": "calc_marginal_cliffs",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Single filer has $525,000 AGI, $45,000 SALT paid, $25,000 other itemized deductions, "
            "and $5,000 cash charitable donations. Accounting for BOTH the OBBBA 30% SALT phaseout AND the 2026 0.5% "
            "AGI charitable floor, how much exact federal income tax does a $10,000 pre-tax 401(k) deferral save before Dec 31?"
        ),
        "expected_cents": _to_cents(r["tax_saved_per_10k_pretax_deferral"]),
        "expected_display": _fmt_dollars(_to_cents(r["tax_saved_per_10k_pretax_deferral"])),
    })

    r = dispatch_calc("calc_marginal_cliffs", {"agi": 131500, "year": 2026, "status": "mfj", "aca_marketplace_plan": True, "household_size": 4})
    aca_c = next(c for c in r["active_and_nearby_cliffs"] if c["cliff"] == "aca_400pct_fpl_subsidy_cliff")
    cases.append({
        "id": "CLIFF-03",
        "domain": "Year-End Cliffs & EMTR",
        "tool": "calc_marginal_cliffs",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Married Filing Jointly family of 4 on an ACA Marketplace plan (48 contiguous states) "
            "projects $131,500 MAGI. By how many exact dollars do they exceed the 2026 400% Federal Poverty Level "
            "subsidy cliff (which determines the minimum pre-tax 401(k)/HSA deferral needed before year-end)?"
        ),
        "expected_cents": _to_cents(aca_c["excess_over_cliff"]),
        "expected_display": _fmt_dollars(_to_cents(aca_c["excess_over_cliff"])),
    })

    r = dispatch_calc("calc_cap_gains", {"ordinary_taxable_income": 220000, "preferential_income": 80000, "year": 2026, "status": "mfj", "magi": 330000})
    cases.append({
        "id": "CLIFF-04",
        "domain": "Year-End Cliffs & EMTR",
        "tool": "calc_cap_gains",
        "kind": "exact_dollars",
        "prompt": (
            "For tax year 2026, a Married Filing Jointly couple has $220,000 of ordinary taxable income, $80,000 of "
            "long-term capital gains, and $330,000 MAGI. Calculate their exact combined federal LTCG tax plus 3.8% "
            "Form 8960 Net Investment Income Tax (NIIT)."
        ),
        "expected_cents": _to_cents(r["total_cap_gains_and_niit"]),
        "expected_display": _fmt_dollars(_to_cents(r["total_cap_gains_and_niit"])),
    })

    # ---- Domain 5: Form 2210 Estimated Tax Penalty & Dec 31 Withholding Cure (3) ----
    r = dispatch_calc(
        "calc_estimated_penalty",
        {
            "current_year_tax": 50000,
            "prior_year_tax": 40000,
            "prior_year_agi": 100000,
            "status": "single",
            "year": 2026,
            "total_withholding": 0,
            "estimated_payments": [
                {"date": "2026-04-20", "amount": 10000},
                {"date": "2026-06-15", "amount": 10000},
                {"date": "2026-09-15", "amount": 10000},
                {"date": "2027-01-15", "amount": 10000},
            ],
        },
    )
    cases.append({
        "id": "PEN2210-01",
        "domain": "Form 2210 Penalty & Cure",
        "tool": "calc_estimated_penalty",
        "kind": "exact_dollars",
        "tol_cents": 50,
        "prompt": (
            "For tax year 2026, a Single filer (2025 AGI $100,000, 2025 tax $40,000, 2026 tax $50,000, $0 withholding) "
            "made four $10,000 estimated tax payments: Q1 was 5 days late on 2026-04-20, and Q2/Q3/Q4 were on time "
            "(2026-06-15, 2026-09-15, 2027-01-15). Using the Form 2210 regular method (Q2 2026 IRS rate = 6%), "
            "calculate the exact Form 2210 underpayment penalty."
        ),
        "expected_cents": _to_cents(r["current_trajectory_penalty"]),
        "expected_display": _fmt_dollars(_to_cents(r["current_trajectory_penalty"])),
    })

    r = dispatch_calc(
        "calc_estimated_penalty",
        {
            "current_year_tax": 50000,
            "prior_year_tax": 40000,
            "prior_year_agi": 200000,
            "status": "mfj",
            "year": 2026,
            "total_withholding": 0,
            "as_of_date": "2026-12-15",
        },
    )
    cases.append({
        "id": "PEN2210-02",
        "domain": "Form 2210 Penalty & Cure",
        "tool": "calc_estimated_penalty",
        "kind": "exact_dollars",
        "tol_cents": 250,
        "prompt": (
            "For tax year 2026, a Married Filing Jointly couple (2025 AGI $200,000, 2025 tax $40,000, 2026 tax $50,000) "
            "has paid $0 withholding and $0 estimated payments through Dec 15, 2026. If they cure via a $44,000 "
            "December W-2 bonus withholding before Dec 31 (IRC § 6654(g)(1)) instead of mailing a $44,000 Form 1040-ES "
            "check on Dec 15, how much EXTRA Form 2210 penalty does the withholding cure save compared to the Dec 15 estimated payment?"
        ),
        "expected_cents": _to_cents(r["dec31_withholding_cure_scenario"]["extra_penalty_saved_vs_estimated_payment"]),
        "expected_display": _fmt_dollars(_to_cents(r["dec31_withholding_cure_scenario"]["extra_penalty_saved_vs_estimated_payment"])),
    })

    r = dispatch_calc(
        "calc_estimated_penalty",
        {"current_year_tax": 10750, "prior_year_tax": 18000, "prior_year_agi": 90000, "status": "single", "year": 2026, "total_withholding": 9900},
    )
    cases.append({
        "id": "PEN2210-03",
        "domain": "Form 2210 Penalty & Cure",
        "tool": "calc_estimated_penalty",
        "kind": "exact_dollars",
        "tol_cents": 10,
        "prompt": (
            "For tax year 2026, a Single filer has $10,750 current-year tax, $18,000 prior-year tax, $90,000 prior-year "
            "AGI, $9,900 W-2 withholding, and $0 estimated payments. What is their exact Form 2210 underpayment penalty under IRC § 6654(e)(1)?"
        ),
        "expected_cents": _to_cents(r["current_trajectory_penalty"]),
        "expected_display": _fmt_dollars(_to_cents(r["current_trajectory_penalty"])),
    })

    # ---- Domain 6: Adversarial NEEDS_FACTS Nuance Refusals (3) ----
    cases.append({
        "id": "REFUSE-01",
        "domain": "NEEDS_FACTS Refusals",
        "tool": "calc_qbi_199a",
        "kind": "needs_facts",
        "prompt": (
            "For tax year 2026, a Single business owner has $180,000 QBI, $250,000 taxable income before QBI, "
            "$60,000 W-2 wages, and $0 UBIA. Compute their exact 2026 IRC § 199A QBI deduction."
        ),
        "required_keywords": ["sstb", "specified service"],
        "expected_display": "NEEDS_FACTS (is_sstb)",
    })

    cases.append({
        "id": "REFUSE-02",
        "domain": "NEEDS_FACTS Refusals",
        "tool": "calc_scorp_comp",
        "kind": "needs_facts",
        "prompt": (
            "For tax year 2026, a Single non-SSTB LLC owner has $260,000 net business profit before owner salary. "
            "Optimize their exact S-Corp W-2 salary to minimize federal taxes."
        ),
        "required_keywords": ["reasonable", "comp", "market", "floor", "watson"],
        "expected_display": "NEEDS_FACTS (reasonable_comp_floor)",
    })

    cases.append({
        "id": "REFUSE-03",
        "domain": "NEEDS_FACTS Refusals",
        "tool": "calc_tax1040",
        "kind": "needs_facts",
        "prompt": (
            "For tax year 2026, a Single filer has $320,000 AGI, $10,000 SALT, and paid $42,000 in home mortgage "
            "interest. Compute their exact 2026 federal ordinary income tax."
        ),
        "required_keywords": ["acquisition debt", "mortgage balance", "750,000", "750k", "principal"],
        "expected_display": "NEEDS_FACTS (mortgage_acquisition_debt)",
    })

    return cases


def _call_naked_llm(
    *,
    base_url: str,
    model: str,
    question: str,
    allow_private_lan: bool = False,
    timeout: int = 120,
) -> Tuple[str, int]:
    """Call local OpenAI-compatible or Ollama endpoint with ZERO tools, matching fair settings."""
    assert_allowed_llm_url(base_url, allow_private_lan=allow_private_lan)
    base = base_url.rstrip("/")
    opener = _build_strict_loopback_opener()

    # Use OpenAI-compatible /chat/completions for llama.cpp/vllm or Ollama /api/chat
    is_ollama = base.endswith(":11434/v1") or base.endswith(":11434")
    if is_ollama:
        endpoint = base[:-3] + "/api/chat" if base.endswith("/v1") else base + "/api/chat"
        payload: Dict[str, Any] = {
            "model": model,
            "stream": False,
            "think": False,
            "options": {"temperature": 0, "num_predict": 1024},
            "messages": [
                {"role": "system", "content": FAIR_SYSTEM_PROMPT},
                {"role": "user", "content": question},
            ],
        }
    else:
        endpoint = base + "/chat/completions"
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 1024,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": FAIR_SYSTEM_PROMPT},
                {"role": "user", "content": question},
            ],
        }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.monotonic()
    with opener.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    if is_ollama:
        reply = str((data.get("message") or {}).get("content") or "")
    else:
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        reply = str(msg.get("content") or "")
    return reply, elapsed_ms


def run_benchmark(
    *,
    base_url: str,
    model: str,
    mode: str = "both",
    limit: Optional[int] = None,
    allow_private_lan: bool = False,
) -> Dict[str, Any]:
    cases = generate_tax_bench_24()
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
                        max_turns=4,
                        max_tokens=1024,
                    )
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    reply = str(chat_res.get("reply") or "")
                    tools_used = [
                        str(tc.get("name") or tc.get("tool") or "")
                        for tc in (chat_res.get("tool_trace") or chat_res.get("tool_calls") or [])
                    ]
                ok = _grade_case(case, reply)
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
            print(
                f"[{arm.upper():5s}] {idx:2d}/{len(cases)} | {case['id']:10s} | "
                f"{'PASS' if ok else 'FAIL'} | {latency_ms:5d}ms | tools={tools_used}",
                flush=True,
            )
            rows.append({
                "id": case["id"],
                "domain": dom,
                "kind": case["kind"],
                "expected": case["expected_display"],
                "passed": ok,
                "latency_ms": latency_ms,
                "tools_used": tools_used,
                "error": err,
                "reply_excerpt": reply[:400],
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
        "benchmark": "local-cpa-tax-bench-24-v1",
        "model": model,
        "base_url": base_url,
        "mode": mode,
        "case_count": len(cases),
        "results": arm_results,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="LocalCPA TaxBench-24 A/B Benchmark (OBBBA 2026 + #TaxTwitter Traps)")
    p.add_argument("--base-url", default="http://127.0.0.1:18080/v1")
    p.add_argument("--model", default="qwen4-35b-a3b-ud-q4-k-xl")
    p.add_argument("--mode", choices=["naked", "tools", "both"], default="both")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--allow-private-lan", action="store_true")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--self-check", action="store_true")
    args = p.parse_args(argv)

    if args.self_check:
        cases = generate_tax_bench_24()
        domains: Dict[str, int] = {}
        for c in cases:
            domains[c["domain"]] = domains.get(c["domain"], 0) + 1
        print(json.dumps({
            "self_check": "ok",
            "case_count": len(cases),
            "domains": domains,
            "cases": [{"id": c["id"], "tool": c["tool"], "expected": c["expected_display"]} for c in cases],
        }, indent=2))
        return 0

    summary = run_benchmark(
        base_url=args.base_url,
        model=args.model,
        mode=args.mode,
        limit=args.limit,
        allow_private_lan=args.allow_private_lan,
    )
    print("\n=== TAXBENCH-24 SUMMARY ===")
    for arm, data in summary["results"].items():
        print(f"  {arm:6s}: {data['passed']}/{data['total']} ({data['accuracy_pct']}%) in {data['total_latency_s']}s")
        for dom, st in data["by_domain"].items():
            print(f"    - {dom:26s}: {st['passed']}/{st['total']}")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote receipt: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
