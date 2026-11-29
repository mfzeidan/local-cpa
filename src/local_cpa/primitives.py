"""
Shared exact-Decimal accounting primitives for LocalCPA.
Kept in a dedicated leaf module so calc.py, calc_extra.py, ledger.py, and intake.py
can be imported in any order with zero circular imports.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from typing import Any, Dict, List

getcontext().prec = 28

CENT = Decimal("0.01")


def D(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Non-finite Decimal value: {val!r}")
        return val
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid numeric value")
    s = str(val).replace("$", "").replace(",", "").strip()
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric value: {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Non-finite numeric value: {val!r}")
    return d


def to_bool(val: Any) -> bool:
    """Parse strict booleans without Python's `bool('false') == True` trap."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "y"):
            return True
        if s in ("false", "0", "no", "n"):
            return False
    raise ValueError(f"Invalid boolean value: {val!r}. Pass true/false.")


def strict_int(val: Any, name: str = "value") -> int:
    """Parse an exact integer, rejecting booleans and fractional floats like 5.9."""
    if isinstance(val, bool):
        raise ValueError(f"{name} must be an integer, not bool")
    if isinstance(val, int):
        return val
    d = D(val)
    if d != d.to_integral_value():
        raise ValueError(f"{name} must be a whole integer, got {val!r}")
    return int(d)


def parse_rate(val: Any, name: str = "rate", max_rate: Decimal = Decimal("1")) -> Decimal:
    """
    Parse an unambiguous rate or ratio:
      - Decimal fraction in [0, max_rate], e.g. 0.06 for 6%, 0.01 for 1%, 1.0 for 100%
      - Explicit percent string ending with '%', e.g. '6%' -> 0.06, '1%' -> 0.01, '25%' -> 0.25
    Rejects bare numbers > max_rate and rejects commas inside percent strings (e.g. '1,5%').
    """
    if isinstance(val, bool):
        raise ValueError(f"{name} must be a decimal fraction or percent string, not bool")
    if isinstance(val, str):
        s = val.strip()
        if "," in s:
            raise ValueError(f"Commas are not allowed in {name}={val!r}. Use '.' for decimals (e.g. '1.5%' or 0.015).")
        try:
            if s.endswith("%"):
                raw = Decimal(s[:-1].strip()) / Decimal("100")
            else:
                raw = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid {name}={val!r}. Pass a decimal fraction or percent string.") from exc
    else:
        raw = D(val)
    if not raw.is_finite() or raw < Decimal("0") or raw > max_rate:
        raise ValueError(
            f"Invalid or ambiguous {name}={val!r}. Pass a decimal fraction in [0, {max_rate}] "
            f"(e.g. 0.01 for 1%, 0.06 for 6%) or an explicit percent string (e.g. '1%', '6%')."
        )
    return raw


def r2(val: Decimal) -> Decimal:
    return val.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_money(val: Decimal) -> str:
    q = r2(val)
    if q < 0:
        return f"-${abs(q):,.2f}"
    return f"${q:,.2f}"


def check_journal_entry(lines: List[Dict[str, Any]]) -> Dict[str, Any]:
    dr = Decimal("0")
    cr = Decimal("0")
    warnings: List[str] = []
    for ln in lines:
        side = str(ln["side"]).upper()
        acct = str(ln["account"])
        amt = r2(D(ln["amount"]))
        if amt <= 0:
            warnings.append(f"Non-positive amount on {acct}: {amt}")
        if side.startswith("D"):
            dr += amt
            if "allowance" in acct.lower() and not any(w in acct.lower() for w in ("write-off", "recovery", "release")):
                warnings.append(f"Check normal balance: '{acct}' is typically a contra-asset (Credit normal balance).")
        elif side.startswith("C"):
            cr += amt
            if "expense" in acct.lower() and not any(w in acct.lower() for w in ("recovery", "benefit", "reversal")):
                warnings.append(f"Check normal balance: '{acct}' is an expense (Debit normal balance).")
        else:
            warnings.append(f"Unknown side '{side}' on {acct}")
    diff = r2(dr - cr)
    return {
        "dr_total": float(r2(dr)),
        "cr_total": float(r2(cr)),
        "balanced": dr > 0 and diff == Decimal("0.00"),
        "difference": float(diff),
        "warnings": warnings,
    }
