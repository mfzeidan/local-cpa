"""
LocalCPA Deterministic Federal Tax Planning, Basis & Penalty Engines.
- Pure Python stdlib + exact Decimal arithmetic (zero external dependencies)
- Strict NEEDS_FACTS refusal on statutory judgment boundaries (SSTB, reasonable comp floor, mortgage debt)
- Four practitioner-grade tools:
    1. calc_scorp_comp        (4-way coupled S-Corp salary vs. Sole Prop optimizer: FICA, QBI, >2% health Box 5, Solo 401(k))
    2. calc_scorp_basis       (IRS Form 7203 S-Corp Stock & Debt Basis ordering, debt restoration, pro-rata loss suspension, § 1.1367-1(g))
    3. calc_marginal_cliffs   (Year-End EMTR & statutory cliff scanner: OBBBA SALT torpedo, QBI, Senior, § 68, NIIT, Charity, ACA FPL, Backdoor Roth)
    4. calc_estimated_penalty (IRC § 6654 / Form 2210 daily simple-interest penalty & Dec 31 W-2/IRA withholding-cure planner)
"""
from __future__ import annotations

import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from .primitives import CENT, D, fmt_money, parse_rate, r2, strict_int, to_bool
from .calc_extra import (
    ADDL_MEDICARE_THRESHOLD,
    NIIT_THRESHOLD,
    QBI_THRESHOLDS,
    SS_WAGE_BASE,
    calc_cap_gains,
    calc_qbi_199a,
    calc_schedule_se,
)


def _calc1040_refs():
    from .calc import ORD_BRACKETS, STD_DED, calc_tax1040
    return ORD_BRACKETS, STD_DED, calc_tax1040

# ---------------- Verified 2025 & 2026 Statutory Constants ----------------

# IRS Notice 2024-80 (2025) & Notice 2025-67 (2026): Solo 401(k) / Defined Contribution Limits
SOLO_401K_LIMITS = {
    2025: {
        "elective_deferral": Decimal("23500"),
        "catchup_50_plus": Decimal("7500"),
        "catchup_60_63": Decimal("11250"),
        "sec_415c_cap": Decimal("70000"),
    },
    2026: {
        "elective_deferral": Decimal("24500"),
        "catchup_50_plus": Decimal("8000"),
        "catchup_60_63": Decimal("11250"),
        "sec_415c_cap": Decimal("72000"),
    },
}

# HHS Federal Poverty Level (48 contiguous states + DC) used for ACA PTC (prior-year FPL governs coverage year per IRC § 36B(d)(3)(B))
# 2024 FPL governs 2025 Marketplace; 2025 FPL governs 2026 Marketplace: $15,650 + $5,500*(n-1) => 400% = $62,600 (1) / $128,600 (4)
ACA_FPL_BASE = {
    2025: (Decimal("15060"), Decimal("5380")),
    2026: (Decimal("15650"), Decimal("5500")),
}

# IRC § 6621(a)(2) quarterly non-corporate underpayment interest rates (Rev. Rul. 2025/2026)
# Each entry: (start_date_inclusive, end_date_inclusive, annual_rate_decimal)
IRS_UNDERPAYMENT_RATE_PERIODS: Dict[int, List[Tuple[datetime.date, datetime.date, Decimal]]] = {
    2025: [
        (datetime.date(2025, 4, 16), datetime.date(2025, 6, 30), Decimal("0.07")),
        (datetime.date(2025, 7, 1), datetime.date(2025, 9, 30), Decimal("0.07")),
        (datetime.date(2025, 10, 1), datetime.date(2025, 12, 31), Decimal("0.07")),
        (datetime.date(2026, 1, 1), datetime.date(2026, 3, 31), Decimal("0.07")),
        (datetime.date(2026, 4, 1), datetime.date(2026, 4, 15), Decimal("0.06")),
    ],
    2026: [
        (datetime.date(2026, 4, 16), datetime.date(2026, 6, 30), Decimal("0.06")),
        (datetime.date(2026, 7, 1), datetime.date(2026, 9, 30), Decimal("0.07")),
        (datetime.date(2026, 10, 1), datetime.date(2026, 12, 31), Decimal("0.07")),
        (datetime.date(2027, 1, 1), datetime.date(2027, 3, 31), Decimal("0.08")),
        (datetime.date(2027, 4, 1), datetime.date(2027, 4, 15), Decimal("0.08")),
    ],
}

LOSS_BUCKET_KEYS = (
    "ordinary_loss",
    "section_179",
    "short_term_cap_loss",
    "long_term_cap_loss",
    "charitable_contributions",
    "other_deductions",
)


def _is_leap_year(yr: int) -> bool:
    return (yr % 4 == 0 and yr % 100 != 0) or (yr % 400 == 0)


def _parse_iso_date(raw: Any, name: str) -> datetime.date:
    s = str(raw or "").strip()
    try:
        return datetime.date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid {name} date '{s}': expected YYYY-MM-DD.") from exc


def _catchup_for_age(year: int, owner_age: int) -> Decimal:
    lim = SOLO_401K_LIMITS[year]
    if 60 <= owner_age <= 63:
        return lim["catchup_60_63"]
    if owner_age >= 50:
        return lim["catchup_50_plus"]
    return Decimal("0.00")


# ---------------- 1. 4-Way Coupled S-Corp Salary & Entity Optimizer ----------------

def _eval_scorp_salary(
    salary: Decimal,
    *,
    profit: Decimal,
    year: int,
    status: str,
    is_sstb: Optional[bool],
    other_taxable_income: Decimal,
    other_w2_ss: Decimal,
    other_w2_med: Decimal,
    health_premiums: Decimal,
    want_solo_401k: bool,
    owner_age: int,
    ubia: Decimal,
    other_employee_w2: Decimal,
    itemized_other: Decimal,
    salt_paid: Decimal,
    include_futa: bool,
) -> Dict[str, Any]:
    """Evaluate exact coupled S-Corp federal income + payroll + retirement outcome for cash W-2 salary W."""
    _, _, calc_tax1040 = _calc1040_refs()
    ss_cap = SS_WAGE_BASE[year]
    addl_thresh = ADDL_MEDICARE_THRESHOLD[status]

    # 1. Payroll taxes on cash W-2 salary W (note: >2% health insurance in Box 1 is FICA-exempt under IRS Notice 2008-1)
    #    Employer OASDI (IRC § 3111(a)): separate EIN employer pays full 6.2% up to ss_cap regardless of other_w2_ss.
    er_ss_taxable = min(salary, ss_cap)
    er_ss = r2(er_ss_taxable * Decimal("0.062"))
    er_med = r2(salary * Decimal("0.0145"))
    er_futa = r2(min(salary, Decimal("7000.00")) * Decimal("0.006")) if include_futa else Decimal("0.00")
    er_payroll_tax = r2(er_ss + er_med + er_futa)

    #    Employee OASDI (IRC § 6413(c)): excess withholding across employers is refunded on Form 1040.
    rem_ss = max(Decimal("0.00"), ss_cap - other_w2_ss)
    ee_ss_taxable = min(salary, rem_ss)
    ee_ss = r2(ee_ss_taxable * Decimal("0.062"))
    ee_med = er_med
    combined_med = other_w2_med + salary
    excess_med = max(Decimal("0.00"), combined_med - addl_thresh)
    ee_addl_med = r2(min(salary, excess_med) * Decimal("0.009"))
    ee_payroll_tax = r2(ee_ss + ee_med + ee_addl_med)
    total_payroll_tax = r2(er_payroll_tax + ee_payroll_tax)

    # 2. >2% Shareholder Health Insurance (IRC § 1372 / § 162(l)):
    #    Included in Box 1 W-2, excluded from Box 5 Medicare wages; § 162(l) deduction capped at Box 5 (= cash salary W).
    se_health_ded = min(health_premiums, salary)
    unallowed_health_excess = r2(max(Decimal("0.00"), health_premiums - salary))

    # 3. Solo 401(k) (IRC §§ 402(g), 404(a)(3), 415(c)):
    #    Employer profit sharing capped at 25% of W-2 cash salary W and (415(c) cap - base employee deferral),
    #    and cannot exceed remaining S-Corp profit after W + er_payroll_tax + health_premiums.
    emp_deferral = Decimal("0.00")
    er_ps = Decimal("0.00")
    if want_solo_401k:
        lim = SOLO_401K_LIMITS[year]
        base_def_cap = lim["elective_deferral"]
        catchup_cap = _catchup_for_age(year, owner_age)
        sec_415c = lim["sec_415c_cap"]
        base_def_used = min(salary, base_def_cap)
        catchup_used = min(max(Decimal("0.00"), salary - base_def_used), catchup_cap)
        emp_deferral = r2(base_def_used + catchup_used)

        avail_profit_for_ps = max(Decimal("0.00"), r2(profit - salary - er_payroll_tax - health_premiums))
        max_er_ps_by_comp = r2(salary * Decimal("0.25"))
        # IRC § 415(c)(1)(B): annual additions (base_def_used + er_ps) <= min(sec_415c, 100% of salary),
        # and total_401k (emp_deferral + er_ps) cannot exceed 100% of W-2 compensation (salary).
        max_er_ps_by_415c = max(Decimal("0.00"), r2(min(sec_415c, salary) - base_def_used))
        max_er_ps_by_total_comp = max(Decimal("0.00"), r2(salary - emp_deferral))
        er_ps = r2(min(max_er_ps_by_comp, max_er_ps_by_415c, max_er_ps_by_total_comp, avail_profit_for_ps))

    total_401k = r2(emp_deferral + er_ps)

    # 4. S-Corp K-1 Ordinary Business Income & QBI (IRC § 199A):
    #    Note: health_premiums were already deducted by S-Corp as officer compensation (so K-1 already reflects them;
    #    do NOT double-subtract se_health_ded from QBI).
    k1_income = r2(profit - salary - er_payroll_tax - health_premiums - er_ps)
    qbi = max(Decimal("0.00"), k1_income)

    # Box 1 W-2 taxable wages (after pre-tax elective deferral) + >2% health premiums
    w2_box1_taxable = r2(salary + health_premiums - emp_deferral)
    agi = r2(other_taxable_income + w2_box1_taxable + k1_income - se_health_ded)

    # Compute taxable income before QBI via calc_tax1040 (with qbi_deduction=0) to get exact SALT/itemized/standard
    pre_qbi_1040 = calc_tax1040(
        agi=agi,
        year=year,
        status=status,
        itemized_other=itemized_other,
        salt_paid=salt_paid,
        qbi_deduction=0,
        apply_irc_68=True,
    )
    ti_before_qbi = D(pre_qbi_1040["taxable_income"])

    # Per Rev. Proc. 2019-11 Method 1/2, W-2 wages for § 199A include Box 1 + elective deferrals = salary + health_premiums
    qbi_w2_wages = r2(other_employee_w2 + salary + health_premiums)
    qbi_res = calc_qbi_199a(
        qbi=qbi,
        taxable_income_before_qbi=ti_before_qbi,
        w2_wages=qbi_w2_wages,
        ubia=ubia,
        is_sstb=is_sstb,
        year=year,
        status=status,
    )
    if qbi_res.get("status") == "NEEDS_FACTS":
        return qbi_res
    qbi_ded = D(qbi_res["qbi_deduction"])

    final_1040 = calc_tax1040(
        agi=agi,
        year=year,
        status=status,
        itemized_other=itemized_other,
        salt_paid=salt_paid,
        qbi_deduction=qbi_ded,
        apply_irc_68=True,
    )
    fed_income_tax = D(final_1040["ordinary_income_tax"])
    total_fed_tax = r2(fed_income_tax + total_payroll_tax)

    return {
        "salary": float(salary),
        "k1_ordinary_income": float(k1_income),
        "employer_payroll_tax": float(er_payroll_tax),
        "employee_payroll_tax": float(ee_payroll_tax),
        "total_payroll_tax": float(total_payroll_tax),
        "health_insurance_deducted": float(se_health_ded),
        "health_insurance_box5_disallowed": float(unallowed_health_excess),
        "solo_401k_employee_deferral": float(emp_deferral),
        "solo_401k_employer_contribution": float(er_ps),
        "solo_401k_total": float(total_401k),
        "agi": float(agi),
        "qbi": float(qbi),
        "qbi_w2_wages_used": float(qbi_w2_wages),
        "qbi_deduction": float(qbi_ded),
        "qbi_regime": qbi_res.get("regime"),
        "taxable_income": float(D(final_1040["taxable_income"])),
        "federal_income_tax": float(fed_income_tax),
        "total_federal_tax": float(total_fed_tax),
        "formatted_total_federal_tax": fmt_money(total_fed_tax),
        "after_tax_wealth_proxy": float(r2(other_taxable_income + profit - health_premiums - total_fed_tax)),
    }


