"""
LocalCPA Extended Institutional Accounting, Tax & Audit Calculators.
- Pure Python Decimal (exact 28-digit arithmetic, zero external dependencies)
- Imports shared primitives from leaf module `local_cpa.primitives` (zero circular imports):
    1. calc_schedule_se   (IRS Schedule SE + Form 8959 Additional Medicare, 2025/2026)
    2. calc_cap_gains     (IRS Qualified Dividends & LTCG Tax Worksheet + Form 8960 3.8% NIIT, 2025/2026)
    3. calc_qbi_199a      (IRC § 199A QBI Deduction w/ 2025 & 2026 OBBBA phase-in, SSTB & $400 min floor)
    4. calc_audit_sample  (AICPA AU-C 530 Monetary Unit Sampling size, interval & Upper Misstatement Limit)
    5. calc_inventory     (ASC 330 FIFO/WA LCNRV & LIFO Lower of Cost or Market [LCM] + balanced JEs)
    6. calc_payroll_je    (Gross-to-Net Payroll w/ 0.9% Addl Medicare withholding + Employer FICA/FUTA/SUTA JEs)
"""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from .primitives import CENT, D, check_journal_entry, fmt_money, parse_rate, r2, strict_int, to_bool


def _r0(val: Decimal) -> Decimal:
    """Round to nearest whole dollar (ROUND_HALF_UP) for IRS form return preparation."""
    return val.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(CENT)

# ---------------- 2025 & 2026 Verified Statutory Tables ----------------

SS_WAGE_BASE = {
    2025: Decimal("176100"),
    2026: Decimal("184500"),
}

ADDL_MEDICARE_THRESHOLD = {
    "single": Decimal("200000"),
    "hoh": Decimal("200000"),
    "mfj": Decimal("250000"),
    "mfs": Decimal("125000"),
}

# IRC § 3102(f)(1): Employer 0.9% Additional Medicare withholding threshold is ALWAYS $200,000 YTD regardless of filing status
EMPLOYER_ADDL_MEDICARE_WITHHOLDING_THRESHOLD = Decimal("200000.00")

NIIT_THRESHOLD = ADDL_MEDICARE_THRESHOLD

# Rev. Proc. 2024-40 (2025) & Rev. Proc. 2025-32 (2026): (0% upper, 15% upper)
LTCG_THRESHOLDS = {
    2025: {
        "single": (Decimal("48350"), Decimal("533400")),
        "mfj": (Decimal("96700"), Decimal("600050")),
        "hoh": (Decimal("64750"), Decimal("566700")),
        "mfs": (Decimal("48350"), Decimal("300000")),
    },
    2026: {
        "single": (Decimal("49450"), Decimal("545500")),
        "mfj": (Decimal("98900"), Decimal("613700")),
        "hoh": (Decimal("66200"), Decimal("579600")),
        "mfs": (Decimal("49450"), Decimal("306850")),
    },
}

# Rev. Proc. 2024-40 (2025) & Rev. Proc. 2025-32 + OBBBA (2026): (threshold, phase_in_width)
# Note: Per Rev. Proc. 2025-32, 2026 MFS threshold is $201,775 (separately rounded to $25 under § 199A(e)(2)(B)).
QBI_THRESHOLDS = {
    2025: {
        "single": (Decimal("197300"), Decimal("50000")),
        "hoh": (Decimal("197300"), Decimal("50000")),
        "mfs": (Decimal("197300"), Decimal("50000")),
        "mfj": (Decimal("394600"), Decimal("100000")),
    },
    2026: {
        "single": (Decimal("201750"), Decimal("75000")),
        "hoh": (Decimal("201750"), Decimal("75000")),
        "mfs": (Decimal("201775"), Decimal("75000")),
        "mfj": (Decimal("403500"), Decimal("150000")),
    },
}

# AICPA Audit Guide (Audit Sampling / AU-C 530) Poisson zero-error reliability factors by confidence level (%)
MUS_RELIABILITY_FACTORS = {
    95: Decimal("3.00"),
    90: Decimal("2.31"),
    85: Decimal("1.90"),
    80: Decimal("1.61"),
    75: Decimal("1.39"),
    70: Decimal("1.21"),
    65: Decimal("1.05"),
    60: Decimal("0.92"),
    50: Decimal("0.70"),
}

# AICPA Audit Guide (Audit Sampling) confidence-specific expected-misstatement expansion factors
MUS_EXPANSION_FACTORS = {
    95: Decimal("1.60"),
    90: Decimal("1.50"),
    85: Decimal("1.40"),
    80: Decimal("1.30"),
    75: Decimal("1.20"),
    70: Decimal("1.15"),
    65: Decimal("1.10"),
    60: Decimal("1.05"),
    50: Decimal("1.00"),
}

# Poisson incremental reliability factor increments (R_k - R_{k-1}) for k = 1..5 overstatement taintings
MUS_INCREMENTAL = {
    95: [Decimal("1.75"), Decimal("1.55"), Decimal("1.46"), Decimal("1.40"), Decimal("1.36")],
    90: [Decimal("1.58"), Decimal("1.44"), Decimal("1.37"), Decimal("1.32"), Decimal("1.28")],
    85: [Decimal("1.47"), Decimal("1.36"), Decimal("1.31"), Decimal("1.27"), Decimal("1.24")],
    80: [Decimal("1.39"), Decimal("1.30"), Decimal("1.26"), Decimal("1.23"), Decimal("1.21")],
    75: [Decimal("1.33"), Decimal("1.25"), Decimal("1.22"), Decimal("1.19"), Decimal("1.17")],
    70: [Decimal("1.27"), Decimal("1.21"), Decimal("1.18"), Decimal("1.16"), Decimal("1.14")],
    65: [Decimal("1.22"), Decimal("1.17"), Decimal("1.15"), Decimal("1.13"), Decimal("1.12")],
    60: [Decimal("1.18"), Decimal("1.14"), Decimal("1.12"), Decimal("1.10"), Decimal("1.09")],
    50: [Decimal("1.10"), Decimal("1.08"), Decimal("1.07"), Decimal("1.06"), Decimal("1.05")],
}


