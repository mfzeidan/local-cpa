"""
LocalCPA Deterministic Accounting, GASB, US GAAP, Single Audit & Tax Calculator.
- Exact Python Decimal arithmetic (28-digit precision, zero floating-point drift)
- Zero external dependencies
- Explicit decimal-or-percent rate parsing (never guesses whether bare `1` means 1% or 100%)
- Dedicated typed OpenAI/MCP tool schemas + unified dispatcher
"""
from __future__ import annotations

import ast
import operator
import re
from decimal import Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from .primitives import CENT, D, check_journal_entry, fmt_money, parse_rate, r2, strict_int, to_bool


# ---------------- IRS Pub. 946 MACRS Tables (Exact Decimal) ----------------
MACRS_HY: Dict[int, List[str]] = {
    3: ["0.3333", "0.4445", "0.1481", "0.0741"],
    5: ["0.2000", "0.3200", "0.1920", "0.1152", "0.1152", "0.0576"],
    7: ["0.1429", "0.2449", "0.1749", "0.1249", "0.0893", "0.0892", "0.0893", "0.0446"],
    10: ["0.1000", "0.1800", "0.1440", "0.1152", "0.0922", "0.0737", "0.0655", "0.0655", "0.0656", "0.0655", "0.0328"],
    15: [
        "0.0500", "0.0950", "0.0855", "0.0770", "0.0693", "0.0623", "0.0590", "0.0590",
        "0.0591", "0.0590", "0.0591", "0.0590", "0.0591", "0.0590", "0.0591", "0.0295",
    ],
    20: [
        "0.03750", "0.07219", "0.06677", "0.06177", "0.05713", "0.05285", "0.04888", "0.04522",
        "0.04462", "0.04461", "0.04462", "0.04461", "0.04462", "0.04461", "0.04462", "0.04461",
        "0.04462", "0.04461", "0.04462", "0.04461", "0.02231",
    ],
}

MACRS_MQ: Dict[int, Dict[int, List[str]]] = {
    5: {
        1: ["0.3500", "0.2600", "0.1560", "0.1101", "0.1101", "0.0138"],
        2: ["0.2500", "0.3000", "0.1800", "0.1137", "0.1137", "0.0426"],
        3: ["0.1500", "0.3400", "0.2040", "0.1224", "0.1130", "0.0706"],
        4: ["0.0500", "0.3800", "0.2280", "0.1368", "0.1094", "0.0958"],
    },
    7: {
        1: ["0.2500", "0.2143", "0.1531", "0.1093", "0.0875", "0.0874", "0.0875", "0.0109"],
        2: ["0.1785", "0.2347", "0.1676", "0.1197", "0.0887", "0.0887", "0.0887", "0.0334"],
        3: ["0.1071", "0.2551", "0.1822", "0.1302", "0.0930", "0.0885", "0.0886", "0.0553"],
        4: ["0.0357", "0.2755", "0.1968", "0.1406", "0.1004", "0.0873", "0.0873", "0.0764"],
    },
}


# ---------------- Core Financial Primitives ----------------

def pv_factor(rate: Decimal, n: int, due: bool = False) -> Decimal:
    if n <= 0:
        return Decimal("0")
    if rate == 0:
        return Decimal(n)
    one_plus_r = Decimal("1") + rate
    factor = (Decimal("1") - (one_plus_r ** (-n))) / rate
    if due:
        factor *= one_plus_r
    return factor


def pv_annuity(pmt: Decimal, rate: Decimal, n: int, due: bool = False) -> Decimal:
    return pmt * pv_factor(rate, n, due=due)


def pv_lump(fv: Decimal, rate: Decimal, n: int) -> Decimal:
    return fv / ((Decimal("1") + rate) ** n)


def fv_lump(pv: Decimal, rate: Decimal, n: int) -> Decimal:
    return pv * ((Decimal("1") + rate) ** n)


def pmt_amort(pv: Decimal, rate: Decimal, n: int) -> Decimal:
    if n <= 0:
        raise ValueError("n must be > 0")
    if rate == 0:
        return pv / Decimal(n)
    return pv / pv_factor(rate, n, due=False)