def _eval_sole_prop_baseline(
    *,
    profit: Decimal,
    year: int,
    status: str,
    is_sstb: Optional[bool],
    other_taxable_income: Decimal,
    other_w2_ss: Decimal,
    other_w2_med: Decimal,
    health_premiums: Decimal,
    want_solo_401k: bool,
    owner_age: int,
    ubia: Decimal,
    other_employee_w2: Decimal,
    itemized_other: Decimal,
    salt_paid: Decimal,
) -> Dict[str, Any]:
    """Evaluate exact Sole Proprietorship (Schedule C) federal tax + SE tax + Solo 401(k) baseline."""
    _, _, calc_tax1040 = _calc1040_refs()
    se = calc_schedule_se(
        net_schedule_c_profit=profit,
        w2_ss_wages=other_w2_ss,
        w2_medicare_wages=other_w2_med,
        year=year,
        status=status,
    )
    se_tax = D(se["total_se_tax"])
    half_se = D(se["deductible_half_se_tax"])
    addl_med = D(se["additional_medicare_tax_8959"])
    total_se_and_med = r2(se_tax + addl_med)

    net_earned = max(Decimal("0.00"), r2(profit - half_se))

    # Sole Prop Solo 401(k): employer contribution = 20% of (profit - 1/2 SE tax) per IRC § 401(c)(2)
    emp_deferral = Decimal("0.00")
    er_ps = Decimal("0.00")
    if want_solo_401k and net_earned > Decimal("0.00"):
        lim = SOLO_401K_LIMITS[year]
        base_def_cap = lim["elective_deferral"]
        catchup_cap = _catchup_for_age(year, owner_age)
        sec_415c = lim["sec_415c_cap"]
        base_def_used = min(net_earned, base_def_cap)
        er_ps = min(r2(net_earned * Decimal("0.20")), max(Decimal("0.00"), r2(sec_415c - base_def_used)))
        # Ensure base_def + er_ps <= net_earned
        if base_def_used + er_ps > net_earned:
            er_ps = max(Decimal("0.00"), r2(net_earned - base_def_used))
        rem_for_catchup = max(Decimal("0.00"), r2(net_earned - base_def_used - er_ps))
        catchup_used = min(rem_for_catchup, catchup_cap)
        emp_deferral = r2(base_def_used + catchup_used)

    total_401k = r2(emp_deferral + er_ps)

    # § 162(l) self-employed health insurance capped at net profit - 1/2 SE - retirement contributions
    health_cap = max(Decimal("0.00"), r2(net_earned - total_401k))
    se_health_ded = min(health_premiums, health_cap)

    # Per Form 8995 instructions, Sole Prop QBI is reduced by 1/2 SE tax, SE health insurance, and SE retirement
    qbi = max(Decimal("0.00"), r2(profit - half_se - se_health_ded - total_401k))
    agi = r2(other_taxable_income + profit - half_se - se_health_ded - total_401k)

    pre_qbi_1040 = calc_tax1040(
        agi=agi,
        year=year,
        status=status,
        itemized_other=itemized_other,
        salt_paid=salt_paid,
        qbi_deduction=0,
        apply_irc_68=True,
    )
    ti_before_qbi = D(pre_qbi_1040["taxable_income"])

    qbi_res = calc_qbi_199a(
        qbi=qbi,
        taxable_income_before_qbi=ti_before_qbi,
        w2_wages=other_employee_w2,
        ubia=ubia,
        is_sstb=is_sstb,
        year=year,
        status=status,
    )
    if qbi_res.get("status") == "NEEDS_FACTS":
        return qbi_res
    qbi_ded = D(qbi_res["qbi_deduction"])

    final_1040 = calc_tax1040(
        agi=agi,
        year=year,
        status=status,
        itemized_other=itemized_other,
        salt_paid=salt_paid,
        qbi_deduction=qbi_ded,
        apply_irc_68=True,
    )
    fed_income_tax = D(final_1040["ordinary_income_tax"])
    total_fed_tax = r2(fed_income_tax + total_se_and_med)

    return {
        "entity": "sole_prop_schedule_c",
        "net_profit": float(profit),
        "se_tax_plus_addl_medicare": float(total_se_and_med),
        "deductible_half_se_tax": float(half_se),
        "health_insurance_deducted": float(se_health_ded),
        "solo_401k_employee_deferral": float(emp_deferral),
        "solo_401k_employer_contribution": float(er_ps),
        "solo_401k_total": float(total_401k),
        "agi": float(agi),
        "qbi": float(qbi),
        "qbi_deduction": float(qbi_ded),
        "taxable_income": float(D(final_1040["taxable_income"])),
        "federal_income_tax": float(fed_income_tax),
        "total_federal_tax": float(total_fed_tax),
        "formatted_total_federal_tax": fmt_money(total_fed_tax),
    }