# ---------------- 1. IRS Schedule SE & Form 8959 ----------------

def calc_schedule_se(
    net_schedule_c_profit: Any,
    w2_ss_wages: Any = 0,
    w2_medicare_wages: Optional[Any] = None,
    year: int = 2026,
    status: str = "single",
    irs_form_rounding: Any = False,
) -> Dict[str, Any]:
    """
    IRS Schedule SE (Self-Employment Tax) + Form 8959 (0.9% Additional Medicare Tax).
    Per IRC § 1402(b)(2), the $400 floor is tested on net earnings from self-employment (92.35% of profit).
    Per IRC § 164(f), the 50% above-the-line SE deduction applies to OASDI + regular 2.9% Medicare only (NOT 0.9% Additional Medicare).
    When `irs_form_rounding=True`, rounds Schedule SE / Form 8959 line items to whole dollars (ROUND_HALF_UP).
    """
    year = strict_int(year, "year")
    st = status.lower().strip()
    if year not in SS_WAGE_BASE or st not in ADDL_MEDICARE_THRESHOLD:
        raise ValueError(f"Unsupported year={year} / status={status}")

    use_irs_round = to_bool(irs_form_rounding)
    rnd = _r0 if use_irs_round else r2

    profit = rnd(D(net_schedule_c_profit))
    w2_ss = max(Decimal("0.00"), rnd(D(w2_ss_wages)))
    w2_med = w2_ss if w2_medicare_wages is None else max(Decimal("0.00"), rnd(D(w2_medicare_wages)))

    net_se = rnd(max(Decimal("0.00"), profit) * Decimal("0.9235"))
    scope_limitations = [
        "Tests IRC § 1402(b)(2) $400 floor on net SE earnings (92.35% of profit); excludes church employee $108.28 rule and optional farm/nonfarm methods.",
        "Form 8959 calculation covers Additional Medicare attributable to net SE earnings on top of supplied W-2 Medicare wages; does not reconcile W-2 Box 6 Additional Medicare withholding or MFJ combined spouse W-2 wages separately.",
    ]

    if net_se < Decimal("400.00"):
        return {
            "standard": f"IRS Schedule SE / IRC § 1401 ({year}, {st.upper()})",
            "ss_wage_base": float(SS_WAGE_BASE[year]),
            "irs_form_rounding": use_irs_round,
            "net_se_earnings_9235": float(net_se),
            "oasdi_tax_12_4pct": 0.0,
            "medicare_tax_2_9pct": 0.0,
            "total_se_tax": 0.0,
            "formatted_total_se_tax": "$0.00",
            "deductible_half_se_tax": 0.0,
            "additional_medicare_tax_8959": 0.0,
            "total_se_and_addl_medicare": 0.0,
            "note": f"Net SE earnings (92.35% of profit = {fmt_money(net_se)}) are below the $400.00 IRC § 1402(b)(2) floor — no Schedule SE tax owed.",
            "scope_limitations": scope_limitations,
        }

    ss_cap = SS_WAGE_BASE[year]
    rem_ss_cap = max(Decimal("0.00"), ss_cap - w2_ss)
    ss_taxable = min(net_se, rem_ss_cap)

    oasdi_tax = rnd(ss_taxable * Decimal("0.124"))
    med_tax = rnd(net_se * Decimal("0.029"))
    tot_se = rnd(oasdi_tax + med_tax)
    ded_half = rnd(tot_se * Decimal("0.50"))

    # Form 8959: 0.9% Additional Medicare applies to combined Medicare wages + net SE earnings over threshold
    addl_thresh = ADDL_MEDICARE_THRESHOLD[st]
    combined_med_base = rnd(w2_med + net_se)
    excess_med = max(Decimal("0.00"), combined_med_base - addl_thresh)
    addl_med_on_se = rnd(min(net_se, excess_med) * Decimal("0.009"))

    return {
        "standard": f"IRS Schedule SE / Form 8959 ({year}, {st.upper()})",
        "ss_wage_base": float(ss_cap),
        "irs_form_rounding": use_irs_round,
        "net_se_earnings_9235": float(net_se),
        "remaining_ss_wage_base": float(rem_ss_cap),
        "oasdi_tax_12_4pct": float(oasdi_tax),
        "medicare_tax_2_9pct": float(med_tax),
        "total_se_tax": float(tot_se),
        "formatted_total_se_tax": fmt_money(tot_se),
        "deductible_half_se_tax": float(ded_half),
        "additional_medicare_tax_8959": float(addl_med_on_se),
        "total_se_and_addl_medicare": float(rnd(tot_se + addl_med_on_se)),
        "scope_limitations": scope_limitations,
    }


# ---------------- 2. IRS Capital Gains & Qualified Dividends + Form 8960 NIIT ----------------