# ---------------- Safe Exact Decimal Expression Evaluator ----------------

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def eval_decimal_expr(expr: str) -> Dict[str, Any]:
    """
    Evaluate a pure mathematical expression using exact Decimal arithmetic (safe AST walker).
    Only strips valid thousands-separator commas inside `$`-prefixed monetary literals (e.g. `$50,000`).
    Rejects ambiguous multi-zero tokens like `50,000` (without `$`) and malformed `$1,2000`.
    """
    s = expr.strip()
    # Reject malformed $ amounts with wrong comma grouping (e.g. $1,2000), without consuming arg-separator commas
    for m in re.finditer(r"\$(\d(?:,?\d)*(?:\.\d+)?)", s):
        num_part = m.group(1)
        if "," in num_part and not re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", num_part):
            raise ValueError(f"Malformed monetary literal '${num_part}'. Use standard thousands grouping like '$12,000'.")
    clean = re.sub(
        r"\$(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?!(?:,\d|\d))",
        lambda m: m.group(1).replace(",", ""),
        s,
    )
    # Reject bare multi-zero tokens like `000` from unprefixed `50,000` inside function calls
    if re.search(r"(?<![.\d])0{2,}(?![.\d])", clean):
        raise ValueError(
            f"Ambiguous thousands comma without '$' in {expr!r}. Write '$50,000' or '50000', not '50,000'."
        )

    def _due_flag(due: Any) -> bool:
        d = D(due)
        if d not in (Decimal("0"), Decimal("1")):
            raise ValueError(f"due flag must be 0 or 1, got {due!r}")
        return d == Decimal("1")

    funcs = {
        "pv_annuity": lambda pmt, r, n, due=0: pv_annuity(D(pmt), D(r), strict_int(n, "n"), _due_flag(due)),
        "pv_factor": lambda r, n, due=0: pv_factor(D(r), strict_int(n, "n"), _due_flag(due)),
        "pv_lump": lambda fv, r, n: pv_lump(D(fv), D(r), strict_int(n, "n")),
        "fv_lump": lambda pv, r, n: fv_lump(D(pv), D(r), strict_int(n, "n")),
        "pmt_amort": lambda pv, r, n: pmt_amort(D(pv), D(r), strict_int(n, "n")),
        "round2": lambda x: r2(D(x)),
        "abs": lambda x: abs(D(x)),
        "min": lambda *xs: min(D(x) for x in xs),
        "max": lambda *xs: max(D(x) for x in xs),
    }

    def _eval(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
                raise ValueError("Division by zero.")
            if isinstance(node.op, ast.Pow) and abs(right) > 500:
                raise ValueError("Exponent magnitude capped at 500")
            return _BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in funcs:
            cargs = [_eval(a) for a in node.args]
            ckwargs = {kw.arg: _eval(kw.value) for kw in node.keywords if kw.arg}
            return D(funcs[node.func.id](*cargs, **ckwargs))
        raise ValueError(f"Unsupported expression element: {ast.dump(node)}")

    _MAX_AST_NODES = 256
    _MAX_AST_DEPTH = 32

    try:
        tree = ast.parse(clean, mode="eval")
    except RecursionError as exc:
        raise ValueError(f"Expression nesting depth exceeds maximum of {_MAX_AST_DEPTH}.") from exc
    except SyntaxError as exc:
        raise ValueError(f"Invalid expression syntax in {expr!r}: {exc}") from exc

    node_count = 0
    stack: List[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        cur, depth = stack.pop()
        node_count += 1
        if node_count > _MAX_AST_NODES:
            raise ValueError(f"Expression complexity exceeds maximum of {_MAX_AST_NODES} AST nodes.")
        if depth > _MAX_AST_DEPTH:
            raise ValueError(f"Expression nesting depth exceeds maximum of {_MAX_AST_DEPTH}.")
        for child in ast.iter_child_nodes(cur):
            stack.append((child, depth + 1))

    try:
        val = _eval(tree)
        exact_str = str(val.normalize())
        rounded_val = r2(val)
    except DivisionByZero as exc:
        raise ValueError("Division by zero.") from exc
    except (InvalidOperation, Overflow) as exc:
        raise ValueError(f"Decimal arithmetic overflow or invalid operation in {expr!r}: {exc}") from exc
    return {
        "expr": expr,
        "exact": exact_str,
        "rounded_2": float(rounded_val),
        "formatted": fmt_money(val),
    }


# ---------------- Technical US GAAP, GASB, Audit & Tax Calculators ----------------

def calc_lease(
    pmt: Any,
    years: int,
    rate: Any,
    due: Any = False,
    idc: Any = 0,
    incentive: Any = 0,
    std: str = "ASC 842",
    schedule: Any = False,
) -> Dict[str, Any]:
    years = strict_int(years, "years")
    if years <= 0 or years > 1200:
        raise ValueError("years must be between 1 and 1200")
    is_due = to_bool(due)
    want_sched = to_bool(schedule)
    p = D(pmt)
    r = parse_rate(rate, name="rate")
    idc_d, inc_d = D(idc), D(incentive)

    if is_due:
        rem_n = years - 1
        f = pv_factor(r, rem_n, due=False)
        liab = r2(p * f)
        cash_comm = r2(p + idc_d - inc_d)
    else:
        rem_n = years
        f = pv_factor(r, years, due=False)
        liab = r2(p * f)
        cash_comm = r2(idc_d - inc_d)

    rou = r2(liab + cash_comm)
    je: List[Dict[str, Any]] = [{"side": "DR", "account": "Right-of-Use Lease Asset", "amount": float(rou)}]
    if cash_comm < 0:
        je.append({"side": "DR", "account": "Cash", "amount": float(abs(cash_comm))})
    if liab > 0:
        je.append({"side": "CR", "account": "Lease Liability", "amount": float(liab)})
    if cash_comm > 0:
        je.append({"side": "CR", "account": "Cash", "amount": float(cash_comm)})

    out: Dict[str, Any] = {
        "standard": std,
        "annuity_type": "annuity_due" if is_due else "ordinary_annuity",
        "pv_periods_in_liability": rem_n,
        "rate_decimal": str(r),
        "pv_factor": str(f.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
        "lease_liability": float(liab),
        "net_cash_at_commencement": float(cash_comm),
        "rou_asset": float(rou),
        "formatted_rou_asset": fmt_money(rou),
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }
    if want_sched:
        rows = []
        bal = liab
        for yr in range(1, rem_n + 1):
            interest = r2(bal * r)
            principal = r2(p - interest) if yr < rem_n else bal
            end_bal = r2(bal - principal)
            rows.append({
                "period": yr,
                "beg_liability": float(bal),
                "interest": float(interest),
                "principal": float(principal),
                "payment": float(r2(interest + principal)),
                "end_liability": float(end_bal),
            })
            bal = end_bal
        out["amortization_schedule"] = rows
    return out


def calc_sbita(
    pmt: Any,
    years: int,
    rate: Any,
    prelim: Any = 0,
    impl: Any = 0,
    training: Any = 0,
) -> Dict[str, Any]:
    years = strict_int(years, "years")
    if years <= 0 or years > 1200:
        raise ValueError("years must be between 1 and 1200")
    p = D(pmt)
    r = parse_rate(rate, name="rate")
    prelim_d, impl_d, train_d = D(prelim), D(impl), D(training)

    f = pv_factor(r, years, due=False)
    sub_liab = r2(p * f)
    sub_asset = r2(sub_liab + impl_d)
    expensed = r2(prelim_d + train_d)
    cash_paid = r2(prelim_d + impl_d + train_d)

    je = [{"side": "DR", "account": "Subscription Asset", "amount": float(sub_asset)}]
    if expensed > 0:
        je.append({"side": "DR", "account": "IT Project & Training Expense", "amount": float(expensed)})
    je.append({"side": "CR", "account": "Subscription Liability", "amount": float(sub_liab)})
    if cash_paid > 0:
        je.append({"side": "CR", "account": "Cash", "amount": float(cash_paid)})

    return {
        "standard": "GASB 96",
        "pv_factor": str(f.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
        "subscription_liability": float(sub_liab),
        "capitalized_impl_costs": float(r2(impl_d)),
        "expensed_prelim_and_training": float(expensed),
        "subscription_asset": float(sub_asset),
        "formatted_subscription_asset": fmt_money(sub_asset),
        "cash_paid": float(cash_paid),
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


def calc_bond(
    face: Any,
    stated_rate: Any,
    market_rate: Any,
    years: int,
    freq: int = 2,
    period: int = 1,
    issue_price: Optional[Any] = None,
) -> Dict[str, Any]:
    years = strict_int(years, "years")
    freq = strict_int(freq, "freq")
    period = strict_int(period, "period")
    if years <= 0 or freq <= 0:
        raise ValueError("years and freq must be > 0")
    n = years * freq
    if n > 1200:
        raise ValueError(f"total periods (years * freq = {n}) exceeds maximum of 1200")
    if period < 1 or period > n:
        raise ValueError(f"period {period} out of range 1..{n} (years * freq)")

    fv = D(face)
    rs = parse_rate(stated_rate, name="stated_rate")
    rm = parse_rate(market_rate, name="market_rate")
    rs_p = rs / Decimal(freq)
    rm_p = rm / Decimal(freq)

    coupon = r2(fv * rs_p)
    if issue_price is not None:
        price = r2(D(issue_price))
        if (
            (rs < rm and price > fv)
            or (rs > rm and price < fv)
            or (rs == rm and price != fv)
        ):
            raise ValueError(
                f"issue_price ({fmt_money(price)}) contradicts the stated_rate ({rs}) vs. "
                f"market_rate ({rm}) yield direction relative to face value ({fmt_money(fv)})."
            )
    else:
        price = r2(pv_lump(fv, rm_p, n) + pv_annuity(coupon, rm_p, n))

    is_discount = price < fv
    cv = price
    int_exp = Decimal("0")
    signed_amort = Decimal("0")
    amort = Decimal("0")
    for k in range(1, period + 1):
        if k == n:
            # Final period clears remaining unamortized discount/premium to reach exact face value
            signed_amort = r2(fv - cv)
            amort = abs(signed_amort)
            int_exp = r2(coupon + signed_amort)
            cv = fv
        else:
            int_exp = r2(cv * rm_p)
            signed_amort = r2(int_exp - coupon)
            amort = abs(signed_amort)
            cv = r2(cv + signed_amort)

    if signed_amort > 0:
        je = [
            {"side": "DR", "account": "Interest Expense", "amount": float(int_exp)},
            {"side": "CR", "account": "Discount on Bonds Payable", "amount": float(amort)},
            {"side": "CR", "account": "Cash", "amount": float(coupon)},
        ]
    elif signed_amort < 0:
        je = [
            {"side": "DR", "account": "Interest Expense", "amount": float(int_exp)},
            {"side": "DR", "account": "Premium on Bonds Payable", "amount": float(amort)},
            {"side": "CR", "account": "Cash", "amount": float(coupon)},
        ]
    else:
        je = [
            {"side": "DR", "account": "Interest Expense", "amount": float(int_exp)},
            {"side": "CR", "account": "Cash", "amount": float(coupon)},
        ]

    return {
        "standard": "ASC 835-30",
        "issue_price": float(price),
        "discount_or_premium": "discount" if is_discount else ("premium" if price > fv else "par"),
        "period": period,
        "total_periods": n,
        "coupon_cash": float(coupon),
        "interest_expense": float(int_exp),
        "formatted_interest_expense": fmt_money(int_exp),
        "amortization": float(amort),
        "ending_carrying_value": float(cv),
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


def calc_macrs(cost: Any, recovery_years: int, year: int, convention: str = "HY", quarter: int = 1) -> Dict[str, Any]:
    c = D(cost)
    recovery_years = strict_int(recovery_years, "recovery_years")
    year = strict_int(year, "year")
    quarter = strict_int(quarter, "quarter")
    conv = convention.upper()
    if conv == "HY":
        if recovery_years not in MACRS_HY:
            raise ValueError(f"Unsupported HY recovery period: {recovery_years}")
        tbl = MACRS_HY[recovery_years]
    elif conv == "MQ":
        if recovery_years not in MACRS_MQ or quarter not in MACRS_MQ[recovery_years]:
            raise ValueError(f"Unsupported MQ table for {recovery_years}-yr Q{quarter}")
        tbl = MACRS_MQ[recovery_years][quarter]
    else:
        raise ValueError("convention must be HY or MQ")

    if year < 1 or year > len(tbl):
        raise ValueError(f"year {year} out of range 1..{len(tbl)}")

    pct = D(tbl[year - 1])
    depr = r2(c * pct)
    return {
        "standard": "IRS Pub. 946 (IRC § 168)",
        "cost": float(r2(c)),
        "recovery_years": recovery_years,
        "convention": conv,
        "year": year,
        "rate_decimal": str(pct),
        "rate_percent": f"{pct * Decimal('100'):.3f}%",
        "depreciation": float(depr),
        "formatted_depreciation": fmt_money(depr),
    }


def calc_gasb34(
    fund_change: Any,
    cap_outlay: Any = 0,
    depr: Any = 0,
    bond_proceeds: Any = 0,
    principal_repaid: Any = 0,
    unavail_rev_delta: Any = 0,
    other_adj: Any = 0,
) -> Dict[str, Any]:
    fc, co, dp = D(fund_change), D(cap_outlay), D(depr)
    bp, pr, ur, oa = D(bond_proceeds), D(principal_repaid), D(unavail_rev_delta), D(other_adj)

    gw = r2(fc + co - dp - bp + pr + ur + oa)
    return {
        "standard": "GASB 34",
        "steps": [
            {"item": "Net change in governmental fund balances", "signed": float(r2(fc))},
            {"item": "+ Capital outlays (asset in GW, expenditure in fund)", "signed": float(r2(co))},
            {"item": "- Depreciation expense (expense in GW, not in fund)", "signed": float(r2(-dp))},
            {"item": "- Bond proceeds (liability in GW, OFS in fund)", "signed": float(r2(-bp))},
            {"item": "+ Debt principal repaid (reduces liability in GW)", "signed": float(r2(pr))},
            {"item": "+/- Change in unavailable tax deferred inflows", "signed": float(r2(ur))},
        ] + ([{"item": "+/- Other full-accrual adjustments", "signed": float(r2(oa))}] if oa != 0 else []),
        "gw_change_in_net_position": float(gw),
        "formatted": fmt_money(gw),
    }


def calc_asc230(
    net_income: Any,
    depr: Any = 0,
    gain_sale: Any = 0,
    loss_sale: Any = 0,
    ar_delta: Any = 0,
    inv_delta: Any = 0,
    prepaid_delta: Any = 0,
    ap_delta: Any = 0,
    accrued_delta: Any = 0,
) -> Dict[str, Any]:
    ni = D(net_income)
    cfo = r2(
        ni + D(depr) - D(gain_sale) + D(loss_sale)
        - D(ar_delta) - D(inv_delta) - D(prepaid_delta)
        + D(ap_delta) + D(accrued_delta)
    )
    return {
        "standard": "ASC 230",
        "operating_cash_flow": float(cfo),
        "formatted": fmt_money(cfo),
    }


def calc_gasb_tax(gross_levy: Any, allowance: Any, collected_fy: Any, collected_60d: Any) -> Dict[str, Any]:
    gl, al, cfy, c60 = D(gross_levy), D(allowance), D(collected_fy), D(collected_60d)
    rem_rec = r2(gl - cfy)
    net_rec = r2(rem_rec - al)
    rev = r2(cfy + c60)
    def_in = r2(net_rec - c60)
    je = [
        {"side": "DR", "account": "Cash", "amount": float(r2(cfy))},
        {"side": "DR", "account": "Taxes Receivable", "amount": float(rem_rec)},
        {"side": "CR", "account": "Allowance for Uncollectible Taxes", "amount": float(r2(al))},
        {"side": "CR", "account": "Property Tax Revenue", "amount": float(rev)},
        {"side": "CR", "account": "Deferred Inflows of Resources - Unavailable Revenue", "amount": float(def_in)},
    ]
    return {
        "standard": "GASB 33 (60-Day Availability Rule)",
        "taxes_receivable_gross": float(rem_rec),
        "taxes_receivable_net": float(net_rec),
        "property_tax_revenue": float(rev),
        "deferred_inflows_unavailable": float(def_in),
        "formatted_deferred_inflows": fmt_money(def_in),
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


def calc_bank_recon(
    bank_bal: Any,
    book_bal: Any,
    dit: Any = 0,
    osc: Any = 0,
    bank_fee: Any = 0,
    unrecorded_deposit: Any = 0,
    chk_bank: Any = 0,
    chk_book: Any = 0,
) -> Dict[str, Any]:
    bb, gl = D(bank_bal), D(book_bal)
    dit_d, osc_d = D(dit), D(osc)
    fee_d, dep_d = D(bank_fee), D(unrecorded_deposit)
    chk_adj = r2(D(chk_book) - D(chk_bank))

    adj_bank = r2(bb + dit_d - osc_d)
    adj_book = r2(gl - fee_d + dep_d + chk_adj)
    diff = r2(adj_bank - adj_book)

    net_cash = r2(dep_d + chk_adj - fee_d)
    je: List[Dict[str, Any]] = []
    if net_cash > 0:
        je.append({"side": "DR", "account": "Cash", "amount": float(net_cash)})
    if fee_d > 0:
        je.append({"side": "DR", "account": "Bank Service Fee Expense", "amount": float(r2(fee_d))})
    if chk_adj < 0:
        je.append({"side": "DR", "account": "Accounts Payable / Operating Expenditures", "amount": float(abs(chk_adj))})
    if net_cash < 0:
        je.append({"side": "CR", "account": "Cash", "amount": float(abs(net_cash))})
    if dep_d > 0:
        je.append({"side": "CR", "account": "Direct Deposit / State Aid Revenue", "amount": float(r2(dep_d))})
    if chk_adj > 0:
        je.append({"side": "CR", "account": "Accounts Payable / Operating Expenditures", "amount": float(chk_adj)})

    return {
        "standard": "AU-C 500",
        "adjusted_bank_balance": float(adj_bank),
        "adjusted_book_balance": float(adj_book),
        "reconciled": diff == Decimal("0.00"),
        "difference": float(diff),
        "formatted_true_cash": fmt_money(adj_bank),
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


def calc_cecl(buckets: List[Dict[str, Any]], unadj_bal: Any, unadj_side: str = "credit") -> Dict[str, Any]:
    req_allow = Decimal("0")
    breakdown = []
    for b in buckets:
        amt = D(b["amount"])
        rate = parse_rate(b["rate"], name="bucket.rate")
        loss = r2(amt * rate)
        req_allow += loss
        breakdown.append({"amount": float(r2(amt)), "rate": str(rate), "expected_loss": float(loss)})
    req_allow = r2(req_allow)
    ub = r2(D(unadj_bal))
    adj = r2(req_allow + ub) if unadj_side.lower().startswith("d") else r2(req_allow - ub)
    if adj > 0:
        je = [
            {"side": "DR", "account": "Credit Loss Expense", "amount": float(adj)},
            {"side": "CR", "account": "Allowance for Credit Losses", "amount": float(adj)},
        ]
    elif adj < 0:
        je = [
            {"side": "DR", "account": "Allowance for Credit Losses (Recovery)", "amount": float(abs(adj))},
            {"side": "CR", "account": "Credit Loss Expense (Recovery)", "amount": float(abs(adj))},
        ]
    else:
        je = []
    return {
        "standard": "ASC 326 (CECL)",
        "breakdown": breakdown,
        "required_ending_allowance": float(req_allow),
        "credit_loss_expense_adjustment": float(adj),
        "formatted": fmt_money(adj),
        "journal_entry": je,
        "je_check": check_journal_entry(je) if je else {"dr_total": 0.0, "cr_total": 0.0, "balanced": True, "difference": 0.0, "warnings": []},
    }


# ---------------- 2025 & 2026 Form 1040 Ordinary Bracket Tables ----------------
STD_DED = {
    2025: {"single": Decimal("15750"), "mfs": Decimal("15750"), "hoh": Decimal("23625"), "mfj": Decimal("31500")},
    2026: {"single": Decimal("16100"), "mfs": Decimal("16100"), "hoh": Decimal("24150"), "mfj": Decimal("32200")},
}

# IRC § 63(f) Regular Additional Standard Deduction per eligible individual age 65+ (Rev. Proc. 2024-40 / 2025-32)
ADDITIONAL_STD_DED_65 = {
    2025: {"single": Decimal("2000"), "hoh": Decimal("2000"), "mfj": Decimal("1600"), "mfs": Decimal("1600")},
    2026: {"single": Decimal("2050"), "hoh": Decimal("2050"), "mfj": Decimal("1650"), "mfs": Decimal("1650")},
}

ORD_BRACKETS = {
    2025: {
        "single": [
            ("11925", "0.10"), ("48475", "0.12"), ("103350", "0.22"), ("197300", "0.24"),
            ("250525", "0.32"), ("626350", "0.35"), ("999999999999", "0.37"),
        ],
        "mfj": [
            ("23850", "0.10"), ("96950", "0.12"), ("206700", "0.22"), ("394600", "0.24"),
            ("501050", "0.32"), ("751600", "0.35"), ("999999999999", "0.37"),
        ],
        "hoh": [
            ("17000", "0.10"), ("64850", "0.12"), ("103350", "0.22"), ("197300", "0.24"),
            ("250500", "0.32"), ("626350", "0.35"), ("999999999999", "0.37"),
        ],
        "mfs": [
            ("11925", "0.10"), ("48475", "0.12"), ("103350", "0.22"), ("197300", "0.24"),
            ("250525", "0.32"), ("375800", "0.35"), ("999999999999", "0.37"),
        ],
    },
    2026: {
        "single": [
            ("12400", "0.10"), ("50400", "0.12"), ("105700", "0.22"), ("201775", "0.24"),
            ("256225", "0.32"), ("640600", "0.35"), ("999999999999", "0.37"),
        ],
        "mfj": [
            ("24800", "0.10"), ("100800", "0.12"), ("211400", "0.22"), ("403550", "0.24"),
            ("512450", "0.32"), ("768700", "0.35"), ("999999999999", "0.37"),
        ],
        "hoh": [
            ("17700", "0.10"), ("67450", "0.12"), ("105700", "0.22"), ("201750", "0.24"),
            ("256200", "0.32"), ("640600", "0.35"), ("999999999999", "0.37"),
        ],
        "mfs": [
            ("12400", "0.10"), ("50400", "0.12"), ("105700", "0.22"), ("201775", "0.24"),
            ("256225", "0.32"), ("384350", "0.35"), ("999999999999", "0.37"),
        ],
    },
}


def calc_tax1040(
    taxable_income: Any = None,
    agi: Any = None,
    year: int = 2026,
    status: str = "single",
    itemized_other: Any = 0,
    salt_paid: Any = 0,
    qbi_deduction: Any = 0,
    mortgage_interest: Optional[Any] = None,
    mortgage_acquisition_debt: Optional[Any] = None,
    strict_scope: Any = False,
    irs_form_rounding: Any = False,
    seniors_65_plus: int = 0,
    charitable_cash: Any = 0,
    apply_irc_68: Any = False,
) -> Dict[str, Any]:
    """
    2025/2026 Federal Form 1040 ORDINARY INCOME bracket tax, standard vs. itemized deduction, SALT cap,
    IRC § 163(h)(3)(F) mortgage acquisition debt proration, OBBBA enhanced senior deduction (IRC § 151(d)(5)(C)),
    2026 OBBBA charitable rules (IRC § 170(p) $1k/$2k non-itemizer & 0.5% AGI itemizer floor),
    and optional TY2026+ IRC § 68 35%-bracket itemized deduction cap (`apply_irc_68=True`).
    Requires either `taxable_income` or `agi`. Does NOT compute LTCG/qualified dividend rates, AMT, NIIT, SE tax, credits, or state tax.
    """
    if taxable_income is None and agi is None:
        raise ValueError("Provide either 'taxable_income' or 'agi'.")
    year = strict_int(year, "year")
    st = status.lower().strip()
    if year not in ORD_BRACKETS or st not in ORD_BRACKETS[year]:
        raise ValueError(f"Unsupported year={year} / status={status}")

    seniors = strict_int(seniors_65_plus, "seniors_65_plus")
    max_seniors = 2 if st == "mfj" else 1
    if seniors < 0 or seniors > max_seniors:
        raise ValueError(f"seniors_65_plus must be between 0 and {max_seniors} for filing status '{st}' (got {seniors}).")
    char_cash = r2(D(charitable_cash))
    if char_cash < Decimal("0.00"):
        raise ValueError("charitable_cash cannot be negative")

    use_strict_scope = to_bool(strict_scope)
    use_irs_round = to_bool(irs_form_rounding)
    use_apply_irc_68 = to_bool(apply_irc_68)

    scope_limitations = (
        "Computes federal ordinary-income bracket tax, standard vs. itemized deduction, SALT cap, "
        "IRC § 163(h)(3)(F) mortgage interest cap, OBBBA senior bonus deduction (IRC § 151(d)(5)(C)), "
        "and 2026 OBBBA charitable rules (IRC § 170(p) & 0.5% AGI floor). "
        + (
            "Applies TY2026+ OBBBA IRC § 68 (2/37ths 35%-cap itemized limitation). "
            if use_apply_irc_68
            else "Excludes the 2026 OBBBA 35%-bracket itemized-deduction benefit cap for 37%-bracket filers (IRC § 68) unless apply_irc_68=true; "
        )
        + "Excludes preferential LTCG/qualified dividend rates, AMT, NIIT (3.8%), Additional Medicare (0.9%), "
        "Schedule SE self-employment tax, tax credits (CTC/EITC), and state/local taxes."
    )

    if taxable_income is not None and agi is None and (seniors > 0 or char_cash > Decimal("0.00")):
        return {
            "status": "NEEDS_FACTS",
            "missing_facts": ["agi"],
            "standard": f"OBBBA IRC § 151(d)(5)(C) / § 170 ({year}, {st.upper()})",
            "error": (
                "NEEDS_FACTS: Supply `agi` (not just `taxable_income`) when `seniors_65_plus > 0` or "
                "`charitable_cash > 0` so the OBBBA senior MAGI phaseout ($75k/$150k) and 2026 charitable "
                "0.5% AGI floor can be computed accurately."
            ),
            "scope_limitations": scope_limitations,
        }

    # IRC § 163(h)(3)(F): Home mortgage acquisition debt cap ($750,000; $375,000 MFS)
    allowed_mortgage_interest = Decimal("0.00")
    mortgage_debt_cap = Decimal("375000.00") if st == "mfs" else Decimal("750000.00")
    mortgage_prorated = False
    if mortgage_interest is not None:
        mort_int = r2(D(mortgage_interest))
        if mort_int < Decimal("0.00"):
            raise ValueError("mortgage_interest cannot be negative")
        if mort_int > Decimal("0.00"):
            if mortgage_acquisition_debt is None:
                return {
                    "status": "NEEDS_FACTS",
                    "missing_facts": ["mortgage_acquisition_debt"],
                    "standard": f"IRC § 163(h)(3)(F) ({year}, {st.upper()})",
                    "acquisition_debt_limit": float(mortgage_debt_cap),
                    "mortgage_interest": float(mort_int),
                    "error": (
                        "NEEDS_FACTS: Supply mortgage_acquisition_debt (average mortgage principal balance) "
                        "to verify the IRC § 163(h)(3)(F) $750,000 ($375,000 MFS) acquisition debt cap "
                        "before deducting mortgage interest."
                    ),
                    "scope_limitations": scope_limitations,
                }
            debt = r2(D(mortgage_acquisition_debt))
            if debt <= Decimal("0.00"):
                raise ValueError("mortgage_acquisition_debt must be > 0 when mortgage_interest > 0")
            if debt > mortgage_debt_cap:
                allowed_mortgage_interest = r2(mort_int * (mortgage_debt_cap / debt))
                mortgage_prorated = True
            else:
                allowed_mortgage_interest = mort_int

    base_std_ded = STD_DED[year][st]
    addl_std_65 = r2(ADDITIONAL_STD_DED_65[year][st] * Decimal(seniors))
    std_ded = r2(base_std_ded + addl_std_65)
    salt_allowed = Decimal("0")
    deduction_used = Decimal("0")
    ded_type = "direct_taxable_income"
    senior_bonus_ded = Decimal("0.00")
    senior_mfs_note: Optional[str] = None
    charitable_deduction_used = Decimal("0.00")
    charitable_floor_disallowed = Decimal("0.00")
    non_itemizer_charity_used = Decimal("0.00")
    irc_68_applied = False
    irc_68_haircut_applied = Decimal("0.00")
    irc_68_warning: Optional[str] = None
    irc_68_estimated_haircut: Optional[Decimal] = None
    irc_68_estimated_tax_impact: Optional[Decimal] = None
    thresh_37 = D(ORD_BRACKETS[year][st][-2][0])

    if taxable_income is not None:
        ti = max(Decimal("0"), r2(D(taxable_income)))
    else:
        agi_d = D(agi)
        # OBBBA Enhanced Senior Bonus Deduction (IRC § 151(d)(5)(C), TY2025-2028)
        # $6,000 per eligible individual age 65+, reduced by 6% of MAGI over $75,000 ($150,000 MFJ); MFS ineligible.
        if seniors > 0:
            if st == "mfs":
                senior_mfs_note = (
                    "Married Filing Separately (MFS) filers are statutorily ineligible for the OBBBA "
                    "$6,000 enhanced senior bonus deduction (IRC § 151(d)(5)(C) joint-return requirement); "
                    "only the regular IRC § 63(f) additional standard deduction applies."
                )
            else:
                s_thresh = Decimal("150000") if st == "mfj" else Decimal("75000")
                per_senior_red = r2(max(Decimal("0"), agi_d - s_thresh) * Decimal("0.06"))
                per_senior_allowed = max(Decimal("0.00"), Decimal("6000.00") - per_senior_red)
                senior_bonus_ded = r2(per_senior_allowed * Decimal(seniors))

        # OBBBA SALT Cap ($40,000 TY25 / $40,400 TY26; 30% phaseout over $500k/$505k down to $10k; half for MFS)
        base_cap = Decimal("40400") if year >= 2026 else Decimal("40000")
        floor_cap = Decimal("10000")
        phase_thresh = Decimal("505000") if year >= 2026 else Decimal("500000")
        if st == "mfs":
            base_cap /= Decimal("2")
            floor_cap /= Decimal("2")
            phase_thresh /= Decimal("2")
        excess = max(Decimal("0"), agi_d - phase_thresh)
        eff_salt_cap = max(floor_cap, base_cap - r2(excess * Decimal("0.30")))
        salt_allowed = min(D(salt_paid), eff_salt_cap)

        # 2026+ OBBBA Charitable Rules: IRC § 170(p) non-itemizer ($1k/$2k) & 0.5% AGI itemizer floor
        if year >= 2026:
            non_item_cap = Decimal("2000.00") if st == "mfj" else Decimal("1000.00")
            non_item_charity = min(char_cash, non_item_cap)
            agi_floor = r2(max(Decimal("0"), agi_d) * Decimal("0.005"))
            itemized_charity = max(Decimal("0.00"), r2(char_cash - agi_floor))
            charity_floor_lost = r2(char_cash - itemized_charity)
        else:
            non_item_charity = Decimal("0.00")
            itemized_charity = char_cash
            charity_floor_lost = Decimal("0.00")

        gross_itemized = r2(D(itemized_other) + salt_allowed + allowed_mortgage_interest + itemized_charity)
        std_package = r2(std_ded + non_item_charity)
        pre_itemized_ti = max(Decimal("0.00"), r2(agi_d - D(qbi_deduction) - senior_bonus_ded))

        if year >= 2026 and use_apply_irc_68:
            ti_in_37_pre_cap = max(Decimal("0.00"), pre_itemized_ti - thresh_37)
            itemized_in_37 = min(gross_itemized, ti_in_37_pre_cap)
            potential_haircut = (
                r2((Decimal("2") / Decimal("37")) * itemized_in_37)
                if itemized_in_37 > Decimal("0.00")
                else Decimal("0.00")
            )
            net_itemized = r2(gross_itemized - potential_haircut)
            if net_itemized > std_package:
                deduction_used = net_itemized
                ded_type = "itemized"
                charitable_deduction_used = itemized_charity
                charitable_floor_disallowed = charity_floor_lost
                if potential_haircut > Decimal("0.00"):
                    irc_68_applied = True
                    irc_68_haircut_applied = potential_haircut
                    irc_68_estimated_haircut = potential_haircut
                    irc_68_estimated_tax_impact = r2(itemized_in_37 * Decimal("0.02"))
            else:
                deduction_used = std_ded
                ded_type = "standard"
                non_itemizer_charity_used = non_item_charity
                charitable_deduction_used = non_item_charity
            ti = max(
                Decimal("0"),
                r2(agi_d - deduction_used - non_itemizer_charity_used - D(qbi_deduction) - senior_bonus_ded),
            )
        else:
            if gross_itemized > std_package:
                deduction_used = gross_itemized
                ded_type = "itemized"
                charitable_deduction_used = itemized_charity
                charitable_floor_disallowed = charity_floor_lost
            else:
                deduction_used = std_ded
                ded_type = "standard"
                non_itemizer_charity_used = non_item_charity
                charitable_deduction_used = non_item_charity
            ti = max(
                Decimal("0"),
                r2(agi_d - deduction_used - non_itemizer_charity_used - D(qbi_deduction) - senior_bonus_ded),
            )

            # TY2026+ OBBBA IRC § 68 35%-cap itemized-deduction warning / strict_scope refusal
            if year >= 2026 and ded_type == "itemized":
                if ti > thresh_37 or pre_itemized_ti > thresh_37:
                    ti_in_37_pre_cap = max(Decimal("0.00"), pre_itemized_ti - thresh_37)
                    itemized_in_37 = min(deduction_used, ti_in_37_pre_cap)
                    irc_68_estimated_haircut = r2((Decimal("2") / Decimal("37")) * itemized_in_37)
                    irc_68_estimated_tax_impact = r2(itemized_in_37 * Decimal("0.02"))
                    irc_68_warning = (
                        f"TY{year} OBBBA IRC § 68 applies: itemized deductions ({fmt_money(deduction_used)}) "
                        f"for a 37%-bracket filer (above {fmt_money(thresh_37)} {st.upper()}) are reduced by 2/37ths "
                        f"(35% benefit cap; est. deduction haircut {fmt_money(irc_68_estimated_haircut)}, "
                        f"est. tax understatement {fmt_money(irc_68_estimated_tax_impact)}). "
                        "Pass apply_irc_68=true to apply the exact IRC § 68 limitation."
                    )
                    if use_strict_scope:
                        return {
                            "status": "OUT_OF_SCOPE",
                            "standard": f"IRC § 68 OBBBA 35%-Cap Itemized Limitation ({year}, {st.upper()})",
                            "taxable_income_pre_irc_68": float(ti),
                            "itemized_deductions": float(deduction_used),
                            "bracket_37_threshold": float(thresh_37),
                            "irc_68_estimated_haircut": float(irc_68_estimated_haircut),
                            "irc_68_estimated_tax_impact": float(irc_68_estimated_tax_impact),
                            "irc_68_obbba_warning": irc_68_warning,
                            "error": f"OUT_OF_SCOPE: {irc_68_warning}",
                            "scope_limitations": scope_limitations,
                        }

    # Optional IRS Form 1040 Tax Table (IRC § 3) midpoint lookup for 0 < taxable_income < $100,000
    tax_table_midpoint: Optional[Decimal] = None
    tax_comp_method = "exact_brackets"
    if use_irs_round:
        if ti == Decimal("0"):
            eval_ti = Decimal("0")
            tax_comp_method = "irs_tax_table_irc_sec_3"
        elif ti < Decimal("100000"):
            tax_comp_method = "irs_tax_table_irc_sec_3"
            if ti < Decimal("5"):
                tax_table_midpoint = Decimal("0")
            elif ti < Decimal("15"):
                tax_table_midpoint = Decimal("10")
            elif ti < Decimal("25"):
                tax_table_midpoint = Decimal("20")
            elif ti < Decimal("3000"):
                tax_table_midpoint = Decimal(int(ti // Decimal("25")) * 25) + Decimal("12.50")
            else:
                tax_table_midpoint = Decimal(int(ti // Decimal("50")) * 50 + 25)
            eval_ti = tax_table_midpoint
        else:
            tax_comp_method = "irs_tax_computation_worksheet"
            eval_ti = ti
    else:
        eval_ti = ti

    tax = Decimal("0")
    raw_tax = Decimal("0")
    prev = Decimal("0")
    marginal = Decimal("0")
    layers = []
    for upper_s, rate_s in ORD_BRACKETS[year][st]:
        upper = D(upper_s)
        rate = D(rate_s)
        if eval_ti <= prev:
            break
        slice_amt = min(eval_ti, upper) - prev
        exact_layer = slice_amt * rate
        layer_tax = r2(exact_layer)
        raw_tax += exact_layer
        tax += layer_tax
        marginal = rate
        layers.append({"rate": f"{rate*100:.0f}%", "income_in_bracket": float(r2(slice_amt)), "tax": float(layer_tax)})
        prev = upper

    if use_irs_round and Decimal("0") < ti < Decimal("100000"):
        tax = raw_tax.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(CENT)
    else:
        tax = r2(tax)
    eff_rate = r2((tax / ti) * Decimal("100")) if ti > 0 else Decimal("0")
    out: Dict[str, Any] = {
        "standard": f"IRC § 1 / Form 1040 Ordinary Tax ({year}, {st.upper()})",
        "table_vintage": "IRS Rev. Proc. 2024-40 / 2025-32 & OBBBA 2025-2026 statutory tables",
        "scope_limitations": scope_limitations,
        "taxable_income": float(ti),
        "deduction_type": ded_type,
        "deduction_used": float(deduction_used),
        "salt_allowed": float(salt_allowed),
        "allowed_mortgage_interest": float(allowed_mortgage_interest),
        "irs_form_rounding": use_irs_round,
        "tax_computation_method": tax_comp_method,
        "ordinary_income_tax": float(tax),
        "formatted_ordinary_tax": fmt_money(tax),
        "marginal_rate": f"{marginal*100:.0f}%",
        "effective_rate": f"{eff_rate:.2f}%",
        "brackets": layers,
    }
    if mortgage_interest is not None:
        out["mortgage_debt_cap"] = float(mortgage_debt_cap)
        out["mortgage_interest_prorated"] = mortgage_prorated
    if seniors > 0:
        out["seniors_65_plus"] = seniors
        out["additional_std_deduction_65"] = float(addl_std_65)
        out["obbba_senior_bonus_deduction"] = float(senior_bonus_ded)
        if senior_mfs_note is not None:
            out["senior_deduction_note"] = senior_mfs_note
    if char_cash > Decimal("0.00"):
        out["charitable_cash_paid"] = float(char_cash)
        out["charitable_deduction_used"] = float(charitable_deduction_used)
        out["non_itemizer_charitable_deduction"] = float(non_itemizer_charity_used)
        out["charitable_agi_floor_disallowed"] = float(charitable_floor_disallowed)
    if tax_table_midpoint is not None:
        out["tax_table_midpoint"] = float(tax_table_midpoint)
    if irc_68_applied:
        out["irc_68_applied"] = True
        out["irc_68_haircut_applied"] = float(irc_68_haircut_applied)
        out["irc_68_estimated_haircut"] = float(irc_68_estimated_haircut)  # type: ignore[arg-type]
        out["irc_68_estimated_tax_impact"] = float(irc_68_estimated_tax_impact)  # type: ignore[arg-type]
    elif irc_68_warning is not None:
        out["irc_68_obbba_warning"] = irc_68_warning
        out["irc_68_estimated_haircut"] = float(irc_68_estimated_haircut)  # type: ignore[arg-type]
        out["irc_68_estimated_tax_impact"] = float(irc_68_estimated_tax_impact)  # type: ignore[arg-type]
    return out


# ---------------- Institutional Technical GAAP & Single Audit Calculators ----------------

def calc_asc805_ppa(
    purchase_price: Any,
    fair_value_assets: Any,
    assumed_liabilities: Any,
    acquisition_fees: Any = 0,
    nci_fair_value: Any = 0,
    prior_equity_fv: Any = 0,
) -> Dict[str, Any]:
    pp = r2(D(purchase_price))
    fva = r2(D(fair_value_assets))
    liab = r2(D(assumed_liabilities))
    fees = r2(D(acquisition_fees))
    nci = r2(D(nci_fair_value))
    prior = r2(D(prior_equity_fv))

    net_ident = r2(fva - liab)
    total_consid = r2(pp + nci + prior)
    diff = r2(total_consid - net_ident)
    goodwill = diff if diff > 0 else Decimal("0.00")
    bargain_gain = abs(diff) if diff < 0 else Decimal("0.00")

    je: List[Dict[str, Any]] = [
        {"side": "DR", "account": "Identifiable Assets Acquired (at Fair Value)", "amount": float(fva)},
    ]
    if goodwill > 0:
        je.append({"side": "DR", "account": "Goodwill", "amount": float(goodwill)})
    if fees > 0:
        je.append({"side": "DR", "account": "Acquisition-Related Fees Expense", "amount": float(fees)})
    if liab > 0:
        je.append({"side": "CR", "account": "Liabilities Assumed (at Fair Value)", "amount": float(liab)})
    if nci > 0:
        je.append({"side": "CR", "account": "Noncontrolling Interest", "amount": float(nci)})
    if prior > 0:
        je.append({"side": "CR", "account": "Previously Held Equity Interest", "amount": float(prior)})
    if bargain_gain > 0:
        je.append({"side": "CR", "account": "Gain on Bargain Purchase", "amount": float(bargain_gain)})
    total_cash = r2(pp + fees)
    if total_cash > 0:
        je.append({"side": "CR", "account": "Cash / Consideration Transferred", "amount": float(total_cash)})

    return {
        "standard": "ASC 805 (Business Combinations)",
        "purchase_price": float(pp),
        "net_identifiable_assets": float(net_ident),
        "goodwill": float(goodwill),
        "bargain_purchase_gain": float(bargain_gain),
        "acquisition_fees_expensed": float(fees),
        "formatted_goodwill": fmt_money(goodwill),
        "note": "Per ASC 805-10-25-23, acquisition-related legal/advisory fees are expensed immediately, never capitalized into Goodwill.",
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


def calc_asc740_tax(
    pretax_book_income: Any,
    statutory_rate: Any = "0.21",
    perm_favorable: Any = 0,
    perm_unfavorable: Any = 0,
    temp_taxable: Any = 0,
    temp_deductible: Any = 0,
    valuation_allowance_change: Any = 0,
) -> Dict[str, Any]:
    """
    ASC 740 Income Tax Provision: handles pretax income OR loss, NOL carryforward DTAs,
    originating (+ ) AND reversing (-) temporary differences, and valuation allowance changes.
    Guarantees exact Dr == Cr tie-out across all signs.
    """
    pbi = r2(D(pretax_book_income))
    rate = parse_rate(statutory_rate, name="statutory_rate")
    pf, pu = r2(D(perm_favorable)), r2(D(perm_unfavorable))
    tt, td = r2(D(temp_taxable)), r2(D(temp_deductible))
    va = r2(D(valuation_allowance_change))

    taxable_inc = r2(pbi - pf + pu - tt + td)
    curr_tax = r2(max(Decimal("0.00"), taxable_inc) * rate)
    nol_generated = r2(max(Decimal("0.00"), -taxable_inc))
    nol_dta_inc = r2(nol_generated * rate)

    dtl_delta = r2(tt * rate)  # + increases DTL (CR), - reverses DTL (DR)
    dta_delta = r2(td * rate)  # + increases DTA (DR), - reverses DTA (CR)

    def_tax_exp = r2(dtl_delta - dta_delta - nol_dta_inc + va)
    tot_tax_exp = r2(curr_tax + def_tax_exp)
    etr = r2((tot_tax_exp / pbi) * Decimal("100")) if pbi != 0 else Decimal("0.00")

    je: List[Dict[str, Any]] = []
    if tot_tax_exp > 0:
        je.append({"side": "DR", "account": "Income Tax Expense", "amount": float(tot_tax_exp)})
    elif tot_tax_exp < 0:
        je.append({"side": "CR", "account": "Income Tax Benefit", "amount": float(abs(tot_tax_exp))})

    if dta_delta > 0:
        je.append({"side": "DR", "account": "Deferred Tax Asset", "amount": float(dta_delta)})
    elif dta_delta < 0:
        je.append({"side": "CR", "account": "Deferred Tax Asset (Reversal)", "amount": float(abs(dta_delta))})

    if nol_dta_inc > 0:
        je.append({"side": "DR", "account": "Deferred Tax Asset - NOL Carryforward", "amount": float(nol_dta_inc)})

    if dtl_delta > 0:
        je.append({"side": "CR", "account": "Deferred Tax Liability", "amount": float(dtl_delta)})
    elif dtl_delta < 0:
        je.append({"side": "DR", "account": "Deferred Tax Liability (Reversal)", "amount": float(abs(dtl_delta))})

    if va > 0:
        je.append({"side": "CR", "account": "Valuation Allowance - DTA", "amount": float(va)})
    elif va < 0:
        je.append({"side": "DR", "account": "Valuation Allowance - DTA (Release)", "amount": float(abs(va))})

    if curr_tax > 0:
        je.append({"side": "CR", "account": "Income Taxes Payable", "amount": float(curr_tax)})

    return {
        "standard": "ASC 740 (Income Taxes)",
        "pretax_book_income": float(pbi),
        "taxable_income": float(taxable_inc),
        "nol_carryforward_generated": float(nol_generated),
        "statutory_rate": f"{rate * Decimal('100'):.2f}%",
        "current_tax_expense": float(curr_tax),
        "deferred_tax_expense": float(def_tax_exp),
        "dta_temp_change": float(dta_delta),
        "dta_nol_increase": float(nol_dta_inc),
        "dtl_change": float(dtl_delta),
        "valuation_allowance_change": float(va),
        "total_tax_expense": float(tot_tax_exp),
        "formatted_total_tax": fmt_money(tot_tax_exp),
        "effective_tax_rate": f"{etr:.2f}%",
        "journal_entry": je,
        "je_check": check_journal_entry(je) if je else {"dr_total": 0.0, "cr_total": 0.0, "balanced": True, "difference": 0.0, "warnings": []},
    }


def calc_single_audit(
    total_federal_awards: Any,
    low_risk_auditee: Any = False,
    programs: Optional[List[Dict[str, Any]]] = None,
    post_2024_rules: Any = True,
) -> Dict[str, Any]:
    """
    OMB 2 CFR Part 200 Single Audit threshold (§ 200.501: >= $1,000,000),
    Type A/B program classification (§ 200.518(b)(1): awards *exceeding* Type A threshold),
    and 20%/40% minimum coverage check.
    """
    tot = r2(D(total_federal_awards))
    is_low_risk = to_bool(low_risk_auditee)
    use_2024 = to_bool(post_2024_rules)

    audit_thresh = Decimal("1000000") if use_2024 else Decimal("750000")
    required = tot >= audit_thresh  # 2 CFR 200.501(a): "$1,000,000 or more"

    if not required:
        type_a = Decimal("0")
    elif use_2024:
        if tot <= Decimal("34000000"):
            type_a = Decimal("1000000")
        elif tot <= Decimal("100000000"):
            type_a = r2(tot * Decimal("0.03"))
        elif tot <= Decimal("1000000000"):
            type_a = Decimal("3000000")
        elif tot <= Decimal("10000000000"):
            type_a = r2(tot * Decimal("0.003"))
        elif tot <= Decimal("20000000000"):
            type_a = Decimal("30000000")
        else:
            type_a = r2(tot * Decimal("0.0015"))
    else:
        if tot <= Decimal("25000000"):
            type_a = Decimal("750000")
        elif tot <= Decimal("100000000"):
            type_a = r2(tot * Decimal("0.03"))
        elif tot <= Decimal("1000000000"):
            type_a = Decimal("3000000")
        elif tot <= Decimal("10000000000"):
            type_a = r2(tot * Decimal("0.003"))
        elif tot <= Decimal("20000000000"):
            type_a = Decimal("30000000")
        else:
            type_a = r2(tot * Decimal("0.0015"))

    type_b_floor = r2(type_a * Decimal("0.25"))
    min_cov_pct = Decimal("0.20") if is_low_risk else Decimal("0.40")
    min_cov_dollars = r2(tot * min_cov_pct) if required else Decimal("0.00")

    classified = []
    if programs:
        for pr in programs:
            exp = r2(D(pr["expenditures"]))
            if not required:
                cls = "Exempt (Total Awards Below Threshold)"
            elif exp > type_a:  # 2 CFR 200.518(b)(1): "exceeding the levels outlined in table 1"
                cls = "Type A"
            elif exp > type_b_floor:
                cls = "Type B (Risk Assessment Required)"
            else:
                cls = "Type B (Small - Exempt from Risk Assessment)"
            classified.append({
                "aln": pr.get("aln", ""),
                "name": pr.get("name", ""),
                "expenditures": float(exp),
                "classification": cls,
            })

    return {
        "standard": "OMB 2 CFR Part 200 (2024 Revision)" if use_2024 else "OMB 2 CFR Part 200 (Pre-Oct 2024)",
        "total_federal_awards": float(tot),
        "single_audit_threshold": float(audit_thresh),
        "single_audit_required": required,
        "type_a_threshold": float(type_a),
        "formatted_type_a_threshold": fmt_money(type_a),
        "type_b_assessment_floor": float(type_b_floor),
        "low_risk_auditee": is_low_risk,
        "minimum_coverage_pct": f"{min_cov_pct * Decimal('100'):.0f}%",
        "minimum_coverage_dollars": float(min_cov_dollars),
        "programs": classified,
    }


def calc_depreciation(
    cost: Any,
    salvage: Any,
    useful_life: int,
    method: str = "straight_line",
    year: int = 1,
    total_units: Optional[Any] = None,
    year_units: Optional[Any] = None,
) -> Dict[str, Any]:
    c = r2(D(cost))
    s = r2(D(salvage))
    useful_life = strict_int(useful_life, "useful_life")
    year = strict_int(year, "year")
    dep_base = r2(c - s)
    if dep_base < 0:
        raise ValueError("Salvage value cannot exceed cost")
    m = method.lower().strip()

    schedule: List[Dict[str, Any]] = []
    if m == "units_of_production":
        if not total_units or year_units is None:
            raise ValueError("units_of_production requires total_units and year_units")
        rate_per_unit = dep_base / D(total_units)
        yr_dep = min(dep_base, r2(rate_per_unit * D(year_units)))
        schedule.append({
            "year": year,
            "depreciation": float(yr_dep),
            "accumulated": float(yr_dep),
            "ending_nbv": float(r2(c - yr_dep)),
        })
        chosen = yr_dep
    else:
        if useful_life <= 0 or useful_life > 1200:
            raise ValueError("useful_life must be between 1 and 1200")
        if year < 1 or year > useful_life:
            raise ValueError(f"year must be between 1 and useful_life ({useful_life})")
        nbv = c
        accum = Decimal("0.00")
        syd_denom = Decimal(useful_life * (useful_life + 1) // 2)
        for yr in range(1, useful_life + 1):
            if m in ("straight_line", "sl"):
                dep = r2(dep_base / Decimal(useful_life)) if yr < useful_life else r2(nbv - s)
            elif m == "ddb":
                raw = r2(nbv * (Decimal("2") / Decimal(useful_life)))
                dep = r2(nbv - s) if yr == useful_life else min(raw, r2(nbv - s))
            elif m == "syd":
                frac = Decimal(useful_life - yr + 1) / syd_denom
                dep = r2(dep_base * frac) if yr < useful_life else r2(nbv - s)
            else:
                raise ValueError(f"Unsupported depreciation method: {method}")
            accum = r2(accum + dep)
            nbv = r2(c - accum)
            schedule.append({
                "year": yr,
                "depreciation": float(dep),
                "accumulated": float(accum),
                "ending_nbv": float(nbv),
            })
        chosen = D(schedule[year - 1]["depreciation"])

    je = [
        {"side": "DR", "account": "Depreciation Expense", "amount": float(chosen)},
        {"side": "CR", "account": "Accumulated Depreciation", "amount": float(chosen)},
    ]
    return {
        "standard": "ASC 360 (Property, Plant, and Equipment)",
        "method": m,
        "year": year,
        "depreciation": float(chosen),
        "formatted_depreciation": fmt_money(chosen),
        "schedule": schedule,
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


def calc_asc606_ssp(
    transaction_price: Any,
    obligations: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    ASC 606 Step 4 & 5: Standalone Selling Price (SSP) allocation & recognized vs. deferred revenue JE.
    Each obligation: {"name": str, "ssp": number, "pct_complete": decimal in [0,1] or percent string like "25%" (default 1.0)}.
    """
    tp = r2(D(transaction_price))
    if not obligations:
        raise ValueError("At least one performance obligation is required")
    tot_ssp = sum((D(o["ssp"]) for o in obligations), Decimal("0"))
    if tot_ssp <= 0:
        raise ValueError("Total SSP must be > 0")

    alloc_rows = []
    running_alloc = Decimal("0.00")
    tot_rec = Decimal("0.00")
    tot_def = Decimal("0.00")

    for i, o in enumerate(obligations):
        ssp = D(o["ssp"])
        frac_comp = parse_rate(o.get("pct_complete", Decimal("1")), name="pct_complete")

        if i == len(obligations) - 1:
            alloc = r2(tp - running_alloc)
        else:
            alloc = r2(tp * (ssp / tot_ssp))
            running_alloc += alloc

        rec = r2(alloc * frac_comp)
        def_rev = r2(alloc - rec)
        tot_rec += rec
        tot_def += def_rev
        alloc_rows.append({
            "name": o["name"],
            "ssp": float(r2(ssp)),
            "ssp_weight": f"{(ssp / tot_ssp) * Decimal('100'):.2f}%",
            "allocated_price": float(alloc),
            "pct_complete": f"{frac_comp * Decimal('100'):.1f}%",
            "recognized_revenue": float(rec),
            "deferred_revenue": float(def_rev),
        })

    je: List[Dict[str, Any]] = [
        {"side": "DR", "account": "Cash / Contract Receivable", "amount": float(tp)},
    ]
    if tot_rec > 0:
        je.append({"side": "CR", "account": "Revenue", "amount": float(r2(tot_rec))})
    if tot_def > 0:
        je.append({"side": "CR", "account": "Contract Liability (Deferred Revenue)", "amount": float(r2(tot_def))})

    return {
        "standard": "ASC 606 (Revenue from Contracts with Customers)",
        "transaction_price": float(tp),
        "total_ssp": float(r2(tot_ssp)),
        "recognized_revenue": float(r2(tot_rec)),
        "deferred_revenue": float(r2(tot_def)),
        "formatted_recognized_revenue": fmt_money(tot_rec),
        "allocations": alloc_rows,
        "journal_entry": je,
        "je_check": check_journal_entry(je),
    }


# ---------------- Typed OpenAI / MCP Tool Definitions ----------------

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "calc_expr",
        "description": "Evaluate exact Decimal math expressions (+ - * / **, pv_annuity, pv_factor, pv_lump, fv_lump, pmt_amort, round2, min, max, abs). Prefix monetary literals with $ if using thousands commas (e.g. '$50,000').",
        "inputSchema": {
            "type": "object",
            "properties": {"expr": {"type": "string", "description": "Math expression, e.g. 'pv_annuity(50000, 0.06, 3)' or 'max(1, 200)'"}},
            "required": ["expr"],
        },
    },
    {
        "name": "calc_lease",
        "description": "ASC 842 / GASB 87 initial Lease Liability, Right-of-Use Lease Asset, optional schedule & balanced commencement JE. Pass rate as decimal (0.06) or percent string ('6%').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pmt": {"type": "number"},
                "years": {"type": "integer"},
                "rate": {"type": ["number", "string"], "description": "Decimal in [0,1] (e.g. 0.06) or percent string ('6%')"},
                "due": {"type": "boolean"},
                "idc": {"type": "number"},
                "incentive": {"type": "number"},
                "std": {"type": "string"},
                "schedule": {"type": "boolean"},
            },
            "required": ["pmt", "years", "rate"],
        },
    },
    {
        "name": "calc_sbita",
        "description": "GASB 96 SBITA Subscription Liability, capitalizable Subscription Asset & balanced JE. Pass rate as decimal (0.05) or percent string ('5%').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pmt": {"type": "number"},
                "years": {"type": "integer"},
                "rate": {"type": ["number", "string"], "description": "Decimal in [0,1] (e.g. 0.05) or percent string ('5%')"},
                "prelim": {"type": "number"},
                "impl": {"type": "number"},
                "training": {"type": "number"},
            },
            "required": ["pmt", "years", "rate"],
        },
    },
    {
        "name": "calc_bond",
        "description": "ASC 835-30 effective-interest bond valuation, amortization & balanced Period k interest JE. Pass rates as decimals (0.06) or percent strings ('6%').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "face": {"type": "number"},
                "stated_rate": {"type": ["number", "string"]},
                "market_rate": {"type": ["number", "string"]},
                "years": {"type": "integer"},
                "freq": {"type": "integer", "default": 2},
                "period": {"type": "integer", "default": 1},
                "issue_price": {"type": "number"},
            },
            "required": ["face", "stated_rate", "market_rate", "years"],
        },
    },
    {
        "name": "calc_macrs",
        "description": "IRS Pub. 946 (IRC § 168) MACRS depreciation using Table A-1..A-5 percentages (Half-Year or Mid-Quarter).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cost": {"type": "number"},
                "recovery_years": {"type": "integer"},
                "year": {"type": "integer"},
                "convention": {"type": "string", "enum": ["HY", "MQ"], "default": "HY"},
                "quarter": {"type": "integer", "default": 1},
            },
            "required": ["cost", "recovery_years", "year"],
        },
    },
    {
        "name": "calc_gasb34",
        "description": "GASB 34 reconciliation from Governmental Funds Net Change in Fund Balances to Government-Wide Change in Net Position.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "fund_change": {"type": "number"},
                "cap_outlay": {"type": "number"},
                "depr": {"type": "number"},
                "bond_proceeds": {"type": "number"},
                "principal_repaid": {"type": "number"},
                "unavail_rev_delta": {"type": "number"},
                "other_adj": {"type": "number"},
            },
            "required": ["fund_change"],
        },
    },
    {
        "name": "calc_asc230",
        "description": "ASC 230 indirect method Net Cash Provided by Operating Activities.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "net_income": {"type": "number"},
                "depr": {"type": "number"},
                "gain_sale": {"type": "number"},
                "loss_sale": {"type": "number"},
                "ar_delta": {"type": "number"},
                "inv_delta": {"type": "number"},
                "prepaid_delta": {"type": "number"},
                "ap_delta": {"type": "number"},
                "accrued_delta": {"type": "number"},
            },
            "required": ["net_income"],
        },
    },
    {
        "name": "calc_gasb_tax",
        "description": "GASB 33 60-day modified-accrual property tax Revenue, Deferred Inflows & balanced General Fund summary JE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gross_levy": {"type": "number"},
                "allowance": {"type": "number"},
                "collected_fy": {"type": "number"},
                "collected_60d": {"type": "number"},
            },
            "required": ["gross_levy", "allowance", "collected_fy", "collected_60d"],
        },
    },
    {
        "name": "calc_bank_recon",
        "description": "AU-C 500 bank reconciliation tie-out & balanced book adjusting JE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bank_bal": {"type": "number"},
                "book_bal": {"type": "number"},
                "dit": {"type": "number"},
                "osc": {"type": "number"},
                "bank_fee": {"type": "number"},
                "unrecorded_deposit": {"type": "number"},
                "chk_bank": {"type": "number"},
                "chk_book": {"type": "number"},
            },
            "required": ["bank_bal", "book_bal"],
        },
    },
    {
        "name": "calc_cecl",
        "description": "ASC 326 CECL AR aging required ending allowance & Credit Loss Expense/Recovery JE. Pass each bucket rate as decimal in [0,1] (e.g. 0.01) or percent string ('1%').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "buckets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "amount": {"type": "number"},
                            "rate": {"type": ["number", "string"], "description": "Decimal in [0,1] (0.01 = 1%) or percent string ('1%')"},
                        },
                        "required": ["amount", "rate"],
                    },
                },
                "unadj_bal": {"type": "number"},
                "unadj_side": {"type": "string", "enum": ["credit", "debit"], "default": "credit"},
            },
            "required": ["buckets", "unadj_bal"],
        },
    },
    {
        "name": "calc_tax1040",
        "description": "2025/2026 Form 1040 ordinary tax, std vs itemized, SALT, mortgage cap, OBBBA senior bonus (65+), 2026 charity ($1k/$2k & 0.5% floor), IRC § 68 (apply_irc_68).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "taxable_income": {"type": "number"},
                "agi": {"type": "number"},
                "year": {"type": "integer", "default": 2026},
                "status": {"type": "string", "enum": ["single", "mfj", "hoh", "mfs"], "default": "single"},
                "itemized_other": {"type": "number"},
                "salt_paid": {"type": "number"},
                "qbi_deduction": {"type": "number"},
                "mortgage_interest": {"type": "number", "description": "Requires mortgage_acquisition_debt when > 0."},
                "mortgage_acquisition_debt": {"type": "number", "description": "Avg mortgage balance ($750k / $375k MFS cap)."},
                "seniors_65_plus": {"type": "integer", "default": 0, "description": "Count age 65+ (0-1 single/hoh/mfs, 0-2 mfj)."},
                "charitable_cash": {"type": "number", "default": 0},
                "apply_irc_68": {"type": "boolean", "default": False},
                "strict_scope": {"type": "boolean", "default": False},
                "irs_form_rounding": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "calc_asc805_ppa",
        "description": "ASC 805 M&A Purchase Price Allocation: Goodwill vs. Bargain Purchase Gain & balanced JE (expenses acquisition fees per ASC 805-10-25-23).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "purchase_price": {"type": "number"},
                "fair_value_assets": {"type": "number"},
                "assumed_liabilities": {"type": "number"},
                "acquisition_fees": {"type": "number"},
                "nci_fair_value": {"type": "number"},
                "prior_equity_fv": {"type": "number"},
            },
            "required": ["purchase_price", "fair_value_assets", "assumed_liabilities"],
        },
    },
    {
        "name": "calc_asc740_tax",
        "description": "ASC 740 Income Tax Provision: handles pretax income or losses, NOL DTAs, originating (+) & reversing (-) temporary differences, valuation allowance & balanced JE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pretax_book_income": {"type": "number"},
                "statutory_rate": {"type": ["number", "string"], "default": 0.21},
                "perm_favorable": {"type": "number"},
                "perm_unfavorable": {"type": "number"},
                "temp_taxable": {"type": "number"},
                "temp_deductible": {"type": "number"},
                "valuation_allowance_change": {"type": "number"},
            },
            "required": ["pretax_book_income"],
        },
    },
    {
        "name": "calc_single_audit",
        "description": "OMB 2 CFR Part 200 Single Audit threshold (§ 200.501: >= $1M), Type A/B threshold (§ 200.518: awards exceeding threshold), and 20%/40% coverage check.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "total_federal_awards": {"type": "number"},
                "low_risk_auditee": {"type": "boolean", "default": False},
                "post_2024_rules": {"type": "boolean", "default": True},
                "programs": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "aln": {"type": "string"},
                            "name": {"type": "string"},
                            "expenditures": {"type": "number"},
                        },
                        "required": ["name", "expenditures"],
                    },
                },
            },
            "required": ["total_federal_awards"],
        },
    },
    {
        "name": "calc_depreciation",
        "description": "ASC 360 commercial GAAP depreciation (straight_line, ddb, syd, units_of_production) with full schedule & JE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cost": {"type": "number"},
                "salvage": {"type": "number"},
                "useful_life": {"type": "integer"},
                "method": {"type": "string", "enum": ["straight_line", "ddb", "syd", "units_of_production"], "default": "straight_line"},
                "year": {"type": "integer", "default": 1},
                "total_units": {"type": "number"},
                "year_units": {"type": "number"},
            },
            "required": ["cost", "salvage", "useful_life"],
        },
    },
    {
        "name": "calc_asc606_ssp",
        "description": "ASC 606 Standalone Selling Price (SSP) allocation & recognized vs. deferred revenue JE. Pass pct_complete as decimal in [0,1] (e.g. 0.25) or percent string ('25%').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "transaction_price": {"type": "number"},
                "obligations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "ssp": {"type": "number"},
                            "pct_complete": {"type": ["number", "string"], "default": 1.0},
                        },
                        "required": ["name", "ssp"],
                    },
                },
            },
            "required": ["transaction_price", "obligations"],
        },
    },
    {
        "name": "check_je",
        "description": "Verify a draft journal entry for Dr == Cr balance and normal-balance anomalies.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "side": {"type": "string", "enum": ["DR", "CR"]},
                            "account": {"type": "string"},
                            "amount": {"type": "number"},
                        },
                        "required": ["side", "account", "amount"],
                    },
                }
            },
            "required": ["lines"],
        },
    },
]


def dispatch_calc(op: str, params: Dict[str, Any]) -> Dict[str, Any]:
    norm_op = op.lower().strip()
    if norm_op == "acct_calc" and "op" in params:
        norm_op = str(params["op"]).lower().strip()
        params = params.get("params") or {}
    if norm_op.startswith("calc_"):
        norm_op = norm_op[5:]
    if norm_op == "expr":
        norm_op = "eval"
    if norm_op == "check_je":
        norm_op = "je_check"

    ops = {
        "eval": lambda p: eval_decimal_expr(p["expr"]),
        "lease": lambda p: calc_lease(**p),
        "sbita": lambda p: calc_sbita(**p),
        "bond": lambda p: calc_bond(**p),
        "macrs": lambda p: calc_macrs(**p),
        "gasb34": lambda p: calc_gasb34(**p),
        "asc230": lambda p: calc_asc230(**p),
        "gasb_tax": lambda p: calc_gasb_tax(**p),
        "bank_recon": lambda p: calc_bank_recon(**p),
        "cecl": lambda p: calc_cecl(**p),
        "tax1040": lambda p: calc_tax1040(**p),
        "asc805_ppa": lambda p: calc_asc805_ppa(**p),
        "asc740_tax": lambda p: calc_asc740_tax(**p),
        "single_audit": lambda p: calc_single_audit(**p),
        "depreciation": lambda p: calc_depreciation(**p),
        "asc606_ssp": lambda p: calc_asc606_ssp(**p),
        "je_check": lambda p: check_journal_entry(p["lines"]),
    }
    ops.update(EXTRA_OPS)
    ops.update(TAX_PLANNING_OPS)
    if norm_op not in ops:
        return {"error": f"Unknown calculator op: {op}"}
    try:
        return ops[norm_op](params)
    except Exception as exc:
        return {"error": str(exc)}


from .calc_extra import EXTRA_OPS, EXTRA_TOOL_DEFINITIONS  # noqa: E402
from .tax_planning import TAX_PLANNING_OPS, TAX_PLANNING_TOOL_DEFINITIONS  # noqa: E402

TOOL_DEFINITIONS.extend(EXTRA_TOOL_DEFINITIONS)
TOOL_DEFINITIONS.extend(TAX_PLANNING_TOOL_DEFINITIONS)