def calc_scorp_comp(
    net_business_profit_before_salary: Any,
    year: int = 2026,
    status: str = "single",
    reasonable_comp_floor: Optional[Any] = None,
    candidate_salary: Optional[Any] = None,
    is_sstb: Optional[Any] = None,
    other_taxable_income: Any = 0,
    other_w2_ss_wages: Any = 0,
    other_w2_medicare_wages: Optional[Any] = None,
    health_insurance_premiums: Any = 0,
    want_solo_401k: Any = False,
    owner_age: int = 40,
    ubia: Any = 0,
    other_employee_w2_wages: Any = 0,
    itemized_other: Any = 0,
    salt_paid: Any = 0,
    scorp_compliance_cost: Any = 2500,
    income_stability: Optional[str] = None,
    include_futa: Any = True,
) -> Dict[str, Any]:
    """
    4-Way Coupled S-Corp Salary & Entity Optimizer (IRC §§ 199A, 3101/3111, 1372/162(l), 404(a)(3)/415(c)).
    Jointly evaluates:
      1. Payroll tax (OASDI cap $176.1k/$184.5k + Medicare + 0.9% Addl Medicare + FUTA)
      2. IRC § 199A QBI deduction (2/7 W-2 wage sweet spot above $201.75k/$403.5k; SSTB phaseout)
      3. >2% Shareholder health insurance deduction (IRC § 162(l) capped at W-2 Box 5 Medicare wages)
      4. Solo 401(k) capacity (25% employer cap up to $70k/$72k § 415(c) limit + age 50+/60-63 catch-up)
    Compares against an exact Sole Proprietorship (Schedule C) baseline and enforces NEEDS_FACTS on
    missing `reasonable_comp_floor` (when optimizing) and `is_sstb` (above the § 199A threshold).
    """
    year = strict_int(year, "year")
    st = status.lower().strip()
    ORD_BRACKETS, STD_DED, _ = _calc1040_refs()
    if year not in SOLO_401K_LIMITS or st not in ORD_BRACKETS[year]:
        raise ValueError(f"Unsupported year={year} / status={status}")

    profit = r2(D(net_business_profit_before_salary))
    if profit <= Decimal("0.00"):
        raise ValueError("net_business_profit_before_salary must be > 0")

    other_inc = r2(D(other_taxable_income))
    other_ss = max(Decimal("0.00"), r2(D(other_w2_ss_wages)))
    other_med = other_ss if other_w2_medicare_wages is None else max(Decimal("0.00"), r2(D(other_w2_medicare_wages)))
    health = max(Decimal("0.00"), r2(D(health_insurance_premiums)))
    want_401k = to_bool(want_solo_401k)
    age = strict_int(owner_age, "owner_age")
    if age < 18 or age > 100:
        raise ValueError("owner_age must be between 18 and 100")
    ubia_d = max(Decimal("0.00"), r2(D(ubia)))
    other_emp_w2 = max(Decimal("0.00"), r2(D(other_employee_w2_wages)))
    item_oth = max(Decimal("0.00"), r2(D(itemized_other)))
    salt = max(Decimal("0.00"), r2(D(salt_paid)))
    comp_cost = max(Decimal("0.00"), r2(D(scorp_compliance_cost)))
    inc_futa = to_bool(include_futa)
    sstb: Optional[bool] = None if is_sstb is None else to_bool(is_sstb)

    scope_limitations = [
        "Federal income + FICA/SECA + Solo 401(k) + QBI analysis only; excludes state S-Corp franchise/entity taxes (e.g., CA $800 + 1.5%, NYC/DC non-recognition), PTET workarounds, and SUTA.",
        "Reasonable compensation is a facts-and-circumstances IRS standard (Watson v. Commissioner, 668 F.3d 1008); document role, hours, and market replacement cost annually.",
    ]

    # Strict NEEDS_FACTS #1: Must have either reasonable_comp_floor (for optimization) or candidate_salary (for point evaluation)
    if reasonable_comp_floor is None and candidate_salary is None:
        return {
            "status": "NEEDS_FACTS",
            "missing_facts": ["reasonable_comp_floor"],
            "standard": f"IRC §§ 199A / 3121(a) / Watson v. Commissioner ({year}, {st.upper()})",
            "error": (
                "NEEDS_FACTS: Supply `reasonable_comp_floor` (the lowest defensible market replacement salary for "
                "the owner's services) before optimizing S-Corp compensation, OR pass `candidate_salary` to evaluate "
                "a specific salary. LocalCPA will not invent an arbitrary below-market W-2 salary."
            ),
            "scope_limitations": scope_limitations,
        }

    # Strict NEEDS_FACTS #2: Above § 199A threshold requires explicit is_sstb
    qbi_thresh, _ = QBI_THRESHOLDS[year][st]
    approx_ti = max(Decimal("0.00"), other_inc + profit - STD_DED[year][st])
    if approx_ti > qbi_thresh and sstb is None:
        return {
            "status": "NEEDS_FACTS",
            "missing_facts": ["is_sstb"],
            "standard": f"IRC § 199A(d) S-Corp Compensation Optimizer ({year}, {st.upper()})",
            "qbi_threshold": float(qbi_thresh),
            "error": (
                f"NEEDS_FACTS: Household taxable income (~{fmt_money(approx_ti)}) exceeds the {year} IRC § 199A "
                f"threshold ({fmt_money(qbi_thresh)}). Explicitly pass is_sstb=true or is_sstb=false because "
                "the optimal S-Corp salary diverges sharply between non-SSTB (2/7 W-2 rule) and SSTB businesses."
            ),
            "scope_limitations": scope_limitations,
        }

    sole_prop = _eval_sole_prop_baseline(
        profit=profit,
        year=year,
        status=status,
        is_sstb=sstb,
        other_taxable_income=other_inc,
        other_w2_ss=other_ss,
        other_w2_med=other_med,
        health_premiums=health,
        want_solo_401k=want_401k,
        owner_age=age,
        ubia=ubia_d,
        other_employee_w2=other_emp_w2,
        itemized_other=item_oth,
        salt_paid=salt,
    )
    if sole_prop.get("status") == "NEEDS_FACTS":
        return sole_prop

    # Max feasible cash salary where profit - W - er_payroll_tax - health >= 0
    # Upper bound conservatively solved iteratively
    def _max_feasible_salary() -> Decimal:
        avail = max(Decimal("0.00"), profit - health)
        if avail <= Decimal("0.00"):
            return Decimal("0.00")
        lo, hi = Decimal("0.00"), avail
        ss_cap = SS_WAGE_BASE[year]
        for _ in range(30):
            mid = r2((lo + hi) / Decimal("2"))
            er_t = r2(min(mid, ss_cap) * Decimal("0.062") + mid * Decimal("0.0145"))
            if inc_futa:
                er_t = r2(er_t + min(mid, Decimal("7000.00")) * Decimal("0.006"))
            if mid + er_t <= avail:
                lo = mid
            else:
                hi = mid
        return lo

    max_sal = _max_feasible_salary()

    cand_eval: Optional[Dict[str, Any]] = None
    if candidate_salary is not None:
        cs = r2(D(candidate_salary))
        if cs < Decimal("0.00"):
            raise ValueError("candidate_salary cannot be negative")
        if cs > max_sal:
            raise ValueError(
                f"candidate_salary ({fmt_money(cs)}) plus employer payroll tax and health premiums exceeds available profit ({fmt_money(profit)})."
            )
        cand_eval = _eval_scorp_salary(
            cs,
            profit=profit,
            year=year,
            status=status,
            is_sstb=sstb,
            other_taxable_income=other_inc,
            other_w2_ss=other_ss,
            other_w2_med=other_med,
            health_premiums=health,
            want_solo_401k=want_401k,
            owner_age=age,
            ubia=ubia_d,
            other_employee_w2=other_emp_w2,
            itemized_other=item_oth,
            salt_paid=salt,
            include_futa=inc_futa,
        )
        if cand_eval.get("status") == "NEEDS_FACTS":
            return cand_eval

    floor_sal: Optional[Decimal] = None
    optimal_eval: Optional[Dict[str, Any]] = None
    comparison_points: List[Dict[str, Any]] = []

    if reasonable_comp_floor is not None:
        floor_sal = r2(D(reasonable_comp_floor))
        if floor_sal < Decimal("0.00"):
            raise ValueError("reasonable_comp_floor cannot be negative")
        if floor_sal > max_sal:
            raise ValueError(
                f"reasonable_comp_floor ({fmt_money(floor_sal)}) plus employer payroll taxes and health premiums "
                f"exceeds net_business_profit_before_salary ({fmt_money(profit)}). S-Corp cannot pay a higher "
                f"reasonable salary than the business earns (max feasible cash salary: {fmt_money(max_sal)})."
            )

        # Build exact analytical critical points + fine grid between floor_sal and max_sal
        lim = SOLO_401K_LIMITS[year]
        plan_fill_sal = r2((lim["sec_415c_cap"] - lim["elective_deferral"]) / Decimal("0.25"))  # $190k for 2026
        rem_ss_sal = max(Decimal("0.00"), SS_WAGE_BASE[year] - other_ss)
        # Exact 2/7 rule (both textbook 2/7 * P and payroll-tax-adjusted ~0.2796 * P)
        qbi_2_7_raw = r2((profit * Decimal("2")) / Decimal("7"))
        qbi_2_7_adj = r2((profit * Decimal("0.20")) / Decimal("0.7153"))  # 0.70 + 0.20*0.0765

        raw_points = {
            floor_sal,
            max_sal,
            health,
            rem_ss_sal,
            plan_fill_sal,
            qbi_2_7_raw,
            qbi_2_7_adj,
        }
        if cand_eval is not None:
            raw_points.add(D(cand_eval["salary"]))

        # Add $2,500 step sweep, scaled so total sweep steps are hard-capped at <= 200 on large profits
        max_sweep_steps = 200
        min_step = Decimal("2500.00")
        span = max_sal - floor_sal
        if span > min_step * Decimal(max_sweep_steps):
            step = r2(span / Decimal(max_sweep_steps))
        else:
            step = min_step
        cur = floor_sal
        steps_taken = 0
        while cur <= max_sal and steps_taken < max_sweep_steps:
            raw_points.add(cur)
            cur = r2(cur + step)
            steps_taken += 1

        valid_points = sorted(p for p in raw_points if floor_sal <= p <= max_sal)
        evals: List[Dict[str, Any]] = []
        for p in valid_points:
            ev = _eval_scorp_salary(
                p,
                profit=profit,
                year=year,
                status=status,
                is_sstb=sstb,
                other_taxable_income=other_inc,
                other_w2_ss=other_ss,
                other_w2_med=other_med,
                health_premiums=health,
                want_solo_401k=want_401k,
                owner_age=age,
                ubia=ubia_d,
                other_employee_w2=other_emp_w2,
                itemized_other=item_oth,
                salt_paid=salt,
                include_futa=inc_futa,
            )
            if ev.get("status") == "NEEDS_FACTS":
                return ev
            evals.append(ev)

        # Primary optimum: lowest total federal tax (tie-breaker: higher 401(k) sheltered, then lower salary)
        optimal_eval = min(
            evals,
            key=lambda e: (D(e["total_federal_tax"]), -D(e["solo_401k_total"]), D(e["salary"])),
        )

        # Key named comparison points for CPA review table
        named_targets = sorted({
            floor_sal,
            D(optimal_eval["salary"]),
            *(
                [p for p in (health, qbi_2_7_raw, rem_ss_sal, plan_fill_sal) if floor_sal <= p <= max_sal]
            ),
        })
        by_sal = {D(e["salary"]): e for e in evals}
        for t in named_targets:
            if t in by_sal:
                comparison_points.append(by_sal[t])

    featured = optimal_eval if optimal_eval is not None else cand_eval
    assert featured is not None

    sp_tax = D(sole_prop["total_federal_tax"])
    sc_tax = D(featured["total_federal_tax"])
    gross_savings = r2(sp_tax - sc_tax)
    net_savings = r2(gross_savings - comp_cost)

    warnings: List[str] = []
    if featured["health_insurance_box5_disallowed"] > 0:
        warnings.append(
            f"BOX 5 HEALTH INSURANCE TRAP: Cash W-2 salary ({fmt_money(D(featured['salary']))}) is below >2% "
            f"shareholder health insurance premiums ({fmt_money(health)}), causing "
            f"{fmt_money(D(featured['health_insurance_box5_disallowed']))} of premiums to be taxed in Box 1 with "
            "NO offsetting IRC § 162(l) deduction."
        )
    if candidate_salary is not None and reasonable_comp_floor is None and D(candidate_salary) < r2(profit * Decimal("0.30")):
        warnings.append(
            "Reasonable compensation floor was not supplied and candidate_salary is under 30% of business profit. "
            "Document market replacement wages to mitigate IRS reclassification risk (Watson v. Commissioner)."
        )
    if want_401k:
        lim = SOLO_401K_LIMITS[year]
        plan_fill_sal = r2((lim["sec_415c_cap"] - lim["elective_deferral"]) / Decimal("0.25"))
        if D(featured["salary"]) < plan_fill_sal and max_sal >= plan_fill_sal:
            warnings.append(
                f"Solo 401(k) ceiling note: Filling the full {year} IRC § 415(c) limit ({fmt_money(lim['sec_415c_cap'])}) "
                f"requires {fmt_money(plan_fill_sal)} W-2 salary (25% employer cap). Compare extra Medicare tax vs. "
                "tax-deferred retirement capacity in `comparison_points`."
            )

    qualitative_guardrails: List[str] = []
    stab = (income_stability or "").lower().strip()
    if stab in ("single_customer", "uncertain", "volatile"):
        qualitative_guardrails.append(
            "HIGH CAUTION (Income Concentration / Volatility): Do NOT elect S-Corp status solely from a single "
            "strong year or single-customer contract. If the contract does not renew, payroll/1120-S compliance "
            "overhead and unwinding costs persist at $0 profit."
        )
    if net_savings <= Decimal("0.00"):
        qualitative_guardrails.append(
            f"S-Corp election does NOT pay for itself after {fmt_money(comp_cost)} estimated annual compliance "
            f"costs (net impact: {fmt_money(net_savings)}). Staying a Sole Prop / Schedule C is financially superior."
        )
    qualitative_guardrails.append(
        "What fact would change this? (1) Single-customer concentration or uncertain forward-year income, "
        "(2) State S-Corp franchise/entity taxes (e.g., CA $800 min + 1.5%, NYC non-recognition), "
        "(3) Multi-shareholder or investor equity plans (S-Corp requires single class of stock / ≤100 eligible shareholders)."
    )

    out: Dict[str, Any] = {
        "standard": f"S-Corp 4-Way Compensation & Entity Optimizer — IRC §§ 199A, 3101/3111, 1372/162(l), 404/415 ({year}, {st.upper()})",
        "year": year,
        "status": st,
        "net_business_profit_before_salary": float(profit),
        "is_sstb": sstb,
        "reasonable_comp_floor": float(floor_sal) if floor_sal is not None else None,
        "max_feasible_cash_salary": float(max_sal),
        "sole_prop_baseline": sole_prop,
        "optimal_scorp": optimal_eval,
        "candidate_scorp": cand_eval,
        "recommended_salary": float(D(featured["salary"])),
        "gross_federal_tax_savings_vs_sole_prop": float(gross_savings),
        "scorp_compliance_cost_assumed": float(comp_cost),
        "net_annual_savings_after_compliance": float(net_savings),
        "formatted_net_savings": fmt_money(net_savings),
        "scorp_financially_justified": bool(net_savings > Decimal("0.00") and stab not in ("single_customer", "uncertain")),
        "comparison_points": comparison_points,
        "warnings": warnings,
        "qualitative_guardrails": qualitative_guardrails,
        "scope_limitations": scope_limitations,
    }
    return out


# ---------------- 2. IRS Form 7203 S-Corp Stock & Debt Basis Engine ----------------

def _normalize_loss_buckets(raw: Any) -> Dict[str, Decimal]:
    out = {k: Decimal("0.00") for k in LOSS_BUCKET_KEYS}
    if raw is None:
        return out
    if isinstance(raw, (int, float, Decimal, str)):
        amt = r2(D(raw))
        if amt < Decimal("0.00"):
            raise ValueError("Loss amounts must be non-negative (express losses as positive numbers).")
        out["ordinary_loss"] = amt
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            key = str(k).strip().lower()
            if key not in out:
                raise ValueError(f"Unknown loss category '{k}'. Allowed: {list(LOSS_BUCKET_KEYS)}")
            amt = r2(D(v))
            if amt < Decimal("0.00"):
                raise ValueError(f"Loss category '{key}' cannot be negative (got {amt}).")
            out[key] = amt
        return out
    raise ValueError("Losses must be a non-negative number or dict of Form 7203 loss categories.")