def calc_cap_gains(
    ordinary_taxable_income: Any,
    preferential_income: Any,
    year: int = 2026,
    status: str = "single",
    magi: Optional[Any] = None,
    net_investment_income: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    IRS Qualified Dividends & Capital Gain Tax Worksheet (0%/15%/20% stacking on top of ordinary taxable income)
    plus Form 8960 3.8% Net Investment Income Tax (NIIT) when `magi` is supplied.
    """
    year = strict_int(year, "year")
    st = status.lower().strip()
    if year not in LTCG_THRESHOLDS or st not in LTCG_THRESHOLDS[year]:
        raise ValueError(f"Unsupported year={year} / status={status}")

    ord_ti = max(Decimal("0.00"), r2(D(ordinary_taxable_income)))
    pref = max(Decimal("0.00"), r2(D(preferential_income)))
    t0, t15 = LTCG_THRESHOLDS[year][st]

    # Stack preferential income directly on top of ordinary taxable income
    room_0 = max(Decimal("0.00"), t0 - ord_ti)
    at_0 = min(pref, room_0)
    rem = pref - at_0

    room_15 = max(Decimal("0.00"), t15 - max(ord_ti, t0))
    at_15 = min(rem, room_15)
    at_20 = max(Decimal("0.00"), rem - at_15)

    tax_15 = r2(at_15 * Decimal("0.15"))
    tax_20 = r2(at_20 * Decimal("0.20"))
    pref_tax = r2(tax_15 + tax_20)

    niit_tax = Decimal("0.00")
    niit_base = Decimal("0.00")
    if magi is not None:
        magi_d = r2(D(magi))
        nii_d = pref if net_investment_income is None else max(Decimal("0.00"), r2(D(net_investment_income)))
        excess_magi = max(Decimal("0.00"), magi_d - NIIT_THRESHOLD[st])
        niit_base = min(nii_d, excess_magi)
        niit_tax = r2(niit_base * Decimal("0.038"))

    return {
        "standard": f"IRC § 1(h) LTCG / Qualified Dividends & Form 8960 NIIT ({year}, {st.upper()})",
        "ordinary_taxable_income": float(ord_ti),
        "preferential_income": float(pref),
        "brackets": [
            {"rate": "0%", "income": float(at_0), "tax": 0.0},
            {"rate": "15%", "income": float(at_15), "tax": float(tax_15)},
            {"rate": "20%", "income": float(at_20), "tax": float(tax_20)},
        ],
        "preferential_tax": float(pref_tax),
        "niit_base": float(niit_base),
        "niit_tax_3_8pct": float(niit_tax),
        "total_cap_gains_and_niit": float(r2(pref_tax + niit_tax)),
        "formatted_total": fmt_money(pref_tax + niit_tax),
        "scope_limitations": [
            "Expects already-netted preferential income (net LTCG + qualified dividends); does NOT perform Schedule D short-term/long-term loss netting or the $3,000 capital loss deduction limit.",
            "Excludes 28% collectibles / § 1202 gain, 25% unrecaptured § 1250 gain, AMT preference adjustments, and state capital gains tax.",
        ],
    }


# ---------------- 3. IRC § 199A QBI Deduction ----------------

def calc_qbi_199a(
    qbi: Any,
    taxable_income_before_qbi: Any,
    net_capital_gain: Any = 0,
    w2_wages: Any = 0,
    ubia: Any = 0,
    is_sstb: Optional[Any] = None,
    year: int = 2026,
    status: str = "single",
    active_material_participation: Any = False,
) -> Dict[str, Any]:
    """
    IRC § 199A Qualified Business Income (QBI) Deduction (2025 Rev. Proc. 2024-40 & 2026 Rev. Proc. 2025-32 / OBBBA).
    Handles below-threshold, partial phase-in (both non-SSTB and SSTB), above-ceiling, 20% taxable income cap,
    and the 2026 OBBBA § 199A(i) $400 minimum QBI deduction for taxpayers with >= $1,000 active QBI.
    Above the § 199A threshold, explicitly requires `is_sstb` (returns `NEEDS_FACTS` if omitted).
    """
    year = strict_int(year, "year")
    st = status.lower().strip()
    if year not in QBI_THRESHOLDS or st not in QBI_THRESHOLDS[year]:
        raise ValueError(f"Unsupported year={year} / status={status}")

    sstb: Optional[bool] = None if is_sstb is None else to_bool(is_sstb)
    is_active = to_bool(active_material_participation)
    qbi_d = r2(D(qbi))
    ti_d = max(Decimal("0.00"), r2(D(taxable_income_before_qbi)))
    ncg_d = max(Decimal("0.00"), r2(D(net_capital_gain)))
    w2_d = max(Decimal("0.00"), r2(D(w2_wages)))
    ubia_d = max(Decimal("0.00"), r2(D(ubia)))

    thresh, width = QBI_THRESHOLDS[year][st]
    ceiling = thresh + width
    overall_cap = r2(max(Decimal("0.00"), ti_d - ncg_d) * Decimal("0.20"))

    scope_limitations = [
        "Single-business calculation; does not model multi-business aggregation (Treas. Reg. § 1.199A-4), QBI loss carryforwards, REIT/PTP dividends, or agricultural/horticultural cooperative § 199A(g) reductions.",
        "For 2026+, the OBBBA § 199A(i) $400 minimum deduction for >= $1,000 active QBI is applied only when active_material_participation=true.",
    ]

    if qbi_d <= 0 or overall_cap <= 0:
        return {
            "standard": f"IRC § 199A QBI Deduction ({year}, {st.upper()})",
            "threshold": float(thresh),
            "phase_in_ceiling": float(ceiling),
            "regime": "zero_qbi_or_taxable_income",
            "qbi_deduction": 0.0,
            "formatted_qbi_deduction": "$0.00",
            "obbba_400_minimum_applied": False,
            "scope_limitations": scope_limitations,
        }

    # Strict NEEDS_FACTS refusal above threshold: never silently assume non-SSTB
    if ti_d > thresh and sstb is None:
        return {
            "status": "NEEDS_FACTS",
            "missing_facts": ["is_sstb"],
            "standard": f"IRC § 199A(d) ({year}, {st.upper()})",
            "threshold": float(thresh),
            "phase_in_ceiling": float(ceiling),
            "taxable_income_before_qbi": float(ti_d),
            "error": (
                f"NEEDS_FACTS: Taxable income (${ti_d:,.2f}) exceeds the {year} IRC § 199A threshold "
                f"(${thresh:,.2f}). Explicitly pass is_sstb=true or is_sstb=false (Specified Service Trade or "
                "Business under IRC § 199A(d)(2): health, law, accounting, actuarial, performing arts, consulting, "
                "athletics, financial/brokerage services)."
            ),
            "scope_limitations": scope_limitations,
        }

    tentative_20 = r2(qbi_d * Decimal("0.20"))
    wage_ubia_limit = r2(max(w2_d * Decimal("0.50"), w2_d * Decimal("0.25") + ubia_d * Decimal("0.025")))
    applicable_pct = Decimal("1")

    if ti_d <= thresh:
        regime = "below_threshold_full_20pct"
        component = tentative_20
    elif ti_d >= ceiling:
        if sstb:
            regime = "above_ceiling_sstb_disallowed"
            component = Decimal("0.00")
        else:
            regime = "above_ceiling_w2_ubia_limited"
            component = min(tentative_20, wage_ubia_limit)
    else:
        phase_ratio = (ti_d - thresh) / width
        if sstb:
            regime = "phase_in_sstb"
            applicable_pct = Decimal("1") - phase_ratio
            adj_tent = r2(tentative_20 * applicable_pct)
            adj_limit = r2(wage_ubia_limit * applicable_pct)
            excess = max(Decimal("0.00"), adj_tent - adj_limit)
            component = r2(adj_tent - excess * phase_ratio)
        else:
            regime = "phase_in_non_sstb"
            excess = max(Decimal("0.00"), tentative_20 - wage_ubia_limit)
            component = r2(tentative_20 - excess * phase_ratio)

    final_ded = min(component, overall_cap)
    min_floor_applied = False
    effective_active_qbi = r2(qbi_d * applicable_pct) if (sstb and regime == "phase_in_sstb") else qbi_d
    if (
        year >= 2026
        and is_active
        and overall_cap > Decimal("0.00")
        and regime != "above_ceiling_sstb_disallowed"
        and effective_active_qbi >= Decimal("1000.00")
    ):
        floor_amt = min(Decimal("400.00"), ti_d)
        if floor_amt > final_ded:
            final_ded = floor_amt
            min_floor_applied = True
            regime = f"{regime}_obbba_400_min_floor"

    return {
        "standard": f"IRC § 199A QBI Deduction ({year}, {st.upper()})",
        "threshold": float(thresh),
        "phase_in_ceiling": float(ceiling),
        "is_sstb": sstb,
        "regime": regime,
        "tentative_20pct_qbi": float(tentative_20),
        "w2_ubia_limit": float(wage_ubia_limit),
        "qbi_component": float(component),
        "overall_20pct_taxable_income_cap": float(overall_cap),
        "obbba_400_minimum_applied": min_floor_applied,
        "qbi_deduction": float(final_ded),
        "formatted_qbi_deduction": fmt_money(final_ded),
        "scope_limitations": scope_limitations,
    }


# ---------------- 4. AICPA AU-C 530 Monetary Unit Sampling (MUS) ----------------

def calc_audit_sample(
    book_value: Any,
    tolerable_misstatement: Any,
    confidence_level: int = 95,
    expected_misstatement: Any = 0,
    findings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    AICPA AU-C 530 Monetary Unit Sampling (MUS):
      - Sample size n (exact Decimal ceiling) & exact unrounded sampling interval J = BV / n
      - Uses confidence-specific AICPA expected-misstatement expansion factors
      - Rejects non-positive finding book_value (<= 0) and explicitly flags understatements
      - Uses exact unrounded interval J for basic precision, projections, and incremental allowance so zero-error samples do not spuriously exceed tolerable misstatement by $0.01
    """
    bv = r2(D(book_value))
    tm = r2(D(tolerable_misstatement))
    em = r2(D(expected_misstatement))
    conf = strict_int(confidence_level, "confidence_level")
    if bv <= 0 or tm <= 0:
        raise ValueError("book_value and tolerable_misstatement must be > 0")
    if em < 0:
        raise ValueError("expected_misstatement cannot be negative")
    if conf not in MUS_RELIABILITY_FACTORS:
        raise ValueError(f"Unsupported confidence_level={conf}. Choose from {sorted(MUS_RELIABILITY_FACTORS)}.")
    if em >= tm:
        raise ValueError("expected_misstatement must be less than tolerable_misstatement")

    rf = MUS_RELIABILITY_FACTORS[conf]
    exp_factor = MUS_EXPANSION_FACTORS[conf]
    eff_tm = tm - (em * exp_factor) if em > 0 else tm
    if eff_tm <= 0:
        raise ValueError(
            f"expected_misstatement ({fmt_money(em)}) × expansion factor ({exp_factor}) "
            f">= tolerable_misstatement ({fmt_money(tm)}); population is unsuitable for MUS."
        )
    raw_n = (bv * rf) / eff_tm
    n = max(1, int(raw_n.to_integral_value(rounding=ROUND_CEILING)))
    exact_interval = bv / Decimal(n)
    disp_interval = r2(exact_interval)

    scope_limitations = [
        "Standard Poisson MUS tests for overstatement only; zero/negative balances and understatements must be evaluated separately.",
        "Sample size uses AICPA Audit Guide confidence-specific expansion factors; exact unrounded interval (book_value / n) is used internally for basic precision and Upper Misstatement Limit (UML).",
    ]

    out: Dict[str, Any] = {
        "standard": "AICPA AU-C 530 (Monetary Unit Sampling)",
        "book_value": float(bv),
        "tolerable_misstatement": float(tm),
        "confidence_level_pct": conf,
        "reliability_factor": float(rf),
        "expansion_factor": float(exp_factor),
        "sample_size": n,
        "sampling_interval": float(disp_interval),
        "formatted_interval": fmt_money(disp_interval),
        "scope_limitations": scope_limitations,
    }

    if findings is not None:
        taintings: List[Decimal] = []
        actual_large = Decimal("0.00")
        proj_small_exact = Decimal("0")
        item_details: List[Dict[str, Any]] = []
        understatements: List[Dict[str, Any]] = []
        eval_warnings: List[str] = []

        for f in findings:
            fbv = r2(D(f["book_value"]))
            fav = r2(D(f["audit_value"]))
            if fbv <= 0:
                raise ValueError(
                    f"MUS finding book_value must be > 0 (got {fbv}). Zero or negative balances cannot be evaluated in MUS."
                )
            mis = r2(fbv - fav)
            if mis < 0:
                under_amt = abs(mis)
                understatements.append({
                    "book_value": float(fbv),
                    "audit_value": float(fav),
                    "understatement": float(under_amt),
                    "note": "Understatement detected (audit_value > book_value). MUS does not net understatements against overstatements; evaluate separately.",
                })
                continue
            if mis == 0:
                continue
            if fbv >= exact_interval:
                actual_large += mis
                item_details.append({
                    "book_value": float(fbv),
                    "audit_value": float(fav),
                    "misstatement": float(mis),
                    "treatment": "100%_individually_significant",
                })
            else:
                taint = mis / fbv
                taintings.append(taint)
                proj_exact = taint * exact_interval
                proj_small_exact += proj_exact
                item_details.append({
                    "book_value": float(fbv),
                    "audit_value": float(fav),
                    "tainting_pct": f"{taint * 100:.2f}%",
                    "projected": float(r2(proj_exact)),
                })

        if understatements:
            eval_warnings.append(
                f"{len(understatements)} understatement finding(s) detected. Standard MUS UML evaluates overstatements only; perform separate understatement procedures."
            )

        taintings.sort(reverse=True)
        basic_precision_exact = rf * exact_interval
        inc_tbl = MUS_INCREMENTAL[conf]
        inc_allowance_exact = Decimal("0")
        for idx, t in enumerate(taintings):
            factor = inc_tbl[min(idx, len(inc_tbl) - 1)] - Decimal("1")
            inc_allowance_exact += t * exact_interval * factor

        basic_precision = r2(basic_precision_exact)
        total_projected = r2(actual_large + proj_small_exact)
        inc_allowance = r2(inc_allowance_exact)
        uml = r2(basic_precision_exact + actual_large + proj_small_exact + inc_allowance_exact)

        conclusion = "ACCEPT_POPULATION" if uml <= tm else "REJECT_POPULATION_EXCEEDS_TOLERABLE"
        if understatements and conclusion == "ACCEPT_POPULATION":
            conclusion = "ACCEPT_OVERSTATEMENT_ONLY_REVIEW_UNDERSTATEMENTS"

        out["evaluation"] = {
            "findings_count": len(item_details),
            "understatement_count": len(understatements),
            "understatements_flagged": understatements,
            "warnings": eval_warnings,
            "basic_precision": float(basic_precision),
            "projected_misstatement": float(total_projected),
            "incremental_allowance": float(inc_allowance),
            "upper_misstatement_limit": float(uml),
            "formatted_uml": fmt_money(uml),
            "conclusion": conclusion,
            "details": item_details,
        }
    return out


# ---------------- 5. ASC 330 Inventory (FIFO/WA LCNRV & LIFO LCM) ----------------

def calc_inventory(
    layers: List[Dict[str, Any]],
    units_sold: Any,
    method: str = "fifo",
    nrv_per_unit: Optional[Any] = None,
    replacement_cost: Optional[Any] = None,
    normal_profit_per_unit: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    ASC 330 Periodic Inventory Valuation (FIFO, LIFO, Weighted Average):
      - FIFO & Weighted Average: Lower of Cost or Net Realizable Value (LCNRV) per ASU 2015-11.
      - LIFO: Lower of Cost or Market (LCM) per ASC 330-10-35-1C, where Market = median(replacement_cost, NRV - normal_profit, NRV).
    Rejects negative units or negative unit costs.
    """
    if not layers:
        raise ValueError("At least one inventory layer is required")
    sold = D(units_sold)
    if sold < 0:
        raise ValueError("units_sold cannot be negative")

    norm_layers: List[tuple[Decimal, Decimal]] = []
    for idx, l in enumerate(layers, start=1):
        u = D(l["units"])
        c = D(l["unit_cost"])
        if u < 0:
            raise ValueError(f"Layer {idx} units cannot be negative (got {u})")
        if c < 0:
            raise ValueError(f"Layer {idx} unit_cost cannot be negative (got {c})")
        norm_layers.append((u, c))

    tot_units = sum((u for u, _ in norm_layers), Decimal("0"))
    tot_cost = r2(sum((u * c for u, c in norm_layers), Decimal("0")))
    if sold > tot_units:
        raise ValueError(f"units_sold ({sold}) exceeds total available units ({tot_units})")

    end_units = tot_units - sold
    m = method.lower().strip()
    if m == "fifo":
        rem_sold = sold
        cogs = Decimal("0")
        for u, c in norm_layers:
            take = min(u, rem_sold)
            cogs += take * c
            rem_sold -= take
            if rem_sold <= 0:
                break
        cogs = r2(cogs)
        end_inv = r2(tot_cost - cogs)
    elif m == "lifo":
        rem_sold = sold
        cogs = Decimal("0")
        for u, c in reversed(norm_layers):
            take = min(u, rem_sold)
            cogs += take * c
            rem_sold -= take
            if rem_sold <= 0:
                break
        cogs = r2(cogs)
        end_inv = r2(tot_cost - cogs)
    elif m in ("weighted_average", "wa", "average"):
        avg_cost = tot_cost / tot_units if tot_units > 0 else Decimal("0")
        cogs = r2(sold * avg_cost)
        end_inv = r2(tot_cost - cogs)
    else:
        raise ValueError("method must be fifo, lifo, or weighted_average")

    writedown = Decimal("0.00")
    nrv_total: Optional[Decimal] = None
    market_per_unit: Optional[Decimal] = None
    market_total: Optional[Decimal] = None
    valuation_basis = "Historical Cost (no NRV/LCM impairment test inputs supplied)"
    writedown_acct = "Loss on Inventory Write-Down (LCNRV)"

    if m == "lifo":
        if nrv_per_unit is not None or replacement_cost is not None or normal_profit_per_unit is not None:
            if nrv_per_unit is None or replacement_cost is None or normal_profit_per_unit is None:
                raise ValueError(
                    "Under ASC 330-10-35-1C (ASU 2015-11), LIFO inventory uses Lower of Cost or Market (LCM), not LCNRV. "
                    "Supply all three of replacement_cost, nrv_per_unit (ceiling), and normal_profit_per_unit (for floor = NRV - normal profit)."
                )
            ceiling = D(nrv_per_unit)
            rc = D(replacement_cost)
            npu = D(normal_profit_per_unit)
            if ceiling < 0 or rc < 0 or npu < 0:
                raise ValueError("nrv_per_unit, replacement_cost, and normal_profit_per_unit cannot be negative")
            floor = ceiling - npu
            # Designated market is replacement cost bounded by [floor, ceiling]
            market_per_unit = max(floor, min(rc, ceiling))
            nrv_total = r2(end_units * ceiling)
            market_total = r2(end_units * market_per_unit)
            valuation_basis = "LCM (ASC 330-10-35-1C for LIFO)"
            writedown_acct = "Loss on Inventory Write-Down (LCM)"
            if market_total < end_inv:
                writedown = r2(end_inv - market_total)
    else:
        if replacement_cost is not None or normal_profit_per_unit is not None:
            raise ValueError("replacement_cost / normal_profit_per_unit apply to LIFO LCM only; for FIFO/weighted_average supply nrv_per_unit for LCNRV.")
        if nrv_per_unit is not None:
            nrv_u = D(nrv_per_unit)
            if nrv_u < 0:
                raise ValueError("nrv_per_unit cannot be negative")
            nrv_total = r2(end_units * nrv_u)
            valuation_basis = "LCNRV (ASC 330-10-35-1B / ASU 2015-11)"
            if nrv_total < end_inv:
                writedown = r2(end_inv - nrv_total)

    je: List[Dict[str, Any]] = []
    if cogs > 0:
        je.extend([
            {"side": "DR", "account": "Cost of Goods Sold", "amount": float(cogs)},
            {"side": "CR", "account": "Inventory", "amount": float(cogs)},
        ])
    if writedown > 0:
        je.extend([
            {"side": "DR", "account": writedown_acct, "amount": float(writedown)},
            {"side": "CR", "account": "Inventory", "amount": float(writedown)},
        ])

    return {
        "standard": "ASC 330 (Inventory — Cost Flow, LCNRV & LIFO LCM)",
        "method": m,
        "valuation_basis": valuation_basis,
        "units_available": float(tot_units),
        "units_sold": float(sold),
        "ending_units": float(end_units),
        "cost_of_goods_available": float(tot_cost),
        "cogs": float(cogs),
        "ending_inventory_cost": float(end_inv),
        "ending_inventory_nrv": float(nrv_total) if nrv_total is not None else None,
        "lifo_market_per_unit": float(r2(market_per_unit)) if market_per_unit is not None else None,
        "ending_inventory_market": float(market_total) if market_total is not None else None,
        "lcnrv_writedown": float(writedown) if m != "lifo" else 0.0,
        "lcm_writedown": float(writedown) if m == "lifo" else 0.0,
        "inventory_writedown": float(writedown),
        "ending_inventory_carrying": float(r2(end_inv - writedown)),
        "formatted_cogs": fmt_money(cogs),
        "journal_entry": je,
        "je_check": check_journal_entry(je) if je else {"dr_total": 0.0, "cr_total": 0.0, "balanced": True, "difference": 0.0, "warnings": []},
        "scope_limitations": [
            "Periodic inventory cost flow (not perpetual moving-average or dollar-value LIFO pools).",
            "Under US GAAP (ASC 330), inventory write-downs establish a new cost basis and cannot be reversed in subsequent periods.",
        ],
    }


# ---------------- 6. Payroll & Employer Tax Accrual JE Calculator ----------------

def calc_payroll_je(
    gross_wages: Any,
    federal_withholding: Any = 0,
    state_withholding: Any = 0,
    other_deductions: Any = 0,
    ytd_wages_prior: Any = 0,
    suta_rate: Any = 0,
    suta_wage_base: Any = 8000,
    year: int = 2026,
) -> Dict[str, Any]:
    """
    Gross-to-Net Employee Payroll & Employer Payroll Tax Accrual Calculator:
      - Employee FICA: 6.2% OASDI up to 2025/2026 SS cap + 1.45% Medicare + 0.9% Additional Medicare withholding over $200,000 YTD (IRC § 3102(f)(1))
      - Employer Payroll Tax: 6.2% OASDI + 1.45% Medicare (NO employer match on 0.9% Additional Medicare) + 0.6% FUTA up to $7,000 + SUTA (defaults to 0% until supplied)
    Emits two balanced journal entries: employee payroll JE and employer payroll tax expense JE.
    """
    year = strict_int(year, "year")
    if year not in SS_WAGE_BASE:
        raise ValueError(f"Unsupported year={year}")
    gross = r2(D(gross_wages))
    if gross <= 0:
        raise ValueError("gross_wages must be > 0")
    fed_wh = max(Decimal("0.00"), r2(D(federal_withholding)))
    st_wh = max(Decimal("0.00"), r2(D(state_withholding)))
    oth_ded = max(Decimal("0.00"), r2(D(other_deductions)))
    ytd = max(Decimal("0.00"), r2(D(ytd_wages_prior)))
    suta_r = parse_rate(suta_rate, name="suta_rate")
    suta_cap = max(Decimal("0.00"), r2(D(suta_wage_base)))

    ss_cap = SS_WAGE_BASE[year]
    ss_taxable = min(gross, max(Decimal("0.00"), ss_cap - ytd))
    addl_med_taxable = max(Decimal("0.00"), min(gross, ytd + gross - EMPLOYER_ADDL_MEDICARE_WITHHOLDING_THRESHOLD))
    futa_taxable = min(gross, max(Decimal("0.00"), Decimal("7000.00") - ytd))
    suta_taxable = min(gross, max(Decimal("0.00"), suta_cap - ytd))

    ee_ss = r2(ss_taxable * Decimal("0.062"))
    ee_med = r2(gross * Decimal("0.0145"))
    ee_addl_med = r2(addl_med_taxable * Decimal("0.009"))
    ee_fica = r2(ee_ss + ee_med + ee_addl_med)
    net_pay = r2(gross - fed_wh - st_wh - ee_fica - oth_ded)
    if net_pay < 0:
        raise ValueError("Withholdings and deductions exceed gross_wages")

    er_ss = ee_ss
    er_med = ee_med
    er_futa = r2(futa_taxable * Decimal("0.006"))
    er_suta = r2(suta_taxable * suta_r)
    er_total = r2(er_ss + er_med + er_futa + er_suta)

    payroll_je: List[Dict[str, Any]] = [
        {"side": "DR", "account": "Salaries and Wages Expense", "amount": float(gross)},
    ]
    if fed_wh > 0:
        payroll_je.append({"side": "CR", "account": "Federal Income Tax Withholding Payable", "amount": float(fed_wh)})
    if st_wh > 0:
        payroll_je.append({"side": "CR", "account": "State Income Tax Withholding Payable", "amount": float(st_wh)})
    if ee_fica > 0:
        payroll_je.append({"side": "CR", "account": "FICA Taxes Payable (Employee)", "amount": float(ee_fica)})
    if oth_ded > 0:
        payroll_je.append({"side": "CR", "account": "Employee Benefits / Other Deductions Payable", "amount": float(oth_ded)})
    if net_pay > 0:
        payroll_je.append({"side": "CR", "account": "Cash / Accrued Payroll Payable", "amount": float(net_pay)})

    er_je: List[Dict[str, Any]] = [
        {"side": "DR", "account": "Payroll Tax Expense (Employer)", "amount": float(er_total)},
        {"side": "CR", "account": "FICA Taxes Payable (Employer)", "amount": float(r2(er_ss + er_med))},
    ]
    if er_futa > 0:
        er_je.append({"side": "CR", "account": "FUTA Tax Payable", "amount": float(er_futa)})
    if er_suta > 0:
        er_je.append({"side": "CR", "account": "SUTA Tax Payable", "amount": float(er_suta)})

    return {
        "standard": f"IRC §§ 3101/3102(f)/3111/3301 Payroll Accounting ({year})",
        "gross_wages": float(gross),
        "employee_ss": float(ee_ss),
        "employee_medicare": float(ee_med),
        "employee_additional_medicare_0_9pct": float(ee_addl_med),
        "employee_fica": float(ee_fica),
        "net_pay": float(net_pay),
        "formatted_net_pay": fmt_money(net_pay),
        "employer_fica": float(r2(er_ss + er_med)),
        "employer_futa": float(er_futa),
        "employer_suta": float(er_suta),
        "total_employer_payroll_tax": float(er_total),
        "total_employer_cost": float(r2(gross + er_total)),
        "payroll_journal_entry": payroll_je,
        "payroll_je_check": check_journal_entry(payroll_je),
        "employer_tax_journal_entry": er_je,
        "employer_tax_je_check": check_journal_entry(er_je),
        "scope_limitations": [
            "suta_rate defaults to 0% until an employer's state-specific SUTA rate and wage base are supplied.",
            "FUTA assumes full 5.4% state credit (0.6% net rate, non-credit-reduction state); excludes pre-tax § 125 cafeteria / 401(k) wage-base reductions and local payroll taxes.",
        ],
    }


EXTRA_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "calc_schedule_se",
        "description": "IRS Schedule SE Self-Employment Tax (12.4% OASDI up to 2025/2026 SS cap + 2.9% Medicare + 50% deduction; tests $400 floor on 92.35% net SE earnings) and Form 8959 0.9% Additional Medicare Tax.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "net_schedule_c_profit": {"type": "number"},
                "w2_ss_wages": {"type": "number", "default": 0},
                "w2_medicare_wages": {"type": "number"},
                "year": {"type": "integer", "default": 2026},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "irs_form_rounding": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, rounds Schedule SE and Form 8959 lines to whole dollars (ROUND_HALF_UP) matching IRS return preparation.",
                },
            },
            "required": ["net_schedule_c_profit"],
        },
    },
    {
        "name": "calc_cap_gains",
        "description": "IRS Qualified Dividends & Long-Term Capital Gain Tax Worksheet (0%/15%/20% stacking, 2025/2026) plus Form 8960 3.8% NIIT.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ordinary_taxable_income": {"type": "number"},
                "preferential_income": {"type": "number"},
                "year": {"type": "integer", "default": 2026},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "magi": {"type": "number"},
                "net_investment_income": {"type": "number"},
            },
            "required": ["ordinary_taxable_income", "preferential_income"],
        },
    },
    {
        "name": "calc_qbi_199a",
        "description": "IRC § 199A QBI Deduction with 2025 & 2026 OBBBA thresholds (including 2026 MFS $201,775 and optional $400 active QBI floor), W-2/UBIA limits, SSTB phaseout, and 20% taxable-income cap. Explicitly requires is_sstb above the § 199A threshold (returns NEEDS_FACTS if omitted).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "qbi": {"type": "number"},
                "taxable_income_before_qbi": {"type": "number"},
                "net_capital_gain": {"type": "number", "default": 0},
                "w2_wages": {"type": "number", "default": 0},
                "ubia": {"type": "number", "default": 0},
                "is_sstb": {
                    "type": "boolean",
                    "description": "Whether the trade or business is a Specified Service Trade or Business under IRC § 199A(d)(2). Required whenever taxable_income_before_qbi exceeds the § 199A threshold.",
                },
                "year": {"type": "integer", "default": 2026},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "active_material_participation": {"type": "boolean", "default": False},
            },
            "required": ["qbi", "taxable_income_before_qbi"],
        },
    },
    {
        "name": "calc_audit_sample",
        "description": "AICPA AU-C 530 Monetary Unit Sampling (MUS) sample size, exact interval, projected misstatement & Upper Misstatement Limit (UML). Flags understatements and rejects non-positive finding book values.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "book_value": {"type": "number"},
                "tolerable_misstatement": {"type": "number"},
                "confidence_level": {"type": "integer", "default": 95},
                "expected_misstatement": {"type": "number", "default": 0},
                "findings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"book_value": {"type": "number"}, "audit_value": {"type": "number"}},
                        "required": ["book_value", "audit_value"],
                    },
                },
            },
            "required": ["book_value", "tolerable_misstatement"],
        },
    },
    {
        "name": "calc_inventory",
        "description": "ASC 330 Periodic Inventory (FIFO/WA with LCNRV; LIFO with Lower of Cost or Market [LCM] requiring replacement_cost, nrv_per_unit, and normal_profit_per_unit).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"units": {"type": "number"}, "unit_cost": {"type": "number"}},
                        "required": ["units", "unit_cost"],
                    },
                },
                "units_sold": {"type": "number"},
                "method": {"type": "string", "enum": ["fifo", "lifo", "weighted_average"], "default": "fifo"},
                "nrv_per_unit": {"type": "number"},
                "replacement_cost": {"type": "number"},
                "normal_profit_per_unit": {"type": "number"},
            },
            "required": ["layers", "units_sold"],
        },
    },
    {
        "name": "calc_payroll_je",
        "description": "Gross-to-Net Employee Payroll (including 0.9% Additional Medicare withholding over $200,000 YTD) & Employer FICA/FUTA/SUTA Accrual Calculator with two balanced JEs. suta_rate defaults to 0 until supplied.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gross_wages": {"type": "number"},
                "federal_withholding": {"type": "number", "default": 0},
                "state_withholding": {"type": "number", "default": 0},
                "other_deductions": {"type": "number", "default": 0},
                "ytd_wages_prior": {"type": "number", "default": 0},
                "suta_rate": {"type": ["number", "string"], "default": 0},
                "suta_wage_base": {"type": "number", "default": 8000},
                "year": {"type": "integer", "default": 2026},
            },
            "required": ["gross_wages"],
        },
    },
]

EXTRA_OPS = {
    "schedule_se": lambda p: calc_schedule_se(**p),
    "cap_gains": lambda p: calc_cap_gains(**p),
    "qbi_199a": lambda p: calc_qbi_199a(**p),
    "audit_sample": lambda p: calc_audit_sample(**p),
    "inventory": lambda p: calc_inventory(**p),
    "payroll_je": lambda p: calc_payroll_je(**p),
}