def _run_basis_waterfall(
    *,
    beg_stock: Decimal,
    capital_contributions: Decimal,
    total_income: Decimal,
    distributions: Decimal,
    nondeductible_expenses: Decimal,
    curr_losses: Dict[str, Decimal],
    prior_losses: Dict[str, Decimal],
    beg_debt_basis: Decimal,
    debt_face_value: Decimal,
    new_direct_loans: Decimal,
    loan_repayments: Decimal,
    is_formal_note: bool,
    elect_1367_1g: bool,
) -> Dict[str, Any]:
    """Run exact Form 7203 stock & debt basis ordering under IRC §§ 1366/1367/1368."""
    curr_loss_total = r2(sum(curr_losses.values(), Decimal("0.00")))
    prior_loss_total = r2(sum(prior_losses.values(), Decimal("0.00")))

    # Step 0: Debt basis restoration (Treas. Reg. § 1.1367-2(c)(1))
    # Net increase uses CURRENT YEAR items only (excludes prior-year suspended carryforwards).
    prior_debt_reduction = max(Decimal("0.00"), r2(debt_face_value - beg_debt_basis))
    net_increase = max(
        Decimal("0.00"),
        r2(total_income - distributions - nondeductible_expenses - curr_loss_total),
    )
    debt_restored = min(net_increase, prior_debt_reduction)

    # Stock basis before distributions: beg + contributions + (income - debt_restored)
    stock_income_increase = r2(total_income - debt_restored)
    stock_after_income = r2(beg_stock + capital_contributions + stock_income_increase)

    # Debt basis after restoration and new direct loans, BEFORE repayments
    debt_face_with_new = r2(debt_face_value + new_direct_loans)
    debt_basis_pre_repay = r2(beg_debt_basis + debt_restored + new_direct_loans)

    # Loan repayment gain (Rev. Rul. 64-162 / 68-537; Treas. Reg. § 1.1367-2(d)(1))
    if loan_repayments > debt_face_with_new:
        raise ValueError(
            f"loan_repayments ({fmt_money(loan_repayments)}) exceed total shareholder loan balance ({fmt_money(debt_face_with_new)})."
        )
    loan_repayment_gain = Decimal("0.00")
    loan_repayment_basis_used = Decimal("0.00")
    if loan_repayments > Decimal("0.00") and debt_face_with_new > Decimal("0.00"):
        basis_ratio = debt_basis_pre_repay / debt_face_with_new
        loan_repayment_basis_used = r2(loan_repayments * basis_ratio)
        loan_repayment_gain = r2(loan_repayments - loan_repayment_basis_used)

    debt_face_after_repay = r2(debt_face_with_new - loan_repayments)
    debt_basis_avail = max(Decimal("0.00"), r2(debt_basis_pre_repay - loan_repayment_basis_used))

    # Step 2: Nondividend Distributions (IRC § 1367(a)(2)(A) & § 1368(b)) — NEVER reduce debt basis!
    tax_free_dist = min(distributions, stock_after_income)
    taxable_cap_gain_dist = max(Decimal("0.00"), r2(distributions - stock_after_income))
    stock_after_dist = r2(stock_after_income - tax_free_dist)

    # Combine current + prior suspended losses by character
    combined_losses = {
        k: r2(curr_losses[k] + prior_losses[k])
        for k in LOSS_BUCKET_KEYS
    }
    total_combined_losses = r2(sum(combined_losses.values(), Decimal("0.00")))

    # Step 3 & Step 4 ordering depends on Treas. Reg. § 1.1367-1(g) election
    stock_rem = stock_after_dist
    debt_rem = debt_basis_avail
    nonded_absorbed_stock = Decimal("0.00")
    nonded_absorbed_debt = Decimal("0.00")
    nonded_carryover_1367_1g = Decimal("0.00")

    def _apply_nondeductible() -> None:
        nonlocal stock_rem, debt_rem, nonded_absorbed_stock, nonded_absorbed_debt, nonded_carryover_1367_1g
        rem_nd = nondeductible_expenses
        from_s = min(rem_nd, stock_rem)
        stock_rem = r2(stock_rem - from_s)
        rem_nd = r2(rem_nd - from_s)
        nonded_absorbed_stock = from_s
        from_d = min(rem_nd, debt_rem)
        debt_rem = r2(debt_rem - from_d)
        rem_nd = r2(rem_nd - from_d)
        nonded_absorbed_debt = from_d
        if elect_1367_1g:
            nonded_carryover_1367_1g = rem_nd

    def _apply_losses() -> Tuple[Dict[str, Decimal], Dict[str, Decimal], Decimal, Decimal]:
        nonlocal stock_rem, debt_rem
        total_avail = r2(stock_rem + debt_rem)
        allowed: Dict[str, Decimal] = {}
        suspended: Dict[str, Decimal] = {}

        if total_combined_losses == Decimal("0.00"):
            return (
                {k: Decimal("0.00") for k in LOSS_BUCKET_KEYS},
                {k: Decimal("0.00") for k in LOSS_BUCKET_KEYS},
                Decimal("0.00"),
                Decimal("0.00"),
            )

        if total_combined_losses <= total_avail:
            allowed = dict(combined_losses)
            suspended = {k: Decimal("0.00") for k in LOSS_BUCKET_KEYS}
            loss_from_stock = min(total_combined_losses, stock_rem)
            stock_rem = r2(stock_rem - loss_from_stock)
            loss_from_debt = r2(total_combined_losses - loss_from_stock)
            debt_rem = r2(debt_rem - loss_from_debt)
            return allowed, suspended, loss_from_stock, loss_from_debt

        # Pro-rata allocation across loss buckets so sum(allowed) == total_avail exactly
        nonzero_keys = [k for k in LOSS_BUCKET_KEYS if combined_losses[k] > Decimal("0.00")]
        running_allowed = Decimal("0.00")
        largest_k = max(nonzero_keys, key=lambda k: combined_losses[k])
        for k in LOSS_BUCKET_KEYS:
            amt = combined_losses[k]
            if amt == Decimal("0.00"):
                allowed[k] = Decimal("0.00")
            else:
                share = r2(total_avail * (amt / total_combined_losses))
                allowed[k] = share
                running_allowed += share
        # Exact penny tie-out on largest loss bucket
        penny_diff = r2(total_avail - running_allowed)
        if penny_diff != Decimal("0.00"):
            allowed[largest_k] = r2(allowed[largest_k] + penny_diff)
        for k in LOSS_BUCKET_KEYS:
            suspended[k] = r2(combined_losses[k] - allowed[k])

        loss_from_stock = stock_rem
        loss_from_debt = debt_rem
        stock_rem = Decimal("0.00")
        debt_rem = Decimal("0.00")
        return allowed, suspended, loss_from_stock, loss_from_debt

    if elect_1367_1g:
        allowed_losses, suspended_losses, loss_from_stock, loss_from_debt = _apply_losses()
        _apply_nondeductible()
    else:
        _apply_nondeductible()
        allowed_losses, suspended_losses, loss_from_stock, loss_from_debt = _apply_losses()

    total_allowed_losses = r2(sum(allowed_losses.values(), Decimal("0.00")))
    total_suspended_losses = r2(sum(suspended_losses.values(), Decimal("0.00")))

    return {
        "debt_basis_restored": debt_restored,
        "stock_basis_after_income": stock_after_income,
        "tax_free_distributions": tax_free_dist,
        "taxable_capital_gain_distributions": taxable_cap_gain_dist,
        "stock_basis_after_distributions": stock_after_dist,
        "nondeductible_absorbed_stock": nonded_absorbed_stock,
        "nondeductible_absorbed_debt": nonded_absorbed_debt,
        "nondeductible_carryover_1367_1g": nonded_carryover_1367_1g,
        "loss_absorbed_by_stock_basis": loss_from_stock,
        "loss_absorbed_by_debt_basis": loss_from_debt,
        "total_losses_claimed": total_combined_losses,
        "total_allowed_losses": total_allowed_losses,
        "total_suspended_losses": total_suspended_losses,
        "allowed_losses_by_category": {k: float(v) for k, v in allowed_losses.items() if v > 0},
        "suspended_losses_by_category": {k: float(v) for k, v in suspended_losses.items() if v > 0},
        "ending_stock_basis": stock_rem,
        "ending_debt_basis": debt_rem,
        "ending_debt_face_value": debt_face_after_repay,
        "loan_repayment_gain": loan_repayment_gain,
        "loan_repayment_gain_character": (
            "capital_gain" if (loan_repayment_gain > 0 and is_formal_note)
            else ("ordinary_income" if loan_repayment_gain > 0 else "none")
        ),
    }


def calc_scorp_basis(
    beginning_stock_basis: Any,
    capital_contributions: Any = 0,
    income_items: Any = 0,
    distributions: Any = 0,
    nondeductible_expenses: Any = 0,
    current_year_losses: Any = 0,
    prior_suspended_losses: Any = 0,
    beginning_debt_basis: Any = 0,
    debt_face_value: Optional[Any] = None,
    new_direct_shareholder_loans: Any = 0,
    loan_repayments: Any = 0,
    is_formal_note: Any = True,
    bank_guaranteed_loans: Any = 0,
    elect_1367_1g: Any = False,
) -> Dict[str, Any]:
    """
    IRS Form 7203 S-Corporation Shareholder Stock and Debt Basis Engine (IRC §§ 1366, 1367, 1368).
    Enforces:
      - Strict IRC § 1367 ordering: Income -> Distributions (never reduce debt basis) -> Nondeductible -> Losses
        (or Losses before Nondeductible when Treas. Reg. § 1.1367-1(g) election is enabled)
      - Debt basis restoration FIRST from current-year net increase (Treas. Reg. § 1.1367-2(c)(1))
      - Reduced-basis loan repayment gain & capital vs. ordinary character (formal note vs. open account)
      - Strict EXCLUSION of shareholder-guaranteed third-party bank loans (Harris v. U.S. / IRC § 1366(d)(1)(B))
      - Exact pro-rata loss allocation across Form 7203 Part III loss categories
    """
    beg_s = r2(D(beginning_stock_basis))
    if beg_s < Decimal("0.00"):
        raise ValueError("beginning_stock_basis cannot be negative (stock basis cannot drop below $0.00).")
    contrib = max(Decimal("0.00"), r2(D(capital_contributions)))
    inc = r2(D(income_items))
    if inc < Decimal("0.00"):
        raise ValueError("income_items must be >= 0 (pass losses via current_year_losses).")
    dist = max(Decimal("0.00"), r2(D(distributions)))
    nonded = max(Decimal("0.00"), r2(D(nondeductible_expenses)))
    curr_l = _normalize_loss_buckets(current_year_losses)
    prior_l = _normalize_loss_buckets(prior_suspended_losses)

    beg_d = r2(D(beginning_debt_basis))
    if beg_d < Decimal("0.00"):
        raise ValueError("beginning_debt_basis cannot be negative.")
    face_d = beg_d if debt_face_value is None else r2(D(debt_face_value))
    if face_d < beg_d:
        raise ValueError("debt_face_value cannot be less than beginning_debt_basis.")
    new_loans = max(Decimal("0.00"), r2(D(new_direct_shareholder_loans)))
    repay = max(Decimal("0.00"), r2(D(loan_repayments)))
    formal = to_bool(is_formal_note)
    bank_guar = max(Decimal("0.00"), r2(D(bank_guaranteed_loans)))
    use_1g = to_bool(elect_1367_1g)

    res = _run_basis_waterfall(
        beg_stock=beg_s,
        capital_contributions=contrib,
        total_income=inc,
        distributions=dist,
        nondeductible_expenses=nonded,
        curr_losses=curr_l,
        prior_losses=prior_l,
        beg_debt_basis=beg_d,
        debt_face_value=face_d,
        new_direct_loans=new_loans,
        loan_repayments=repay,
        is_formal_note=formal,
        elect_1367_1g=use_1g,
    )

    # Compare against alternate Treas. Reg. § 1.1367-1(g) ordering to surface exact planning opportunity
    alt = _run_basis_waterfall(
        beg_stock=beg_s,
        capital_contributions=contrib,
        total_income=inc,
        distributions=dist,
        nondeductible_expenses=nonded,
        curr_losses=curr_l,
        prior_losses=prior_l,
        beg_debt_basis=beg_d,
        debt_face_value=face_d,
        new_direct_loans=new_loans,
        loan_repayments=repay,
        is_formal_note=formal,
        elect_1367_1g=not use_1g,
    )
    election_1g_extra_loss = (
        r2(alt["total_allowed_losses"] - res["total_allowed_losses"])
        if not use_1g
        else r2(res["total_allowed_losses"] - alt["total_allowed_losses"])
    )

    warnings: List[str] = []
    if bank_guar > Decimal("0.00"):
        warnings.append(
            f"BANK-GUARANTEED LOAN EXCLUDED ({fmt_money(bank_guar)}): Under IRC § 1366(d)(1)(B) and Harris v. "
            "United States, a shareholder's personal guarantee of a third-party bank loan to the S-Corp creates "
            "$0.00 of debt basis. Only a direct economic outlay (direct shareholder loan or capital contribution "
            "before Dec 31) creates basis."
        )
    if res["taxable_capital_gain_distributions"] > Decimal("0.00"):
        warnings.append(
            f"DISTRIBUTION IN EXCESS OF STOCK BASIS: {fmt_money(res['taxable_capital_gain_distributions'])} is "
            "taxable capital gain under IRC § 1368(b)(2) (debt basis NEVER shelters distributions)."
        )
    if res["loan_repayment_gain"] > Decimal("0.00"):
        warnings.append(
            f"REDUCED-BASIS LOAN REPAYMENT GAIN: Repaying {fmt_money(repay)} on reduced-basis debt triggers "
            f"{fmt_money(res['loan_repayment_gain'])} of {res['loan_repayment_gain_character'].replace('_', ' ')} "
            + ("(formal written promissory note)." if formal else "(OPEN-ACCOUNT DEBT => ORDINARY INCOME!).")
        )
    if not use_1g and election_1g_extra_loss > Decimal("0.00"):
        warnings.append(
            f"PLANNING OPPORTUNITY: Making the Treas. Reg. § 1.1367-1(g) election (losses before nondeductible "
            f"expenses) unlocks {fmt_money(election_1g_extra_loss)} of additional deductible loss this year."
        )

    year_end_funding_needed = res["total_suspended_losses"]
    what_would_change = [
        "Making a direct capital contribution or direct shareholder loan before Dec 31 unlocks suspended losses dollar-for-dollar (bank guarantees do NOT count).",
        "Clearing Form 7203 stock & debt basis is Hurdle 1 of 4: allowed losses remain subject to IRC § 465 (At-Risk), IRC § 469 (Passive Activity), and IRC § 461(l) (Excess Business Loss).",
        "Assumes the S-Corp has $0 Accumulated Earnings & Profits (AE&P) from prior C-Corp history; AE&P alters IRC § 1368(c) distribution taxability.",
    ]

    return {
        "standard": "IRS Form 7203 — S-Corp Shareholder Stock & Debt Basis (IRC §§ 1366, 1367, 1368)",
        "elect_1367_1g": use_1g,
        "beginning_stock_basis": float(beg_s),
        "beginning_debt_basis": float(beg_d),
        "bank_guaranteed_loans_excluded": float(bank_guar),
        "debt_basis_restored": float(res["debt_basis_restored"]),
        "stock_basis_after_income": float(res["stock_basis_after_income"]),
        "tax_free_distributions": float(res["tax_free_distributions"]),
        "taxable_capital_gain_distributions": float(res["taxable_capital_gain_distributions"]),
        "stock_basis_after_distributions": float(res["stock_basis_after_distributions"]),
        "nondeductible_absorbed_stock": float(res["nondeductible_absorbed_stock"]),
        "nondeductible_absorbed_debt": float(res["nondeductible_absorbed_debt"]),
        "nondeductible_carryover_1367_1g": float(res["nondeductible_carryover_1367_1g"]),
        "loss_absorbed_by_stock_basis": float(res["loss_absorbed_by_stock_basis"]),
        "loss_absorbed_by_debt_basis": float(res["loss_absorbed_by_debt_basis"]),
        "total_losses_claimed": float(res["total_losses_claimed"]),
        "total_allowed_losses": float(res["total_allowed_losses"]),
        "formatted_allowed_losses": fmt_money(res["total_allowed_losses"]),
        "total_suspended_losses": float(res["total_suspended_losses"]),
        "formatted_suspended_losses": fmt_money(res["total_suspended_losses"]),
        "allowed_losses_by_category": res["allowed_losses_by_category"],
        "suspended_losses_by_category": res["suspended_losses_by_category"],
        "ending_stock_basis": float(res["ending_stock_basis"]),
        "ending_debt_basis": float(res["ending_debt_basis"]),
        "ending_debt_face_value": float(res["ending_debt_face_value"]),
        "loan_repayment_gain": float(res["loan_repayment_gain"]),
        "loan_repayment_gain_character": res["loan_repayment_gain_character"],
        "election_1367_1g_extra_deductible_loss": float(max(Decimal("0.00"), election_1g_extra_loss)),
        "year_end_direct_funding_needed_to_unlock_all_losses": float(year_end_funding_needed),
        "warnings": warnings,
        "what_would_change_this": what_would_change,
        "scope_limitations": [
            "Models Form 7203 basis hurdle (IRC § 1366(d)) only; does not compute IRC § 465 at-risk, § 469 passive loss, or § 461(l) excess business loss limitations.",
            "Assumes single aggregated debt instrument or single formal note; multiple separate shareholder notes with differing basis percentages must be tracked per-note on Form 7203 Part II.",
        ],
    }


# ---------------- 3. Year-End Effective Marginal Rate & Statutory Cliff Scanner ----------------

def _total_fed_tax_snapshot(
    *,
    ordinary_agi: Decimal,
    ltcg: Decimal,
    year: int,
    status: str,
    qbi: Decimal,
    w2_wages: Decimal,
    ubia: Decimal,
    is_sstb: Optional[bool],
    salt_paid: Decimal,
    itemized_other: Decimal,
    mortgage_interest: Optional[Decimal],
    mortgage_acquisition_debt: Optional[Decimal],
    charitable_cash: Decimal,
    seniors_65_plus: int,
    earned_w2_or_se: Decimal,
) -> Dict[str, Any]:
    """Compute exact stacked federal tax (Ordinary + QBI + LTCG + NIIT + Addl Medicare + OBBBA § 68/Senior/Charity)."""
    _, _, calc_tax1040 = _calc1040_refs()
    total_agi = r2(ordinary_agi + ltcg)
    pre_qbi_1040 = calc_tax1040(
        agi=total_agi,
        year=year,
        status=status,
        itemized_other=itemized_other,
        salt_paid=salt_paid,
        qbi_deduction=0,
        mortgage_interest=mortgage_interest,
        mortgage_acquisition_debt=mortgage_acquisition_debt,
        seniors_65_plus=seniors_65_plus,
        charitable_cash=charitable_cash,
        apply_irc_68=True,
    )
    if pre_qbi_1040.get("status") == "NEEDS_FACTS":
        return pre_qbi_1040

    ti_before_qbi = D(pre_qbi_1040["taxable_income"])
    qbi_ded = Decimal("0.00")
    qbi_res: Optional[Dict[str, Any]] = None
    if qbi > Decimal("0.00"):
        qbi_res = calc_qbi_199a(
            qbi=qbi,
            taxable_income_before_qbi=ti_before_qbi,
            net_capital_gain=ltcg,
            w2_wages=w2_wages,
            ubia=ubia,
            is_sstb=is_sstb,
            year=year,
            status=status,
        )
        if qbi_res.get("status") == "NEEDS_FACTS":
            return qbi_res
        qbi_ded = D(qbi_res["qbi_deduction"])

    # Compute total taxable income after deductions + QBI + Senior bonus, then split ordinary vs. preferential
    full_1040_for_ti = calc_tax1040(
        agi=total_agi,
        year=year,
        status=status,
        itemized_other=itemized_other,
        salt_paid=salt_paid,
        qbi_deduction=qbi_ded,
        mortgage_interest=mortgage_interest,
        mortgage_acquisition_debt=mortgage_acquisition_debt,
        seniors_65_plus=seniors_65_plus,
        charitable_cash=charitable_cash,
        apply_irc_68=True,
    )
    total_ti = D(full_1040_for_ti["taxable_income"])
    ord_ti = max(Decimal("0.00"), r2(total_ti - ltcg))
    eff_pref = min(ltcg, total_ti)

    ord_1040 = calc_tax1040(taxable_income=ord_ti, year=year, status=status)
    ord_tax = D(ord_1040["ordinary_income_tax"])

    cg_res = calc_cap_gains(
        ordinary_taxable_income=ord_ti,
        preferential_income=eff_pref,
        year=year,
        status=status,
        magi=total_agi,
        net_investment_income=ltcg,
    )
    pref_tax = D(cg_res["preferential_tax"])
    niit_tax = D(cg_res["niit_tax_3_8pct"])

    addl_med = Decimal("0.00")
    if earned_w2_or_se > Decimal("0.00"):
        addl_thresh = ADDL_MEDICARE_THRESHOLD[status]
        addl_med = r2(max(Decimal("0.00"), earned_w2_or_se - addl_thresh) * Decimal("0.009"))

    total_tax = r2(ord_tax + pref_tax + niit_tax + addl_med)
    return {
        "total_agi": total_agi,
        "total_taxable_income": total_ti,
        "ordinary_taxable_income": ord_ti,
        "ordinary_tax": ord_tax,
        "preferential_tax": pref_tax,
        "niit_tax": niit_tax,
        "addl_medicare_tax": addl_med,
        "total_federal_tax": total_tax,
        "statutory_marginal_rate": ord_1040["marginal_rate"],
        "deduction_type": full_1040_for_ti["deduction_type"],
        "deduction_used": D(full_1040_for_ti["deduction_used"]),
        "salt_allowed": D(full_1040_for_ti["salt_allowed"]),
        "qbi_deduction": qbi_ded,
        "qbi_regime": qbi_res.get("regime") if qbi_res else None,
        "senior_bonus_deduction": D(full_1040_for_ti.get("obbba_senior_bonus_deduction", 0)),
        "irc_68_haircut_applied": D(full_1040_for_ti.get("irc_68_haircut_applied", 0)),
        "charitable_floor_disallowed": D(full_1040_for_ti.get("charitable_agi_floor_disallowed", 0)),
        "non_itemizer_charity": D(full_1040_for_ti.get("non_itemizer_charitable_deduction", 0)),
    }


def calc_marginal_cliffs(
    agi: Any,
    year: int = 2026,
    status: str = "single",
    ltcg: Any = 0,
    qbi: Any = 0,
    w2_wages: Any = 0,
    ubia: Any = 0,
    is_sstb: Optional[Any] = None,
    salt_paid: Any = 0,
    itemized_other: Any = 0,
    mortgage_interest: Optional[Any] = None,
    mortgage_acquisition_debt: Optional[Any] = None,
    charitable_cash: Any = 0,
    seniors_65_plus: int = 0,
    earned_income: Any = 0,
    pretax_ira_balance: Any = 0,
    aca_marketplace_plan: Any = False,
    household_size: int = 1,
    increment: Any = 1000,
) -> Dict[str, Any]:
    """
    Year-End Effective Marginal Tax Rate (EMTR) & Statutory Cliff Scanner (2025 & 2026 OBBBA).
    Measures true dollar-for-dollar marginal tax rates (+$increment income & -$increment deduction, plus -$10,000
    pre-tax deferral value) and flags active/nearby statutory cliffs:
      - OBBBA SALT phaseout torpedo ($500k-$600k TY25 / $505k-$606,333 TY26)
      - IRC § 199A QBI phase-in cliff (with NEEDS_FACTS if is_sstb omitted above threshold)
      - OBBBA Enhanced Senior Deduction phaseout ($75k-$175k / $150k-$250k)
      - TY2026 IRC § 68 35%-bracket itemized cap
      - 3.8% NIIT & 0.9% Additional Medicare thresholds
      - 2026 Charitable 0.5% AGI floor vs. $1k/$2k non-itemizer deduction
      - Backdoor Roth 12/31 pro-rata trap (IRC § 408(d)(2))
      - ACA 400% FPL subsidy cliff (IRC § 36B)
    """
    year = strict_int(year, "year")
    st = status.lower().strip()
    ORD_BRACKETS, _, _ = _calc1040_refs()
    if year not in ORD_BRACKETS or st not in ORD_BRACKETS[year]:
        raise ValueError(f"Unsupported year={year} / status={status}")

    agi_d = r2(D(agi))
    ltcg_d = max(Decimal("0.00"), r2(D(ltcg)))
    if ltcg_d > agi_d:
        raise ValueError("ltcg cannot exceed total agi")
    ord_agi = r2(agi_d - ltcg_d)

    qbi_d = max(Decimal("0.00"), r2(D(qbi)))
    w2_d = max(Decimal("0.00"), r2(D(w2_wages)))
    ubia_d = max(Decimal("0.00"), r2(D(ubia)))
    sstb: Optional[bool] = None if is_sstb is None else to_bool(is_sstb)
    salt_d = max(Decimal("0.00"), r2(D(salt_paid)))
    item_d = max(Decimal("0.00"), r2(D(itemized_other)))
    mort_i = None if mortgage_interest is None else r2(D(mortgage_interest))
    mort_debt = None if mortgage_acquisition_debt is None else r2(D(mortgage_acquisition_debt))
    char_d = max(Decimal("0.00"), r2(D(charitable_cash)))
    seniors = strict_int(seniors_65_plus, "seniors_65_plus")
    earned_d = max(Decimal("0.00"), r2(D(earned_income)))
    ira_bal = max(Decimal("0.00"), r2(D(pretax_ira_balance)))
    aca_on = to_bool(aca_marketplace_plan)
    hh_size = strict_int(household_size, "household_size")
    if hh_size < 1 or hh_size > 20:
        raise ValueError("household_size must be between 1 and 20")
    inc = abs(r2(D(increment)))
    if inc <= Decimal("0.00"):
        raise ValueError("increment must be non-zero")

    base = _total_fed_tax_snapshot(
        ordinary_agi=ord_agi,
        ltcg=ltcg_d,
        year=year,
        status=st,
        qbi=qbi_d,
        w2_wages=w2_d,
        ubia=ubia_d,
        is_sstb=sstb,
        salt_paid=salt_d,
        itemized_other=item_d,
        mortgage_interest=mort_i,
        mortgage_acquisition_debt=mort_debt,
        charitable_cash=char_d,
        seniors_65_plus=seniors,
        earned_w2_or_se=earned_d,
    )
    if base.get("status") == "NEEDS_FACTS":
        return base

    # Compute +increment ordinary income impact and -increment pre-tax deduction impact
    up = _total_fed_tax_snapshot(
        ordinary_agi=r2(ord_agi + inc),
        ltcg=ltcg_d,
        year=year,
        status=st,
        qbi=qbi_d,
        w2_wages=w2_d,
        ubia=ubia_d,
        is_sstb=sstb,
        salt_paid=salt_d,
        itemized_other=item_d,
        mortgage_interest=mort_i,
        mortgage_acquisition_debt=mort_debt,
        charitable_cash=char_d,
        seniors_65_plus=seniors,
        earned_w2_or_se=r2(earned_d + inc) if earned_d > Decimal("0.00") else Decimal("0.00"),
    )
    if up.get("status") == "NEEDS_FACTS":
        return up

    down_step = min(inc, ord_agi)
    down = _total_fed_tax_snapshot(
        ordinary_agi=r2(ord_agi - down_step),
        ltcg=ltcg_d,
        year=year,
        status=st,
        qbi=qbi_d,
        w2_wages=w2_d,
        ubia=ubia_d,
        is_sstb=sstb,
        salt_paid=salt_d,
        itemized_other=item_d,
        mortgage_interest=mort_i,
        mortgage_acquisition_debt=mort_debt,
        charitable_cash=char_d,
        seniors_65_plus=seniors,
        earned_w2_or_se=max(Decimal("0.00"), r2(earned_d - down_step)) if earned_d > Decimal("0.00") else Decimal("0.00"),
    )
    if down.get("status") == "NEEDS_FACTS":
        return down

    defer_10k_amt = min(Decimal("10000.00"), ord_agi)
    defer_10k = _total_fed_tax_snapshot(
        ordinary_agi=r2(ord_agi - defer_10k_amt),
        ltcg=ltcg_d,
        year=year,
        status=st,
        qbi=qbi_d,
        w2_wages=w2_d,
        ubia=ubia_d,
        is_sstb=sstb,
        salt_paid=salt_d,
        itemized_other=item_d,
        mortgage_interest=mort_i,
        mortgage_acquisition_debt=mort_debt,
        charitable_cash=char_d,
        seniors_65_plus=seniors,
        earned_w2_or_se=earned_d,  # 401(k) pre-tax deferral does NOT reduce FICA/Addl Medicare!
    )
    if defer_10k.get("status") == "NEEDS_FACTS":
        return defer_10k

    delta_up = r2(up["total_federal_tax"] - base["total_federal_tax"])
    emtr_up_pct = r2((delta_up / inc) * Decimal("100"))

    delta_down = r2(base["total_federal_tax"] - down["total_federal_tax"]) if down_step > 0 else Decimal("0.00")
    emtr_down_pct = r2((delta_down / down_step) * Decimal("100")) if down_step > 0 else Decimal("0.00")

    savings_10k = r2(base["total_federal_tax"] - defer_10k["total_federal_tax"])
    eff_rate_10k = r2((savings_10k / defer_10k_amt) * Decimal("100")) if defer_10k_amt > 0 else Decimal("0.00")

    # Detect active & nearby statutory cliffs
    cliffs: List[Dict[str, Any]] = []
    actions: List[str] = []

    # 1. OBBBA SALT phaseout torpedo
    salt_base = Decimal("40400") if year >= 2026 else Decimal("40000")
    salt_floor = Decimal("10000")
    salt_start = Decimal("505000") if year >= 2026 else Decimal("500000")
    if st == "mfs":
        salt_base /= Decimal("2")
        salt_floor /= Decimal("2")
        salt_start /= Decimal("2")
    salt_end = r2(salt_start + (salt_base - salt_floor) / Decimal("0.30"))
    # Only flag SALT torpedo if taxpayer itemizes (or is approaching while paying > floor SALT that would itemize)
    salt_cap_binding = base["deduction_type"] == "itemized" and salt_d > base["salt_allowed"]
    if salt_cap_binding and salt_start <= agi_d <= salt_end:
        cliffs.append({
            "cliff": "obbba_salt_phaseout_torpedo",
            "status": "ACTIVE",
            "citation": "IRC § 164(b)(6) (OBBBA)",
            "zone": f"{fmt_money(salt_start)} - {fmt_money(salt_end)} MAGI",
            "detail": (
                f"AGI ({fmt_money(agi_d)}) is INSIDE the 30% OBBBA SALT phaseout zone. Every $1 of extra AGI "
                f"destroys $0.30 of SALT deduction (effective marginal tax rate: {emtr_up_pct:.2f}% vs. "
                f"{base['statutory_marginal_rate']} statutory bracket)."
            ),
        })
        actions.append(
            f"SALT Torpedo Active: A {fmt_money(defer_10k_amt)} pre-tax 401(k)/HSA/retirement deferral before "
            f"Dec 31 saves {fmt_money(savings_10k)} ({eff_rate_10k:.2f}% effective marginal savings!)."
        )
    elif base["deduction_type"] == "itemized" and salt_d > salt_floor and agi_d < salt_start and (salt_start - agi_d) <= Decimal("50000"):
        cliffs.append({
            "cliff": "obbba_salt_phaseout_torpedo",
            "status": "APPROACHING",
            "citation": "IRC § 164(b)(6) (OBBBA)",
            "zone": f"{fmt_money(salt_start)} - {fmt_money(salt_end)} MAGI",
            "distance_to_cliff": float(r2(salt_start - agi_d)),
            "detail": f"Only {fmt_money(salt_start - agi_d)} below the 30% SALT phaseout cliff.",
        })

    # 2. IRC § 199A QBI Phase-In
    qbi_thresh, qbi_width = QBI_THRESHOLDS[year][st]
    qbi_ceil = r2(qbi_thresh + qbi_width)
    if qbi_d > Decimal("0.00"):
        ti_pre = r2(base["total_taxable_income"] + base["qbi_deduction"])
        if qbi_thresh < ti_pre < qbi_ceil:
            cliffs.append({
                "cliff": "qbi_199a_phase_in",
                "status": "ACTIVE",
                "citation": "IRC § 199A(b)(3) / § 199A(d)(3)",
                "zone": f"{fmt_money(qbi_thresh)} - {fmt_money(qbi_ceil)} Taxable Income",
                "detail": f"Inside QBI phase-in ({base['qbi_regime']}); reducing taxable income restores lost QBI deduction.",
            })
            actions.append(
                f"QBI Phase-In Active: Pre-tax deferrals before Dec 31 simultaneously cut taxable income AND restore "
                f"IRC § 199A QBI deduction (threshold: {fmt_money(qbi_thresh)})."
            )
        elif ti_pre <= qbi_thresh and (qbi_thresh - ti_pre) <= Decimal("35000"):
            cliffs.append({
                "cliff": "qbi_199a_phase_in",
                "status": "APPROACHING",
                "citation": "IRC § 199A(e)(2)",
                "zone": f"{fmt_money(qbi_thresh)} - {fmt_money(qbi_ceil)} Taxable Income",
                "distance_to_cliff": float(r2(qbi_thresh - ti_pre)),
                "detail": f"Only {fmt_money(qbi_thresh - ti_pre)} below the § 199A QBI phase-in cliff.",
            })

    # 3. OBBBA Senior Bonus Deduction Phaseout
    if seniors > 0 and st != "mfs":
        s_start = Decimal("150000") if st == "mfj" else Decimal("75000")
        s_end = r2(s_start + Decimal("100000"))
        if s_start < agi_d < s_end:
            cliffs.append({
                "cliff": "obbba_senior_deduction_phaseout",
                "status": "ACTIVE",
                "citation": "IRC § 151(d)(5)(C) (OBBBA)",
                "zone": f"{fmt_money(s_start)} - {fmt_money(s_end)} MAGI",
                "detail": (
                    f"Losing {6 * seniors}% of the enhanced senior bonus deduction per marginal dollar "
                    f"(currently allowed: {fmt_money(base['senior_bonus_deduction'])} of {fmt_money(Decimal(6000 * seniors))})."
                ),
            })
            actions.append(
                f"Senior Phaseout Active: Consider QCDs (age 70½+) or pre-tax deferrals to stay closer to {fmt_money(s_start)} MAGI."
            )

    # 4. TY2026 IRC § 68 35%-Bracket Itemized Cap
    if year >= 2026 and base["irc_68_haircut_applied"] > Decimal("0.00"):
        cliffs.append({
            "cliff": "irc_68_35pct_itemized_cap",
            "status": "ACTIVE",
            "citation": "IRC § 68 (OBBBA)",
            "detail": (
                f"2/37ths itemized-deduction haircut applied ({fmt_money(base['irc_68_haircut_applied'])} reduction), "
                "capping itemized deduction tax benefit at 35% instead of 37%."
            ),
        })

    # 5. 3.8% NIIT & 0.9% Additional Medicare
    niit_t = NIIT_THRESHOLD[st]
    if ltcg_d > Decimal("0.00") and agi_d > niit_t:
        cliffs.append({
            "cliff": "niit_3_8pct",
            "status": "ACTIVE",
            "citation": "IRC § 1411 / Form 8960",
            "threshold": float(niit_t),
            "detail": f"3.8% NIIT applies on {fmt_money(min(ltcg_d, agi_d - niit_t))} (tax: {fmt_money(base['niit_tax'])}).",
        })
    elif ltcg_d > Decimal("0.00") and (niit_t - agi_d) <= Decimal("25000"):
        cliffs.append({
            "cliff": "niit_3_8pct",
            "status": "APPROACHING",
            "citation": "IRC § 1411 / Form 8960",
            "distance_to_cliff": float(r2(niit_t - agi_d)),
            "detail": f"Only {fmt_money(niit_t - agi_d)} below the 3.8% NIIT MAGI threshold ({fmt_money(niit_t)}).",
        })

    # 6. 2026 Charitable 0.5% AGI Floor
    if year >= 2026 and base["charitable_floor_disallowed"] > Decimal("0.00"):
        cliffs.append({
            "cliff": "charitable_0_5pct_agi_floor",
            "status": "ACTIVE",
            "citation": "IRC § 170(b)(1)(I) (OBBBA)",
            "detail": (
                f"Itemized charitable deduction lost {fmt_money(base['charitable_floor_disallowed'])} to the 2026 "
                "0.5%-of-AGI floor. Consider multi-year bunching into a Donor-Advised Fund (DAF)."
            ),
        })
        actions.append(
            f"Charitable Floor ({fmt_money(base['charitable_floor_disallowed'])} lost): Bunch 2-3 years of giving "
            "into a DAF in one tax year to clear the 0.5% AGI floor once instead of every year."
        )

    # 7. Backdoor Roth Pro-Rata Trap (Dec 31 snapshot!)
    if ira_bal > Decimal("0.00"):
        cliffs.append({
            "cliff": "backdoor_roth_pro_rata_12_31",
            "status": "ACTIVE",
            "citation": "IRC § 408(d)(2) / Form 8606",
            "pretax_ira_balance": float(ira_bal),
            "detail": (
                f"Pre-tax Traditional/SEP/SIMPLE IRA balance ({fmt_money(ira_bal)}) triggers Form 8606 pro-rata "
                "taxation on any Backdoor Roth conversion unless zeroed out by Dec 31."
            ),
        })
        actions.append(
            f"Backdoor Roth Cleanup (Dec 31 deadline): Roll {fmt_money(ira_bal)} of pre-tax IRA funds into an "
            "employer 401(k) or Solo 401(k) BEFORE Dec 31 to zero out the IRC § 408(d)(2) pro-rata denominator."
        )

    # 8. ACA 400% FPL Subsidy Cliff (IRC § 36B)
    if aca_on:
        fpl_1, fpl_add = ACA_FPL_BASE[year]
        fpl_100 = r2(fpl_1 + fpl_add * Decimal(hh_size - 1))
        fpl_400 = r2(fpl_100 * Decimal("4"))
        diff_aca = r2(fpl_400 - agi_d)
        if agi_d > fpl_400:
            cliffs.append({
                "cliff": "aca_400pct_fpl_subsidy_cliff",
                "status": "BREACHED",
                "citation": "IRC § 36B(c)(1)(A) / Form 8962",
                "fpl_400_threshold": float(fpl_400),
                "excess_over_cliff": float(r2(agi_d - fpl_400)),
                "detail": (
                    f"MAGI ({fmt_money(agi_d)}) exceeds the {year} 400% FPL cliff ({fmt_money(fpl_400)} for "
                    f"household size {hh_size}) by {fmt_money(agi_d - fpl_400)} — risking 100% Premium Tax Credit recapture."
                ),
            })
            actions.append(
                f"ACA Cliff Breached by {fmt_money(agi_d - fpl_400)}: Contribute at least {fmt_money(agi_d - fpl_400)} "
                "to a pre-tax 401(k)/HSA/Traditional IRA before deadline to drop back below 400% FPL."
            )
        elif diff_aca <= Decimal("15000"):
            cliffs.append({
                "cliff": "aca_400pct_fpl_subsidy_cliff",
                "status": "APPROACHING",
                "citation": "IRC § 36B(c)(1)(A)",
                "fpl_400_threshold": float(fpl_400),
                "distance_to_cliff": float(diff_aca),
                "detail": f"Only {fmt_money(diff_aca)} below the {year} 400% FPL subsidy cliff ({fmt_money(fpl_400)}).",
            })

    return {
        "standard": f"Year-End Effective Marginal Tax Rate (EMTR) & Statutory Cliff Scanner ({year}, {st.upper()})",
        "year": year,
        "status": st,
        "agi": float(agi_d),
        "deduction_type": base["deduction_type"],
        "deduction_used": float(base["deduction_used"]),
        "salt_allowed": float(base["salt_allowed"]),
        "qbi_deduction": float(base["qbi_deduction"]),
        "senior_bonus_deduction": float(base["senior_bonus_deduction"]),
        "irc_68_haircut_applied": float(base["irc_68_haircut_applied"]),
        "baseline_total_federal_tax": float(base["total_federal_tax"]),
        "formatted_baseline_tax": fmt_money(base["total_federal_tax"]),
        "statutory_marginal_bracket": base["statutory_marginal_rate"],
        "effective_marginal_rate_next_income_pct": float(emtr_up_pct),
        "effective_marginal_rate_deduction_pct": float(emtr_down_pct),
        "increment_tested": float(inc),
        "tax_on_next_increment": float(delta_up),
        "tax_saved_per_10k_pretax_deferral": float(savings_10k),
        "effective_savings_rate_10k_deferral_pct": float(eff_rate_10k),
        "formatted_10k_deferral_savings": fmt_money(savings_10k),
        "active_and_nearby_cliffs": cliffs,
        "dec31_action_plan": actions,
        "what_would_change_this": [
            "State & local income tax brackets/phaseouts add on top of federal EMTR.",
            "Alternative Minimum Tax (AMT, Form 6251) or tax credit phaseouts (CTC/AOTC/EV) can shift true marginal rates.",
            "ACA 400% FPL guidelines above use 48 contiguous states + DC (Alaska and Hawaii have higher statutory FPL tables).",
        ],
    }


# ---------------- 4. IRC § 6654 / Form 2210 Underpayment Penalty & Withholding-Cure Planner ----------------

def _compute_2210_penalty(
    *,
    required_annual_payment: Decimal,
    total_withholding: Decimal,
    dated_payments: List[Tuple[datetime.date, Decimal]],
    year: int,
    q1_next_year_rate: Optional[Decimal] = None,
) -> Dict[str, Any]:
    """
    Exact Form 2210 Regular Method daily simple-interest underpayment penalty calculation.
    - Required installment per quarter = 25% of required_annual_payment.
    - Withholding is allocated 25% to each installment date per IRC § 6654(g)(1).
    - Estimated payments apply on their actual payment date (stopping further accrual from payment date forward).
    - Simple daily interest across IRC § 6621 rate periods (exact day count / days_in_calendar_year).
    """
    due_dates = [
        datetime.date(year, 4, 15),
        datetime.date(year, 6, 15),
        datetime.date(year, 9, 15),
        datetime.date(year + 1, 1, 15),
    ]
    final_due = datetime.date(year + 1, 4, 15)

    req_q = required_annual_payment / Decimal("4")
    wh_q = total_withholding / Decimal("4")

    # Build rate intervals
    raw_periods = list(IRS_UNDERPAYMENT_RATE_PERIODS[year])
    if q1_next_year_rate is not None:
        raw_periods = [
            (s, e, q1_next_year_rate if s.year == year + 1 else r)
            for (s, e, r) in raw_periods
        ]

    # Per Form 2210, interest accrues for `(payment_date - due_date).days` days:
    # - A due date `d` begins accruing on `d + 1 day` (e.g., Apr 15 -> starts Apr 16).
    # - A payment on `pdate` accrues through `pdate` and reduces balance starting `pdate + 1 day`
    #   (e.g., Apr 15 payment reduces balance on Apr 16 => 0 days; Apr 20 payment reduces on Apr 21 => 5 days).
    first_accrual_day = due_dates[0] + datetime.timedelta(days=1)
    due_additions: Dict[datetime.date, Decimal] = {}
    for d in due_dates:
        start_accrual = d + datetime.timedelta(days=1)
        due_additions[start_accrual] = due_additions.get(start_accrual, Decimal("0.00")) + (req_q - wh_q)

    pay_reductions: Dict[datetime.date, Decimal] = {}
    for pdate, pamt in dated_payments:
        eff = max(first_accrual_day, pdate + datetime.timedelta(days=1))
        if eff <= final_due:
            pay_reductions[eff] = pay_reductions.get(eff, Decimal("0.00")) + pamt
    balance = Decimal("0.00")
    total_penalty_exact = Decimal("0")
    period_breakdown: List[Dict[str, Any]] = []

    for s, e, rate in raw_periods:
        period_pen = Decimal("0")
        underpaid_days = 0
        max_underpayment = Decimal("0.00")
        cur = s
        while cur <= e:
            if cur in due_additions:
                balance += due_additions[cur]
            if cur in pay_reductions:
                balance -= pay_reductions[cur]
            if balance > Decimal("0.00"):
                denom = Decimal("366") if _is_leap_year(cur.year) else Decimal("365")
                period_pen += balance * rate / denom
                underpaid_days += 1
                if balance > max_underpayment:
                    max_underpayment = balance
            cur += datetime.timedelta(days=1)
        total_penalty_exact += period_pen
        period_breakdown.append({
            "period_start": s.isoformat(),
            "period_end": e.isoformat(),
            "annual_rate_pct": f"{rate * Decimal('100'):.2f}%",
            "underpaid_days": underpaid_days,
            "peak_underpayment": float(r2(max_underpayment)),
            "period_penalty": float(r2(period_pen)),
        })

    return {
        "estimated_penalty": r2(total_penalty_exact),
        "estimated_penalty_exact": total_penalty_exact,
        "ending_unpaid_required_balance": max(Decimal("0.00"), r2(balance)),
        "period_breakdown": period_breakdown,
    }


def calc_estimated_penalty(
    current_year_tax: Any,
    prior_year_tax: Any,
    prior_year_agi: Any = 0,
    status: str = "single",
    year: int = 2026,
    total_withholding: Any = 0,
    estimated_payments: Optional[List[Dict[str, Any]]] = None,
    as_of_date: Optional[str] = None,
    q1_next_year_rate: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    IRC § 6654 / Form 2210 Estimated Tax Underpayment Penalty & December Withholding-Cure Planner.
    Compares:
      1. Current trajectory (actual dated 1040-ES payments + withholding)
      2. Making a catch-up 1040-ES estimated payment on `as_of_date` (stops future accrual only)
      3. Curing via W-2 bonus / IRA distribution withholding before Dec 31 (IRC § 6654(g)(1) treats
         withholding as paid 25% per quarter retroactively, wiping out prior-quarter penalties!)
    """
    year = strict_int(year, "year")
    st = status.lower().strip()
    if year not in IRS_UNDERPAYMENT_RATE_PERIODS or st not in ("single", "mfj", "hoh", "mfs"):
        raise ValueError(f"Unsupported year={year} / status={status}")

    cy_tax = max(Decimal("0.00"), r2(D(current_year_tax)))
    py_tax = max(Decimal("0.00"), r2(D(prior_year_tax)))
    py_agi = max(Decimal("0.00"), r2(D(prior_year_agi)))
    wh = max(Decimal("0.00"), r2(D(total_withholding)))
    q1_rate = parse_rate(q1_next_year_rate, name="q1_next_year_rate") if q1_next_year_rate is not None else None

    dated_pays: List[Tuple[datetime.date, Decimal]] = []
    total_est_paid = Decimal("0.00")
    for p in (estimated_payments or []):
        pd = _parse_iso_date(p["date"], "estimated_payment.date")
        pa = r2(D(p["amount"]))
        if pa < Decimal("0.00"):
            raise ValueError("estimated_payment amount cannot be negative")
        if pa > Decimal("0.00"):
            dated_pays.append((pd, pa))
            total_est_paid = r2(total_est_paid + pa)

    as_of = _parse_iso_date(as_of_date, "as_of_date") if as_of_date else datetime.date(year, 12, 15)

    # Safe harbor required annual payment (IRC § 6654(d)(1)(B))
    hi_agi_thresh = Decimal("75000.00") if st == "mfs" else Decimal("150000.00")
    py_pct = Decimal("1.10") if py_agi > hi_agi_thresh else Decimal("1.00")
    req_cy_90 = r2(cy_tax * Decimal("0.90"))
    req_py = r2(py_tax * py_pct)
    req_annual = min(req_cy_90, req_py)
    basis_used = "90%_current_year_tax" if req_cy_90 <= req_py else f"{int(py_pct * 100)}%_prior_year_tax"

    # Statutory exceptions (IRC § 6654(e)(1) & (e)(2))
    exception_applied: Optional[str] = None
    if cy_tax - wh < Decimal("1000.00"):
        exception_applied = "IRC § 6654(e)(1) de minimis exception: current_year_tax minus withholding is under $1,000 ($0.00 penalty)."
    elif py_tax == Decimal("0.00"):
        exception_applied = "IRC § 6654(e)(2) zero prior-year tax exception (assumes full-year US citizen/resident prior year): $0.00 penalty."

    if exception_applied is not None:
        return {
            "standard": f"IRC § 6654 / Form 2210 Estimated Tax Penalty & Withholding-Cure Planner ({year})",
            "year": year,
            "required_annual_payment": float(req_annual),
            "safe_harbor_basis": basis_used,
            "total_withholding": float(wh),
            "total_estimated_payments": float(total_est_paid),
            "penalty_exception_applied": exception_applied,
            "current_trajectory_penalty": 0.0,
            "formatted_current_penalty": "$0.00",
            "catchup_estimated_payment_scenario": {
                "catchup_date": as_of.isoformat(),
                "additional_estimated_payment": 0.0,
                "remaining_penalty": 0.0,
                "penalty_saved": 0.0,
            },
            "dec31_withholding_cure_scenario": {
                "additional_withholding_needed_for_zero_penalty": 0.0,
                "remaining_penalty": 0.0,
                "penalty_saved_vs_current": 0.0,
                "extra_penalty_saved_vs_estimated_payment": 0.0,
            },
            "period_breakdown": [],
        }

    # 1. Current trajectory (no further payments before Apr 15 next year)
    curr = _compute_2210_penalty(
        required_annual_payment=req_annual,
        total_withholding=wh,
        dated_payments=dated_pays,
        year=year,
        q1_next_year_rate=q1_rate,
    )

    # 2. Scenario A: Pay remaining safe-harbor shortfall as a 1040-ES estimated payment on `as_of`
    shortfall_total = max(Decimal("0.00"), r2(req_annual - wh - total_est_paid))
    est_scenario = _compute_2210_penalty(
        required_annual_payment=req_annual,
        total_withholding=wh,
        dated_payments=dated_pays + ([(as_of, shortfall_total)] if shortfall_total > 0 else []),
        year=year,
        q1_next_year_rate=q1_rate,
    )

    # 3. Scenario B: Cure via W-2 bonus / IRA withholding before Dec 31 (IRC § 6654(g)(1) retroactive 25%/qtr)
    # Find the minimum additional withholding (between 0 and max(0, req_annual - wh)) that yields $0.00 penalty
    max_wh_needed = max(Decimal("0.00"), r2(req_annual - wh))
    if curr["estimated_penalty"] == Decimal("0.00"):
        addl_wh_needed = Decimal("0.00")
    else:
        # Exact binary search to the cent for minimal additional withholding that achieves $0.00 penalty
        lo_c, hi_c = 0, int((max_wh_needed * Decimal("100")).to_integral_value(rounding=ROUND_HALF_UP))
        while lo_c < hi_c:
            mid_c = (lo_c + hi_c) // 2
            mid_d = (Decimal(mid_c) / Decimal("100")).quantize(CENT)
            chk = _compute_2210_penalty(
                required_annual_payment=req_annual,
                total_withholding=r2(wh + mid_d),
                dated_payments=dated_pays,
                year=year,
                q1_next_year_rate=q1_rate,
            )
            if chk["estimated_penalty_exact"] == Decimal("0"):
                hi_c = mid_c
            else:
                lo_c = mid_c + 1
        addl_wh_needed = (Decimal(lo_c) / Decimal("100")).quantize(CENT)

    wh_cure = _compute_2210_penalty(
        required_annual_payment=req_annual,
        total_withholding=r2(wh + addl_wh_needed),
        dated_payments=dated_pays,
        year=year,
        q1_next_year_rate=q1_rate,
    )

    pen_curr = curr["estimated_penalty"]
    pen_est = est_scenario["estimated_penalty"]
    pen_wh = wh_cure["estimated_penalty"]

    return {
        "standard": f"IRC § 6654 / Form 2210 Estimated Tax Penalty & Withholding-Cure Planner ({year})",
        "year": year,
        "safe_harbor_basis": basis_used,
        "prior_year_safe_harbor_pct": f"{int(py_pct * 100)}%",
        "required_annual_payment": float(req_annual),
        "quarterly_installment_required": float(r2(req_annual / Decimal("4"))),
        "total_withholding": float(wh),
        "total_estimated_payments": float(total_est_paid),
        "remaining_safe_harbor_shortfall": float(shortfall_total),
        "current_trajectory_penalty": float(pen_curr),
        "formatted_current_penalty": fmt_money(pen_curr),
        "catchup_estimated_payment_scenario": {
            "catchup_date": as_of.isoformat(),
            "additional_estimated_payment": float(shortfall_total),
            "remaining_penalty": float(pen_est),
            "formatted_remaining_penalty": fmt_money(pen_est),
            "penalty_saved": float(r2(pen_curr - pen_est)),
            "note": (
                f"Paying {fmt_money(shortfall_total)} via 1040-ES on {as_of.isoformat()} stops future accrual, "
                f"but {fmt_money(pen_est)} of penalty already accrued from prior late quarters remains."
            ),
        },
        "dec31_withholding_cure_scenario": {
            "additional_withholding_needed_for_zero_penalty": float(addl_wh_needed),
            "formatted_additional_withholding": fmt_money(addl_wh_needed),
            "remaining_penalty": float(pen_wh),
            "penalty_saved_vs_current": float(r2(pen_curr - pen_wh)),
            "extra_penalty_saved_vs_estimated_payment": float(r2(pen_est - pen_wh)),
            "note": (
                f"Per IRC § 6654(g)(1), withholding {fmt_money(addl_wh_needed)} via a December W-2 bonus or "
                f"IRA distribution before Dec 31 is treated as paid 25% per quarter retroactively, wiping out "
                f"the entire {fmt_money(pen_curr)} penalty (saving an extra {fmt_money(r2(pen_est - pen_wh))} "
                "compared to mailing a December 1040-ES check)."
            ),
        },
        "period_breakdown": curr["period_breakdown"],
        "scope_limitations": [
            "Uses Form 2210 Regular Method (simple daily interest across IRC § 6621 quarterly rates); does not model Schedule AI annualized-income installment method for seasonal/back-loaded income.",
            "Assumes standard federal due dates (Apr 15, Jun 15, Sep 15, Jan 15) without FEMA disaster postponements or farmer/fisherman rules.",
        ],
    }


# ---------------- Typed OpenAI / MCP Tool Definitions ----------------

TAX_PLANNING_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "calc_scorp_comp",
        "description": "4-way S-Corp salary vs. Sole Prop optimizer (FICA, § 199A QBI 2/7 rule, >2% health Box 5 cap, Solo 401(k)).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "net_business_profit_before_salary": {"type": "number"},
                "year": {"type": "integer", "default": 2026},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "reasonable_comp_floor": {"type": "number"},
                "candidate_salary": {"type": "number"},
                "is_sstb": {"type": "boolean"},
                "other_taxable_income": {"type": "number", "default": 0},
                "other_w2_ss_wages": {"type": "number", "default": 0},
                "other_w2_medicare_wages": {"type": "number"},
                "health_insurance_premiums": {"type": "number", "default": 0},
                "want_solo_401k": {"type": "boolean", "default": False},
                "owner_age": {"type": "integer", "default": 40},
                "ubia": {"type": "number", "default": 0},
                "other_employee_w2_wages": {"type": "number", "default": 0},
                "itemized_other": {"type": "number", "default": 0},
                "salt_paid": {"type": "number", "default": 0},
                "scorp_compliance_cost": {"type": "number", "default": 2500},
                "income_stability": {"type": "string", "enum": ["stable", "uncertain", "single_customer"]},
            },
            "required": ["net_business_profit_before_salary"],
        },
    },
    {
        "name": "calc_scorp_basis",
        "description": "Form 7203 S-Corp Stock & Debt Basis (IRC §§ 1366-1368): ordering, debt restoration, pro-rata loss suspension, § 1.1367-1(g), excludes bank-guaranteed loans.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "beginning_stock_basis": {"type": "number"},
                "capital_contributions": {"type": "number", "default": 0},
                "income_items": {"type": "number", "default": 0},
                "distributions": {"type": "number", "default": 0},
                "nondeductible_expenses": {"type": "number", "default": 0},
                "current_year_losses": {"oneOf": [{"type": "number"}, {"type": "object"}], "default": 0},
                "prior_suspended_losses": {"oneOf": [{"type": "number"}, {"type": "object"}], "default": 0},
                "beginning_debt_basis": {"type": "number", "default": 0},
                "debt_face_value": {"type": "number"},
                "new_direct_shareholder_loans": {"type": "number", "default": 0},
                "loan_repayments": {"type": "number", "default": 0},
                "is_formal_note": {"type": "boolean", "default": True},
                "bank_guaranteed_loans": {"type": "number", "default": 0},
                "elect_1367_1g": {"type": "boolean", "default": False},
            },
            "required": ["beginning_stock_basis"],
        },
    },
    {
        "name": "calc_marginal_cliffs",
        "description": "Year-end EMTR & cliff scanner: OBBBA SALT torpedo ($505k-$606k), QBI, Senior phaseout, § 68, NIIT, 2026 charity floor, Backdoor Roth, ACA 400% FPL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agi": {"type": "number"},
                "year": {"type": "integer", "default": 2026},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "ltcg": {"type": "number", "default": 0},
                "qbi": {"type": "number", "default": 0},
                "w2_wages": {"type": "number", "default": 0},
                "ubia": {"type": "number", "default": 0},
                "is_sstb": {"type": "boolean"},
                "salt_paid": {"type": "number", "default": 0},
                "itemized_other": {"type": "number", "default": 0},
                "mortgage_interest": {"type": "number"},
                "mortgage_acquisition_debt": {"type": "number"},
                "charitable_cash": {"type": "number", "default": 0},
                "seniors_65_plus": {"type": "integer", "default": 0},
                "earned_income": {"type": "number", "default": 0},
                "pretax_ira_balance": {"type": "number", "default": 0},
                "aca_marketplace_plan": {"type": "boolean", "default": False},
                "household_size": {"type": "integer", "default": 1},
                "increment": {"type": "number", "default": 1000},
            },
            "required": ["agi"],
        },
    },
    {
        "name": "calc_estimated_penalty",
        "description": "IRC § 6654 / Form 2210 underpayment penalty & Dec 31 W-2/IRA withholding-cure planner (§ 6654(g)(1)).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "current_year_tax": {"type": "number"},
                "prior_year_tax": {"type": "number"},
                "prior_year_agi": {"type": "number", "default": 0},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "year": {"type": "integer", "default": 2026},
                "total_withholding": {"type": "number", "default": 0},
                "estimated_payments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string"},
                            "amount": {"type": "number"},
                        },
                        "required": ["date", "amount"],
                    },
                },
                "as_of_date": {"type": "string"},
                "q1_next_year_rate": {"type": ["number", "string"]},
            },
            "required": ["current_year_tax", "prior_year_tax"],
        },
    },
]

TAX_PLANNING_OPS = {
    "scorp_comp": lambda p: calc_scorp_comp(**p),
    "scorp_basis": lambda p: calc_scorp_basis(**p),
    "marginal_cliffs": lambda p: calc_marginal_cliffs(**p),
    "estimated_penalty": lambda p: calc_estimated_penalty(**p),
}
