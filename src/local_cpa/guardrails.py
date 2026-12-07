"""
Deterministic SMB Payee Normalization, Accounting Guardrails, and Open US Merchant Pack
for LocalCPA v0.3+.

Zero external dependencies, zero float math on money, zero LLM calls.
"""
from __future__ import annotations

import datetime
import difflib
import json
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Collection, Dict, Iterable, List, Optional, Set, Tuple, Union

from .primitives import fmt_money, strict_int
from .tax_tables import (
    DE_MINIMIS_SAFE_HARBOR_CENTS,
    canonical_template_name,
    get_1099_nec_threshold_cents,
)

# Leading POS / payment-rail prefixes stripped iteratively during payee normalization
_LEADING_PREFIX_RES: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^PURCHASE\s+AUTHORIZED\s+ON\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?\s+"),
    re.compile(r"^RECURRING\s+PAYMENT\s+AUTHORIZED\s+ON\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?\s+"),
    re.compile(r"^DEBIT\s+CARD\s+PURCHASE(?:\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?)?\s+"),
    re.compile(r"^CARD\s+PURCHASE(?:\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?)?\s+"),
    re.compile(r"^POS\s+PURCHASE(?:\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?)?\s+"),
    re.compile(r"^POS\s+DEBIT(?:\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?)?\s+"),
    re.compile(r"^POS\s+WITHDRAWAL(?:\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?)?\s+"),
    re.compile(r"^ACH\s+ELECTRONIC\s+DEBIT\s+"),
    re.compile(r"^ACH\s+ELECTRONIC\s+CREDIT\s+"),
    re.compile(r"^ACH\s+DEBIT\s+"),
    re.compile(r"^ACH\s+CREDIT\s+"),
    re.compile(r"^CHECKCARD(?:\s+\d{4})?\s+"),
    re.compile(r"^SQ\s*\*\s*"),
    re.compile(r"^TST\s*\*\s*"),
    re.compile(r"^SP\s*\*\s*"),
    re.compile(r"^PAYPAL\s*\*\s*"),
    re.compile(r"^STRIPE\s*\*\s*"),
    re.compile(r"^DD\s*\*\s*"),
    re.compile(r"^PP\s*\*\s*"),
)

# Card suffix, phone, date, and store-number noise patterns
_CARD_SUFFIX_RE = re.compile(
    r"(?:\b(?:CARD|CRD)\s+(?:ENDING\s+IN\s+)?(?:X{2,6}|\*{2,6}|#)?\d{4}\b"
    r"|\bX{2,6}[-\s]?\d{4}\b"
    r"|\*{2,6}[-\s]?\d{4}\b)"
)
_PHONE_RE = re.compile(
    r"(?:(?<!\d)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
    r"|\b8(?:00|33|44|55|66|77|88)\d{7}\b)"
)
_DATE_RE = re.compile(
    r"(?:\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"
    r"|\b\d{1,2}-\d{1,2}-\d{2,4}\b)"
)
_STORE_NUM_RE = re.compile(r"(?:\bSTORE\s*#?\s*\d+\b|#\s*\d+[A-Z0-9-]*\b)")
_REF_TOKEN_RE = re.compile(
    r"(?:\b(?:ST|REF|TXN|TRN|CONF|AUTH|TRACE|ID)[-:#]\s*[A-Z0-9-]{4,}\b"
    r"|\b\d{5,}\b)"
)
_EDGE_PUNCT_RE = re.compile(r"^[\s\-:,;*]+|[\s\-:,;*]+$")
_CHECKCARD_WORD_RE = re.compile(r"\bCHECKCARD\b")
_AWS_RE = re.compile(r"\bAMAZON\s+WEB\s+SERVICES\b")
_AMAZON_SELLER_RE = re.compile(r"\bAMAZON\s+SELLER\b")

# Guardrail pattern groups (all compiled uppercase, word/letter-boundary aware)
_TRANSFER_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAUTOPAY\b"),
    re.compile(r"\bE-?PAYMENT\b"),
    re.compile(r"\bONLINE\s+TRANSFER\b"),
    re.compile(r"\bMOBILE\s+TRANSFER\b"),
    re.compile(r"\bINTERNAL\s+TRANSFER\b"),
    re.compile(r"\bACH\s+TRANSFER\b"),
    re.compile(r"\bTRANSFER\s+(?:TO|FROM)\b"),
    re.compile(r"\bCREDIT\s+CRD\s+PMT\b"),
    re.compile(r"\bCREDIT\s+CARD\s+(?:PMT|PAYMENT)\b"),
    re.compile(r"\bCARD\s+PAYMENT\b"),
    re.compile(r"\bPAYMENT\s*[-–—]?\s*THANK\s+YOU\b"),
    re.compile(r"\bCHASE\s+CREDIT\s+CRD\b"),
    re.compile(r"\bAMEX\s+E-?PAYMENT\b"),
    re.compile(r"\bCARDMEMBER\s+SERV"),
    re.compile(r"\bONLINE\s+PMT\b"),
)

_CARD_PAYMENT_INFLOW_RE = re.compile(
    r"\b(?:PAYMENT|AUTOPAY|E-?PAYMENT|THANK\s+YOU|ONLINE\s+PMT|TRANSFER)\b"
)
_PERSONAL_TRANSFER_RE = re.compile(r"\bPERSONAL\b")

_WIRE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bWIRE\s+(?:TRANSFER|OUT|IN|DEBIT|CREDIT)\b"),
    re.compile(r"\b(?:OUTGOING|INCOMING|DOMESTIC|INTL|INTERNATIONAL)\s+WIRE\b"),
)
_INTERNAL_WIRE_TARGET_RE = re.compile(
    r"\b(?:CHECKING|SAVINGS|CHK|SAV|ACCT|ACCOUNT|X{2,6}\d{4}|\*{2,6}\d{4}|OWN|INTERNAL|RESERVE|MONEY\s+MARKET)\b"
)

_TAX_AUTHORITY_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bIRS\b"),
    re.compile(r"\bUSATAXPYMT\b"),
    re.compile(r"\bEFTPS\b"),
    re.compile(r"\bINTERNAL\s+REVENUE\b"),
    re.compile(r"\bFRANCHISE\s+TAX\s+BOARD\b"),
    re.compile(r"\bDEPT\.?\s+OF\s+REVENUE\b"),
    re.compile(r"\bDEPARTMENT\s+OF\s+REVENUE\b"),
)

_PAYROLL_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bGUSTO\b"),
    re.compile(r"\bADP\b"),
    re.compile(r"\bPAYCHEX\b"),
    re.compile(r"\bRIPPLING\b"),
    re.compile(r"\bONPAY\b"),
    re.compile(r"\bPAYLOCITY\b"),
    re.compile(r"\bPAYCOR\b"),
    re.compile(r"\bJUSTWORKS\b"),
    re.compile(r"\bINTUIT\s+PAYROLL\b"),
    re.compile(r"\bQUICKBOOKS\s+PAYROLL\b"),
    re.compile(r"\bSQUARE\s+PAYROLL\b"),
)

_LOAN_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSBA\s+EIDL\b"),
    re.compile(r"\bSBA\s+LOAN\b"),
    re.compile(r"\bLOAN\b"),
    re.compile(r"\bMORTGAGE\b"),
    re.compile(r"\bKABBAGE\b"),
    re.compile(r"\bBLUEVINE\b"),
    re.compile(r"\bONDECK\b"),
    re.compile(r"\bFUNDING\s+CIRCLE\b"),
    re.compile(r"\bLENDIO\b"),
)

_PROCESSOR_BLOCK_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSTRIPE\b"),
    re.compile(r"\bSQUARE\b"),
    re.compile(r"\bSHOPIFY\s+PAYOUT\b"),
    re.compile(r"\bTOAST\s+(?:PAYOUT|DEPOSIT|TAB|POS)\b"),
    re.compile(r"\bPAYPAL\s+(?:TRANSFER|INST\s+XFER|PAYOUT)\b"),
    re.compile(r"\bINTUIT\s+PAYMENTS\b"),
    re.compile(r"\bCLOVER\b"),
    re.compile(r"\bADYEN\b"),
    re.compile(r"\bBRAINTREE\b"),
    re.compile(r"\bAMAZON\s+SELLER\b"),
    re.compile(r"\bETSY\b"),
)

_PROCESSOR_DEPOSIT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSTRIPE\b"),
    re.compile(r"\bSQUARE\b"),
    re.compile(r"(?:^|\b)SQ\s*\*"),
    re.compile(r"\bSHOPIFY\b"),
    re.compile(r"(?:^|\b)SP\s*\*"),
    re.compile(r"\bTOAST\s+(?:PAYOUT|DEPOSIT|TAB|POS)\b"),
    re.compile(r"(?:^|\b)TST\s*\*"),
    re.compile(r"\bPAYPAL\b"),
    re.compile(r"\bINTUIT\s+PAYMENTS\b"),
    re.compile(r"\bCLOVER\b"),
    re.compile(r"\bADYEN\b"),
    re.compile(r"\bBRAINTREE\b"),
    re.compile(r"\bAMAZON\s+SELLER\b"),
    re.compile(r"\bETSY\b"),
)

_AMBIGUOUS_RETAIL_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bCOSTCO\b"),
    re.compile(r"\bWALMART\b"),
    re.compile(r"\bWM\s+SUPERCENTER\b"),
    re.compile(r"\bTARGET\b"),
    re.compile(r"\bSAM'?S\s+CLUB\b"),
    re.compile(r"\bBJ'?S(?:\s+WHOLESALE)?\b"),
)

_AMAZON_RETAIL_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAMAZON\b"),
    re.compile(r"\bAMZN\b"),
)

_P2P_CHECK_ATM_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bVENMO\b"),
    re.compile(r"\bZELLE\b"),
    re.compile(r"\bCASH\s*APP\b"),
    re.compile(r"\bAPPLE\s+CASH\b"),
    re.compile(r"\bCHECK\b"),
    re.compile(r"\bATM\b"),
)


def normalize_payee(raw_description: str) -> str:
    """
    Normalize a raw bank/credit-card statement description into a clean uppercase payee key.
    Strips common POS prefixes, trailing card digits, store numbers, dates, and phone numbers.
    """
    if not raw_description:
        return ""
    s = " ".join(str(raw_description).upper().split())
    if not s:
        return ""

    # Iteratively strip leading POS/rail prefixes (handles chained prefixes like "POS DEBIT SQ *...")
    changed = True
    while changed:
        changed = False
        for pat in _LEADING_PREFIX_RES:
            updated = pat.sub("", s, count=1).strip()
            if updated != s:
                s = updated
                changed = True

    s = _CARD_SUFFIX_RE.sub(" ", s)
    s = _PHONE_RE.sub(" ", s)
    s = _DATE_RE.sub(" ", s)
    s = _STORE_NUM_RE.sub(" ", s)
    s = _REF_TOKEN_RE.sub(" ", s)
    s = " ".join(s.split())
    s = _EDGE_PUNCT_RE.sub("", s).strip()
    s = " ".join(s.split())

    if not s:
        return " ".join(str(raw_description).upper().split())
    return s


def _matches_any(patterns: Tuple[re.Pattern[str], ...], *texts: str) -> bool:
    for text in texts:
        if not text:
            continue
        for pat in patterns:
            if pat.search(text):
                return True
    return False


def _is_ambiguous_retail(norm_upper: str, raw_upper: str) -> bool:
    if _matches_any(_AMBIGUOUS_RETAIL_PATTERNS, norm_upper, raw_upper):
        return True
    if not (
        _AWS_RE.search(norm_upper)
        or _AWS_RE.search(raw_upper)
        or _AMAZON_SELLER_RE.search(norm_upper)
        or _AMAZON_SELLER_RE.search(raw_upper)
    ):
        if _matches_any(_AMAZON_RETAIL_PATTERNS, norm_upper, raw_upper):
            return True
    return False


def _is_p2p_check_atm(norm_upper: str, raw_upper: str) -> bool:
    # Remove CHECKCARD from raw_upper so card-purchase prefixes do not trip the CHECK guardrail
    raw_safe = _CHECKCARD_WORD_RE.sub(" ", raw_upper)
    return _matches_any(_P2P_CHECK_ATM_PATTERNS, norm_upper, raw_safe)


def _classify_wire(norm_upper: str, raw_upper: str) -> Tuple[bool, bool]:
    """Return `(is_wire, is_internal_wire)` so external vendor wires stay distinct from internal transfers."""
    is_wire = _matches_any(_WIRE_PATTERNS, norm_upper, raw_upper)
    if not is_wire:
        return (False, False)
    is_internal = bool(
        _INTERNAL_WIRE_TARGET_RE.search(norm_upper)
        or _INTERNAL_WIRE_TARGET_RE.search(raw_upper)
        or _PERSONAL_TRANSFER_RE.search(norm_upper)
        or _PERSONAL_TRANSFER_RE.search(raw_upper)
    )
    return (True, is_internal)


def has_transfer_signal(
    raw_description: str,
    norm_payee: str = "",
    signed_cents: int = 0,
    bank_kind: str = "checking",
) -> bool:
    """
    Return True when a statement line carries an explicit internal-transfer or credit-card
    payment signal (excluding external third-party vendor wires).
    """
    raw_upper = " ".join((raw_description or "").upper().split())
    norm_upper = " ".join((norm_payee or "").upper().split())
    if not norm_upper and raw_upper:
        norm_upper = normalize_payee(raw_upper)
    kind = (bank_kind or "checking").strip().lower()

    is_wire, is_internal_wire = _classify_wire(norm_upper, raw_upper)
    if is_wire:
        return is_internal_wire
    # Prioritize known 1099-K payment-processor deposits over generic ACH TRANSFER / TRANSFER FROM
    if (
        signed_cents > 0
        and kind != "credit_card"
        and _matches_any(_PROCESSOR_DEPOSIT_PATTERNS, norm_upper, raw_upper)
    ):
        return False
    if _matches_any(_TRANSFER_PATTERNS, norm_upper, raw_upper):
        return True
    if (
        kind == "credit_card"
        and signed_cents > 0
        and bool(_CARD_PAYMENT_INFLOW_RE.search(norm_upper) or _CARD_PAYMENT_INFLOW_RE.search(raw_upper))
    ):
        return True
    return False


def is_auto_approve_blocked(norm_payee: str, raw_description: str = "") -> Tuple[bool, str]:
    """
    Return `(True, reason)` if the payee is on the CPA auto-approve blocklist
    (transfers/card payments, external wires, tax authorities, payroll providers, loan servicers,
    net payment processors, multi-category retailers, or P2P/check/ATM),
    else `(False, "")`.
    """
    norm_upper = " ".join((norm_payee or "").upper().split())
    raw_upper = " ".join((raw_description or "").upper().split())
    if not norm_upper and raw_upper:
        norm_upper = normalize_payee(raw_upper)

    is_wire, is_internal_wire = _classify_wire(norm_upper, raw_upper)
    if is_wire and not is_internal_wire:
        return (
            True,
            "Wire transaction cannot be auto-approved; verify vendor purpose, 1099-NEC eligibility, or fixed-asset capitalization.",
        )
    if not is_internal_wire and _matches_any(_PROCESSOR_BLOCK_PATTERNS, norm_upper, raw_upper):
        return (
            True,
            "Payment processor transaction cannot be auto-approved; verify 1099-K gross-up for merchant fees.",
        )
    if is_internal_wire or (not is_wire and _matches_any(_TRANSFER_PATTERNS, norm_upper, raw_upper)):
        return (
            True,
            "Transfer or credit-card payment cannot be auto-approved; pair across accounts or route via 1099 Transfers Clearing.",
        )
    if _matches_any(_TAX_AUTHORITY_PATTERNS, norm_upper, raw_upper):
        return (
            True,
            "Tax authority payment cannot be auto-approved; verify federal/state income tax equity (3300) vs. deductible taxes/licenses (6230).",
        )
    if _matches_any(_PAYROLL_PATTERNS, norm_upper, raw_upper):
        return (
            True,
            "Payroll provider debit cannot be auto-approved; requires split between wages (6260), employer payroll taxes (6230), and fees (6272/6170).",
        )
    if _matches_any(_LOAN_PATTERNS, norm_upper, raw_upper):
        return (
            True,
            "Loan servicer payment cannot be auto-approved; requires principal (2500) vs. interest (6162) split.",
        )
    if _is_ambiguous_retail(norm_upper, raw_upper):
        return (
            True,
            "Multi-category retailer cannot be auto-approved; human CPA review required to separate supplies, equipment, and personal draws.",
        )
    if _is_p2p_check_atm(norm_upper, raw_upper):
        return (
            True,
            "P2P transfer, paper check, or ATM transaction cannot be auto-approved; verify payee and 1099-NEC eligibility.",
        )
    return (False, "")


def detect_guardrails(
    raw_description: str,
    norm_payee: str,
    signed_cents: int,
    bank_kind: str = "checking",
    threshold_cents: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Evaluate deterministic CPA accounting & tax guardrails for a single bank/card statement line.

    Uses LocalCPA's universal cash-flow sign convention:
      - signed_cents < 0: Outflow / Spend / Card Purchase / Fee
      - signed_cents > 0: Inflow / Deposit / Refund / Credit-Card Payoff

    `threshold_cents` overrides the default $2,500.00 (250_000 cents) de minimis safe harbor
    threshold (e.g., 500_000 cents for AFS $5,000 election per Treas. Reg. § 1.263(a)-1(f)).
    """
    if isinstance(signed_cents, bool) or not isinstance(signed_cents, int):
        raise ValueError("signed_cents must be an integer (exact cents).")
    if threshold_cents is None:
        eff_threshold_cents = DE_MINIMIS_SAFE_HARBOR_CENTS
    else:
        eff_threshold_cents = strict_int(threshold_cents, "threshold_cents")
        if eff_threshold_cents <= 0:
            raise ValueError("threshold_cents must be a positive integer (exact cents).")

    raw_upper = " ".join((raw_description or "").upper().split())
    norm_upper = " ".join((norm_payee or "").upper().split())
    if not norm_upper and raw_upper:
        norm_upper = normalize_payee(raw_upper)
    kind = (bank_kind or "checking").strip().lower()

    flags: List[str] = []
    explanations: List[str] = []
    suggested_account_code: Optional[str] = None
    de_minimis_flag = False

    auto_approve_blocked, block_reason = is_auto_approve_blocked(norm_upper, raw_upper)

    # 1. Transfer or credit-card payment (internal wires only; external vendor wires keep de minimis & 1099 checks)
    is_wire, is_internal_wire = _classify_wire(norm_upper, raw_upper)
    is_transfer = has_transfer_signal(raw_upper, norm_upper, signed_cents, bank_kind=kind)
    if is_wire and not is_transfer:
        flags.append("wire_review_required")
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Wire transaction requires CPA review."
        explanations.append(
            "Wire transaction detected: verify vendor purpose, 1099-NEC eligibility, fixed-asset capitalization, or internal transfer status."
        )
    if is_transfer:
        flags.append("transfer_or_card_payment")
        is_personal_xfer = bool(
            _PERSONAL_TRANSFER_RE.search(norm_upper) or _PERSONAL_TRANSFER_RE.search(raw_upper)
        )
        if is_personal_xfer:
            flags.append("personal_transfer_draw_hint")
            suggested_account_code = "3100" if signed_cents > 0 else "3200"
            explanations.append(
                "Transfer mentioning a personal account detected: likely an Owner Contribution (3100) or Owner Draw (3200) rather than an internal business transfer (1099)."
            )
        else:
            suggested_account_code = "1099"
            explanations.append(
                "Transfer or credit-card payment detected: pair with the offsetting bank/card line or route to 1099 Transfers Clearing to avoid double-counting card payoffs as expenses."
            )
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Transfer or credit-card payment cannot be auto-approved."

    # 2. Net payment-processor deposit (positive inflow from Stripe/Square/Shopify/Toast/PayPal)
    is_processor_deposit = (
        signed_cents > 0
        and kind != "credit_card"
        and not is_transfer
        and _matches_any(_PROCESSOR_DEPOSIT_PATTERNS, norm_upper, raw_upper)
    )
    if is_processor_deposit:
        flags.append("net_processor_deposit")
        flags.append("1099_k_gross_up_check")
        if suggested_account_code is None:
            suggested_account_code = "4010"
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Net payment processor deposit requires 1099-K gross-up review."
        explanations.append(
            "Net processor payout detected: processor deposits arrive net of merchant fees and can understate gross receipts vs. Form 1099-K. Gross up via split (DR Bank + DR 6272 Merchant Fees / CR 4010 Gross Receipts)."
        )

    # 3. Federal/State Tax Authority payment (outflow -> 3300 Owner Equity)
    is_tax = signed_cents < 0 and _matches_any(_TAX_AUTHORITY_PATTERNS, norm_upper, raw_upper)
    if is_tax:
        flags.append("tax_payment_equity")
        if suggested_account_code is None:
            suggested_account_code = "3300"
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Tax authority payment requires CPA review."
        explanations.append(
            "Tax authority outflow detected: federal/state estimated income taxes are owner equity (3300), not a deductible Schedule C business expense."
        )

    # 4. Payroll provider outflow (requires Wages / Payroll Tax / Fee split)
    is_payroll = signed_cents < 0 and _matches_any(_PAYROLL_PATTERNS, norm_upper, raw_upper)
    if is_payroll:
        flags.append("payroll_split_required")
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Payroll debit requires split review."
        explanations.append(
            "Payroll debit detected: split across 6260 Wages, 6230 Employer Payroll Taxes, and 6272/6170 Payroll Processing Fees (never post total debit to a single line)."
        )

    # 5. Loan payment outflow (requires Principal vs. Interest split)
    is_loan = signed_cents < 0 and _matches_any(_LOAN_PATTERNS, norm_upper, raw_upper)
    if is_loan:
        flags.append("loan_principal_interest_split")
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Loan payment requires principal vs. interest split."
        explanations.append(
            "Loan payment detected: split between 2500 Loans Payable (principal) and 6162 Other Business Interest."
        )

    # 6. Multi-category retailer or P2P / check / ATM
    if _is_ambiguous_retail(norm_upper, raw_upper) or _is_p2p_check_atm(norm_upper, raw_upper):
        flags.append("ambiguous_payee_review_required")
        auto_approve_blocked = True
        if not block_reason:
            block_reason = "Ambiguous or multi-category payee requires human CPA review."
        explanations.append(
            "Multi-category retailer, P2P transfer, paper check, or ATM transaction: requires CPA review to verify business purpose, split, or 1099-NEC eligibility."
        )

    # 7. De minimis safe harbor capitalization review on non-transfer/non-tax/non-payroll outflows
    #    Strictly > threshold_cents per Treas. Reg. § 1.263(a)-1(f) ($2,500.00 exact is expensed; $2,500.01+ flagged)
    if (
        signed_cents < -eff_threshold_cents
        and not is_transfer
        and not is_tax
        and not is_payroll
    ):
        flags.append("de_minimis_2500_review")
        de_minimis_flag = True
        thresh_fmt = fmt_money(Decimal(eff_threshold_cents) / Decimal("100"))
        explanations.append(
            f"Outflow exceeds the {thresh_fmt} de minimis safe harbor threshold (Treas. Reg. § 1.263(a)-1(f)): review for fixed-asset capitalization vs. immediate expense."
        )

    return {
        "flags": flags,
        "auto_approve_blocked": auto_approve_blocked,
        "block_reason": block_reason,
        "de_minimis_flag": de_minimis_flag,
        "suggested_account_code": suggested_account_code,
        "explanation": " ".join(explanations),
    }


MERCHANT_PACK_TEMPLATE_MAP: Dict[str, Dict[str, str]] = {
    "s-corp-1120s": {
        "6080": "6160",
        "6090": "6196",
        "6150": "6193",
        "6180": "6194",
        "6201": "6110",
        "6202": "6110",
        "6210": "6090",
        "6220": "6194",
        "6241": "6196",
        "6242": "6197",
        "6250": "6195",
        "6271": "6198",
        "6272": "6199",
        "6273": "6194",
        "6274": "6194",
    },
    "partnership-1065": {
        "6080": "6201",
        "6090": "6207",
        "6150": "6204",
        "6180": "6205",
        "6201": "6130",
        "6202": "6130",
        "6210": "6110",
        "6220": "6205",
        "6241": "6207",
        "6242": "6208",
        "6250": "6206",
        "6271": "6209",
        "6272": "6209",
        "6273": "6205",
        "6274": "6205",
    },
    "schedule-e-rental": {
        "6080": "6050",
        "6090": "6060",
        "6150": "6090",
        "6180": "6150",
        "6210": "6140",
        "6220": "6150",
        "6241": "6060",
        "6242": "6193",
        "6250": "6170",
        "6271": "6192",
        "6272": "6192",
        "6273": "6150",
        "6274": "6150",
    },
}


def _compile_merchant_pattern(pattern: str, match_type: str) -> re.Pattern[str]:
    pat_upper = pattern.strip().upper()
    escaped = re.escape(pat_upper)
    starts_letter = bool(pat_upper) and pat_upper[0].isalpha()
    ends_letter = bool(pat_upper) and pat_upper[-1].isalpha()
    right_bound = r"(?![A-Z])" if ends_letter else r"(?![A-Z0-9])"
    if match_type == "startswith":
        return re.compile(rf"^{escaped}{right_bound}")
    left_bound = r"(?<![A-Z])" if starts_letter else r"(?<![A-Z0-9])"
    return re.compile(rf"{left_bound}{escaped}{right_bound}")


@lru_cache(maxsize=1)
def _load_compiled_merchant_pack() -> Tuple[Tuple[Dict[str, Any], str, re.Pattern[str]], ...]:
    pack_path = Path(__file__).with_name("merchant_pack.json")
    raw_data = json.loads(pack_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict):
        entries = raw_data.get("merchants", [])
    elif isinstance(raw_data, list):
        entries = raw_data
    else:
        raise ValueError("Invalid merchant_pack.json structure.")

    compiled: List[Tuple[Dict[str, Any], str, re.Pattern[str]]] = []
    for item in entries:
        pat = str(item["pattern"]).strip().upper()
        mtype = str(item.get("match_type", "contains")).strip().lower()
        if mtype not in ("startswith", "contains"):
            raise ValueError(f"Unsupported merchant_pack match_type: {mtype!r}")
        raw_tpl_accts = item.get("template_accounts")
        tpl_accts: Dict[str, Optional[str]] = {}
        if isinstance(raw_tpl_accts, dict):
            for raw_tpl, raw_code in raw_tpl_accts.items():
                canon_k = canonical_template_name(str(raw_tpl))
                tpl_accts[canon_k] = str(raw_code).strip() if raw_code is not None and str(raw_code).strip() else None
        entry_copy: Dict[str, Any] = {
            "pattern": pat,
            "match_type": mtype,
            "account_code": str(item["account_code"]).strip(),
            "merchant_name": str(item["merchant_name"]).strip(),
            "note": str(item.get("note", "")).strip(),
            "is_tpso": bool(item.get("is_tpso", False)),
        }
        if tpl_accts:
            entry_copy["template_accounts"] = tpl_accts
        compiled.append((entry_copy, pat, _compile_merchant_pattern(pat, mtype)))
    return tuple(compiled)


def _copy_merchant_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    copied = dict(entry)
    if "template_accounts" in copied and isinstance(copied["template_accounts"], dict):
        copied["template_accounts"] = dict(copied["template_accounts"])
    return copied


def resolve_merchant_pack_account(
    entry: Dict[str, Any],
    template: str = "schedule-c-cash",
    valid_accounts: Optional[Collection[str]] = None,
) -> Optional[str]:
    """
    Resolve a merchant-pack entry's account code for the active entity COA template.

    Resolution order:
      1. Explicit per-entry `template_accounts` override for the canonical template
         (a `None` / empty override intentionally excludes the merchant for that template).
      2. For `schedule-c-cash`: the entry's base `account_code`.
      3. For non-Schedule-C SMB templates (`schedule-e-rental`, `s-corp-1120s`,
         `partnership-1065`): `MERCHANT_PACK_TEMPLATE_MAP[canon_template].get(base_code)`.
      4. Non-SMB templates (`commercial`, `gasb-municipal`) return `None`.
      5. When `valid_accounts` is provided, verify the resolved code exists in
         `valid_accounts`; never return a nonexistent account code.
    """
    raw_tpl = str(template).strip() if template else ""
    canon_tpl = canonical_template_name(raw_tpl) if raw_tpl else "schedule-c-cash"

    base_code = str(entry.get("account_code") or "").strip()
    if not base_code:
        return None

    resolved: Optional[str] = None
    raw_overrides = entry.get("template_accounts")
    override_found = False
    if isinstance(raw_overrides, dict):
        for raw_k, raw_v in raw_overrides.items():
            if canonical_template_name(str(raw_k)) == canon_tpl:
                override_found = True
                resolved = str(raw_v).strip() if raw_v is not None and str(raw_v).strip() else None
                break

    if not override_found:
        if canon_tpl == "schedule-c-cash":
            resolved = base_code
        else:
            tmap = MERCHANT_PACK_TEMPLATE_MAP.get(canon_tpl)
            resolved = tmap.get(base_code) if tmap is not None else None

    if not resolved:
        return None
    if valid_accounts is not None and resolved not in valid_accounts:
        return None
    return resolved


def load_merchant_pack() -> List[Dict[str, Any]]:
    """Return a copy of all entries in the bundled Open US Merchant Pack."""
    return [_copy_merchant_entry(entry) for entry, _, _ in _load_compiled_merchant_pack()]


def lookup_merchant_pack(
    norm_payee: str,
    template: str = "schedule-c-cash",
    valid_accounts: Optional[Collection[str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Look up a normalized payee against the bundled Apache-2.0 Open US Merchant Pack.
    Prefers exact match, then startswith, then contains, breaking ties by longest pattern
    so specific patterns (e.g., 'UBER EATS', 'GOOGLE ADS', 'FEDEX OFFICE') always win
    over broader patterns ('UBER', 'FEDEX').

    Resolves `account_code` for `template` (default `'schedule-c-cash'`) and, when
    `valid_accounts` is provided, validates that the resolved code exists in the active
    workspace COA (returning `None` if excluded or not present in `valid_accounts`).
    """
    norm = " ".join((norm_payee or "").strip().upper().split())
    if not norm:
        return None

    best_score: Optional[Tuple[int, int, int, int]] = None
    best_entry: Optional[Dict[str, Any]] = None

    for idx, (entry, pat, regex) in enumerate(_load_compiled_merchant_pack()):
        if norm == pat:
            score = (2, len(pat), 1, -idx)
        elif regex.search(norm):
            starts_bonus = 1 if norm.startswith(pat) else 0
            score = (1, len(pat), starts_bonus, -idx)
        else:
            continue

        if best_score is None or score > best_score:
            best_score = score
            best_entry = entry

    if best_entry is None:
        return None

    resolved_code = resolve_merchant_pack_account(
        best_entry,
        template=template,
        valid_accounts=valid_accounts,
    )
    if resolved_code is None:
        return None

    out = _copy_merchant_entry(best_entry)
    out["account_code"] = resolved_code
    return out


# =============================================================================
# Wave 5A: "Quietly Wrong" Detectors
#   1. Vendor Alias Clustering & 1-Click Merge
#   2. Personal-Card Heuristic Warning on Import
#   3. Cross-Account Duplicate Expense Detector
#   4. Missing Recurring Deposit Detector
#   5. Unified `run_quietly_wrong_checks` Aggregator
# =============================================================================

_VENDOR_DOMAIN_SUFFIX_RE = re.compile(r"\.(?:COM|NET|ORG|IO|CO|US|BIZ|INFO)\b")
_VENDOR_PUNCT_RE = re.compile(r"[^A-Z0-9\s]+")
_VENDOR_STRIP_TOKENS = frozenset(
    {
        "LLC",
        "INC",
        "INCORPORATED",
        "CORP",
        "CORPORATION",
        "CO",
        "COMPANY",
        "LTD",
        "LIMITED",
        "LLP",
        "LP",
        "PLLC",
        "PC",
        "PA",
        "CONSULTING",
        "SERVICES",
        "SERVICE",
        "SOLUTIONS",
        "GROUP",
        "PARTNERS",
        "ASSOCIATES",
        "ENTERPRISES",
        "HOLDINGS",
        "MKTP",
        "MARKETPLACE",
        "ONLINE",
        "US",
        "USA",
        "PMTS",
        "PAYMENTS",
        "PAYMENT",
        "BILLING",
        "DIGITAL",
        "STORE",
        "SHOP",
        "THE",
        "TRANSFER",
        "CHECK",
        "ZELLE",
        "VENMO",
        "WIRE",
        "ACH",
        "ATM",
        "CASH",
        "DEPOSIT",
        "WITHDRAWAL",
        "FEE",
        "INTEREST",
        "AUTOPAY",
    }
)
_VENDOR_TOKEN_ALIASES: Dict[str, str] = {
    "AMZN": "AMAZON",
    "MSFT": "MICROSOFT",
    "WM": "WALMART",
    "FEDEX": "FEDEX",
    "UPS": "UPS",
}

_PERSONAL_DRAW_PATTERNS: Tuple[re.Pattern[str], ...] = (
    # Groceries & supermarkets
    re.compile(r"\bWHOLE\s+FOODS\b"),
    re.compile(r"\bTRADER\s+JOE"),
    re.compile(r"\bKROGER\b"),
    re.compile(r"\bSAFEWAY\b"),
    re.compile(r"\bPUBLIX\b"),
    re.compile(r"\bALBERTSONS\b"),
    re.compile(r"\bWEGMANS\b"),
    re.compile(r"\bALDI\b"),
    re.compile(r"\bH-?E-?B\b"),
    re.compile(r"\bSPROUTS\b"),
    re.compile(r"\bRALPHS\b"),
    re.compile(r"\bVONS\b"),
    re.compile(r"\bMEIJER\b"),
    re.compile(r"\bFOOD\s+LION\b"),
    re.compile(r"\bSTOP\s*&\s*SHOP\b"),
    re.compile(r"\bGIANT\s+FOOD\b"),
    re.compile(r"\bINSTACART\b"),
    re.compile(r"\bGROCERY\b"),
    # Consumer streaming & entertainment
    re.compile(r"\bNETFLIX\b"),
    re.compile(r"\bHULU\b"),
    re.compile(r"\bSPOTIFY\b"),
    re.compile(r"\bDISNEY\s*(?:\+|PLUS)\b"),
    re.compile(r"\bHBO\s*MAX\b"),
    re.compile(r"\bPEACOCK\b"),
    re.compile(r"\bPARAMOUNT\s*\+?"),
    re.compile(r"\bAPPLE\s+TV\b"),
    re.compile(r"\bPLAYSTATION\b"),
    re.compile(r"\bXBOX\b"),
    re.compile(r"\bNINTENDO\b"),
    re.compile(r"\bAMC\s+THEAT"),
    re.compile(r"\bREGAL\s+CINEMA"),
    re.compile(r"\bTICKETMASTER\b"),
    re.compile(r"\bFANDANGO\b"),
    # Fitness, wellness, pharmacy, pet, salon, childcare
    re.compile(r"\bPELOTON\b"),
    re.compile(r"\bEQUINOX\b"),
    re.compile(r"\bPLANET\s+FITNESS\b"),
    re.compile(r"\bLA\s+FITNESS\b"),
    re.compile(r"\bORANGETHEORY\b"),
    re.compile(r"\bSOULCYCLE\b"),
    re.compile(r"\bYMCA\b"),
    re.compile(r"\bCVS\b"),
    re.compile(r"\bWALGREENS\b"),
    re.compile(r"\bRITE\s+AID\b"),
    re.compile(r"\bSEPHORA\b"),
    re.compile(r"\bULTA\b"),
    re.compile(r"\bPETCO\b"),
    re.compile(r"\bPETSMART\b"),
    re.compile(r"\bCHEWY\b"),
    re.compile(r"\bSALON\b"),
    re.compile(r"\bBARBER\b"),
    re.compile(r"\bDAYCARE\b"),
    re.compile(r"\bPRESCHOOL\b"),
    # Personal apparel & consumer department stores
    re.compile(r"\bNORDSTROM\b"),
    re.compile(r"\bMACY'?S\b"),
    re.compile(r"\bBLOOMINGDALE"),
    re.compile(r"\bOLD\s+NAVY\b"),
    re.compile(r"\bBANANA\s+REPUBLIC\b"),
    re.compile(r"\bLULULEMON\b"),
    re.compile(r"\bNIKE\b"),
    re.compile(r"\bZARA\b"),
    re.compile(r"\bTJ\s*MAXX\b"),
    re.compile(r"\bMARSHALLS\b"),
    re.compile(r"\bROSS\s+STORES\b"),
    re.compile(r"\bKOHL'?S\b"),
    re.compile(r"\bIKEA\b"),
    re.compile(r"\bPOTTERY\s+BARN\b"),
    re.compile(r"\bCRATE\s*&\s*BARREL\b"),
)

_OWNER_CONTRIBUTION_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bOWNER\s+CONTRIB"),
    re.compile(r"\bCAPITAL\s+CONTRIB"),
    re.compile(r"\bSHAREHOLDER\s+CONTRIB"),
    re.compile(r"\bMEMBER\s+CONTRIB"),
    re.compile(r"\bOWNER\s+DEPOSIT\b"),
    re.compile(r"\bPERSONAL\s+TRANSFER\b"),
)

_YM_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")


def _fmt_cents_exact(cents: int) -> str:
    return fmt_money(Decimal(cents) / Decimal("100"))


def _canonical_vendor_stem(name: str) -> str:
    """
    Derive a deterministic comparison stem for vendor alias clustering by stripping
    domains (.COM), store numbers, corporate suffixes (LLC, INC, CORP, CONSULTING,
    SERVICES, MKTP, etc.), and expanding common abbreviations (AMZN -> AMAZON).
    """
    s = " ".join((name or "").strip().upper().split())
    if not s:
        return ""
    s = _VENDOR_DOMAIN_SUFFIX_RE.sub(" ", s)
    s = _STORE_NUM_RE.sub(" ", s)
    s = _VENDOR_PUNCT_RE.sub(" ", s)
    raw_tokens = [tok for tok in s.split() if tok]
    if not raw_tokens:
        return ""

    kept: List[str] = []
    for tok in raw_tokens:
        if tok.isdigit():
            continue
        mapped = _VENDOR_TOKEN_ALIASES.get(tok, tok)
        if mapped in _VENDOR_STRIP_TOKENS:
            continue
        kept.append(mapped)

    if not kept:
        return ""
    return " ".join(kept).strip()


def _stems_match(stem_a: str, stem_b: str) -> bool:
    """Return True if two vendor stems are likely variants of the same vendor."""
    if not stem_a or not stem_b:
        return False
    if stem_a == stem_b:
        return len(stem_a) >= 3
    toks_a = stem_a.split()
    toks_b = stem_b.split()
    if not toks_a or not toks_b:
        return False
    # Require matching leading token (at least 4 chars) to avoid unrelated false positives
    if toks_a[0] != toks_b[0] or len(toks_a[0]) < 4:
        # Allow high-ratio single-token typo/truncation (e.g. "ACME" vs "ACMES", "PLUMB" vs "PLUMBING")
        if len(toks_a) == 1 and len(toks_b) == 1 and min(len(stem_a), len(stem_b)) >= 4:
            if stem_a[:4] == stem_b[:4]:
                return difflib.SequenceMatcher(None, stem_a, stem_b).ratio() >= 0.84
        return False

    # Same leading token (>= 4 chars): check prefix or SequenceMatcher ratio
    shorter, longer = (stem_a, stem_b) if len(stem_a) <= len(stem_b) else (stem_b, stem_a)
    if longer.startswith(shorter + " ") and len(shorter) >= 4:
        return True
    return difflib.SequenceMatcher(None, stem_a, stem_b).ratio() >= 0.84


def detect_vendor_alias_clusters(
    slug: Union[str, Path],
    *,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Read-only detector that inspects distinct `norm_payee` values in `bank_txns` and
    names in `vendors`, strips corporate/store/domain noise, and clusters likely vendor
    variants using deterministic stem + `difflib.SequenceMatcher` / token-prefix matching.

    Flags clusters whose combined cash/check/ACH/wire (non-card) spend crosses the
    `1099-NEC` reporting threshold (`$2,000` TY26 / `$600` TY25) even though every
    individual alias was below the threshold (`splits_1099_threshold: True`).
    """
    from .schema_smb import has_smb_schema
    from .workspaces import open_workspace_ledger_ro

    con = open_workspace_ledger_ro(str(slug), data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            eff_year = int(tax_year) if tax_year is not None else 2026
            thresh = get_1099_nec_threshold_cents(eff_year)
            return {
                "slug": str(slug),
                "tax_year": eff_year,
                "threshold_cents": thresh,
                "cluster_count": 0,
                "splits_1099_count": 0,
                "clusters": [],
            }

        if tax_year is None:
            max_dt_row = con.execute(
                "SELECT MAX(txn_date) AS max_dt FROM bank_txns"
            ).fetchone()
            max_dt = str(max_dt_row["max_dt"] or "") if max_dt_row else ""
            if len(max_dt) >= 4 and max_dt[:4].isdigit():
                eff_year = int(max_dt[:4])
            else:
                eff_year = 2026
        else:
            eff_year = strict_int(tax_year, "tax_year")

        threshold_cents = get_1099_nec_threshold_cents(eff_year)
        approaching_cents = threshold_cents // 2

        alias_to_vendor: Dict[str, int] = {
            str(r["norm_payee"]).strip().upper(): int(r["vendor_id"])
            for r in con.execute("SELECT norm_payee, vendor_id FROM payee_aliases").fetchall()
            if str(r["norm_payee"] or "").strip()
        }
        vendor_name_to_id: Dict[str, int] = {}
        vendor_id_to_name: Dict[int, str] = {}
        for vr in con.execute("SELECT id, name FROM vendors").fetchall():
            vid = int(vr["id"])
            vname = str(vr["name"] or "").strip()
            if vname:
                vendor_id_to_name[vid] = vname
                vendor_name_to_id[vname.upper()] = vid

        payee_stats: Dict[str, Dict[str, Any]] = {}
        tx_rows = con.execute(
            """
            SELECT bt.norm_payee,
                   bt.raw_description,
                   bt.signed_cents,
                   ba.kind AS bank_kind,
                   tr.vendor_id AS review_vendor_id,
                   tr.paired_bank_txn_id,
                   tr.target_account_code
            FROM bank_txns bt
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
            WHERE COALESCE(tr.status, 'needs_review') != 'excluded_dup'
              AND bt.txn_date >= ?
              AND bt.txn_date <= ?
            """,
            (f"{eff_year}-01-01", f"{eff_year}-12-31"),
        ).fetchall()

        for r in tx_rows:
            if r["paired_bank_txn_id"] is not None:
                continue
            if str(r["target_account_code"] or "").strip() == "1099":
                continue
            np_raw = str(r["norm_payee"] or "").strip()
            if not np_raw:
                continue
            sc = int(r["signed_cents"])
            bkind = str(r["bank_kind"] or "checking")
            if has_transfer_signal(str(r["raw_description"] or ""), np_raw, sc, bank_kind=bkind):
                continue
            key = np_raw.upper()
            st = payee_stats.setdefault(
                key,
                {
                    "payee": np_raw,
                    "stem": _canonical_vendor_stem(key),
                    "txn_count": 0,
                    "outflow_cents": 0,
                    "reportable_rail_cents": 0,
                    "card_rail_cents": 0,
                    "vendor_ids": set(),
                },
            )
            st["txn_count"] += 1
            if sc < 0:
                abs_c = abs(sc)
                st["outflow_cents"] += abs_c
                if bkind.lower() == "credit_card":
                    st["card_rail_cents"] += abs_c
                else:
                    st["reportable_rail_cents"] += abs_c
            if r["review_vendor_id"] is not None:
                st["vendor_ids"].add(int(r["review_vendor_id"]))
            if key in alias_to_vendor:
                st["vendor_ids"].add(alias_to_vendor[key])
            if key in vendor_name_to_id:
                st["vendor_ids"].add(vendor_name_to_id[key])

        # Also include vendors from the `vendors` directory so an unlinked bank payee
        # variant still clusters with an existing vendor record.
        for vname_u, vid in vendor_name_to_id.items():
            if vname_u not in payee_stats:
                payee_stats[vname_u] = {
                    "payee": vendor_id_to_name[vid],
                    "stem": _canonical_vendor_stem(vname_u),
                    "txn_count": 0,
                    "outflow_cents": 0,
                    "reportable_rail_cents": 0,
                    "card_rail_cents": 0,
                    "vendor_ids": {vid},
                }
    finally:
        con.close()

    # Deterministic union-find clustering over distinct payees with non-empty stems
    keys = sorted(k for k, v in payee_stats.items() if len(v["stem"]) >= 3)
    parent: Dict[str, str] = {k: k for k in keys}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for i in range(len(keys)):
        ka = keys[i]
        sa = payee_stats[ka]["stem"]
        for j in range(i + 1, len(keys)):
            kb = keys[j]
            sb = payee_stats[kb]["stem"]
            if _stems_match(sa, sb):
                _union(ka, kb)

    grouped: Dict[str, List[str]] = {}
    for k in keys:
        grouped.setdefault(_find(k), []).append(k)

    clusters: List[Dict[str, Any]] = []
    for root, member_keys in grouped.items():
        if len(member_keys) < 2:
            continue

        # Skip clusters where every member is already merged under the exact same vendor_id
        # via `payee_aliases` / `vendors`.
        resolved_vids: List[Optional[int]] = []
        for mk in member_keys:
            vids = payee_stats[mk]["vendor_ids"]
            resolved_vids.append(next(iter(vids)) if len(vids) == 1 else None)
        if resolved_vids[0] is not None and all(v == resolved_vids[0] for v in resolved_vids):
            continue

        members: List[Dict[str, Any]] = []
        for mk in sorted(member_keys):
            st = payee_stats[mk]
            members.append(
                {
                    "payee": st["payee"],
                    "norm_key": mk,
                    "stem": st["stem"],
                    "txn_count": st["txn_count"],
                    "outflow_cents": st["outflow_cents"],
                    "reportable_rail_cents": st["reportable_rail_cents"],
                    "card_rail_cents": st["card_rail_cents"],
                    "vendor_ids": sorted(st["vendor_ids"]),
                }
            )

        combined_outflow = sum(m["outflow_cents"] for m in members)
        combined_rep = sum(m["reportable_rail_cents"] for m in members)
        combined_card = sum(m["card_rail_cents"] for m in members)
        max_indiv_rep = max(m["reportable_rail_cents"] for m in members)

        splits_1099 = (combined_rep >= threshold_cents) and (max_indiv_rep < threshold_cents)
        approaches_1099 = (
            (not splits_1099)
            and (combined_rep >= approaching_cents)
            and (max_indiv_rep < threshold_cents)
        )

        # Pick canonical suggestion: prefer an existing vendor name, else highest-spend/shortest name
        existing_vids = sorted({vid for m in members for vid in m["vendor_ids"]})
        if existing_vids and existing_vids[0] in vendor_id_to_name:
            suggested_canonical = vendor_id_to_name[existing_vids[0]]
        else:
            best_m = min(
                members,
                key=lambda m: (-m["reportable_rail_cents"], -m["outflow_cents"], len(m["payee"]), m["payee"]),
            )
            suggested_canonical = best_m["payee"]

        alias_names = [m["payee"] for m in members]
        if splits_1099:
            reason = (
                f"Likely vendor aliases ({', '.join(alias_names)}) are each below the TY{eff_year} "
                f"1099-NEC threshold ({_fmt_cents_exact(threshold_cents)}), but combined reportable "
                f"cash/check/ACH spend is {_fmt_cents_exact(combined_rep)}."
            )
            severity = "high"
        elif approaches_1099:
            reason = (
                f"Likely vendor aliases ({', '.join(alias_names)}) combine to "
                f"{_fmt_cents_exact(combined_rep)} on reportable rails (>= 50% of TY{eff_year} "
                f"1099-NEC threshold {_fmt_cents_exact(threshold_cents)})."
            )
            severity = "medium"
        else:
            reason = (
                f"Likely vendor aliases ({', '.join(alias_names)}) share canonical stem "
                f"'{payee_stats[root]['stem']}' (combined spend {_fmt_cents_exact(combined_outflow)})."
            )
            severity = "info"

        clusters.append(
            {
                "cluster_key": payee_stats[root]["stem"],
                "suggested_canonical": suggested_canonical,
                "aliases": alias_names,
                "members": members,
                "alias_count": len(members),
                "combined_outflow_cents": combined_outflow,
                "combined_reportable_rail_cents": combined_rep,
                "combined_card_rail_cents": combined_card,
                "max_individual_reportable_rail_cents": max_indiv_rep,
                "threshold_cents": threshold_cents,
                "splits_1099_threshold": splits_1099,
                "approaches_1099_threshold": approaches_1099,
                "severity": severity,
                "reason": reason,
            }
        )

    clusters.sort(
        key=lambda c: (
            not c["splits_1099_threshold"],
            not c["approaches_1099_threshold"],
            -c["combined_reportable_rail_cents"],
            -c["combined_outflow_cents"],
            c["suggested_canonical"].upper(),
        )
    )

    return {
        "slug": str(slug),
        "tax_year": eff_year,
        "threshold_cents": threshold_cents,
        "cluster_count": len(clusters),
        "splits_1099_count": sum(1 for c in clusters if c["splits_1099_threshold"]),
        "clusters": clusters,
    }


def merge_vendor_aliases(
    slug: str,
    canonical_payee: str,
    alias_payees: Iterable[str],
    *,
    actor: str = "cpa",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    1-click vendor alias merge: ensures a canonical vendor record exists in `vendors`,
    maps `canonical_payee` and every name in `alias_payees` to that `vendor_id` in
    `payee_aliases`, and links any unposted `txn_review` rows matching those aliases
    (with append-only `review_events` audit entries).
    """
    from .ledger import _safe_rollback, _utc_now_iso
    from .schema_smb import ensure_smb_schema
    from .workspaces import open_workspace_ledger

    canon_clean = " ".join(str(canonical_payee or "").strip().split())
    if not canon_clean:
        raise ValueError("canonical_payee must be a non-empty string.")
    actor_clean = str(actor or "cpa").strip() or "cpa"

    alias_keys: List[str] = []
    seen_keys: Set[str] = set()
    for raw in [canon_clean, *list(alias_payees or [])]:
        k = " ".join(str(raw or "").strip().upper().split())
        if k and k not in seen_keys:
            seen_keys.add(k)
            alias_keys.append(k)

    now = _utc_now_iso()
    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        existing = con.execute(
            "SELECT id, name FROM vendors WHERE UPPER(TRIM(name)) = ?",
            (canon_clean.upper(),),
        ).fetchone()
        if existing is not None:
            vendor_id = int(existing["id"])
            canonical_name = str(existing["name"])
        else:
            cur = con.execute(
                """
                INSERT INTO vendors(
                    name, tax_classification, w9_status, tin_last4,
                    is_legal_or_medical, notes, created_at
                ) VALUES (?, 'unknown', 'missing', '', 0, '', ?)
                """,
                (canon_clean, now),
            )
            vendor_id = int(cur.lastrowid)
            canonical_name = canon_clean

        for ak in alias_keys:
            con.execute(
                "INSERT OR REPLACE INTO payee_aliases(norm_payee, vendor_id) VALUES (?, ?)",
                (ak, vendor_id),
            )

        # Retroactively link unposted txn_review rows whose norm_payee matches any merged alias
        updated_review_txns = 0
        if alias_keys:
            ph = ",".join("?" for _ in alias_keys)
            rows = con.execute(
                f"""
                SELECT tr.bank_txn_id, tr.vendor_id, bt.norm_payee
                FROM txn_review tr
                JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                WHERE tr.status NOT IN ('posted', 'excluded_dup')
                  AND UPPER(TRIM(bt.norm_payee)) IN ({ph})
                  AND COALESCE(tr.vendor_id, -1) != ?
                """,
                [*alias_keys, vendor_id],
            ).fetchall()
            for r in rows:
                bid = int(r["bank_txn_id"])
                before_obj = {"vendor_id": r["vendor_id"]}
                after_obj = {"vendor_id": vendor_id, "canonical_payee": canonical_name}
                con.execute(
                    "UPDATE txn_review SET vendor_id = ?, updated_at = ? WHERE bank_txn_id = ?",
                    (vendor_id, now, bid),
                )
                con.execute(
                    """
                    INSERT INTO review_events(bank_txn_id, actor, action, before_json, after_json, created_at)
                    VALUES (?, ?, 'merge_vendor_alias', ?, ?, ?)
                    """,
                    (
                        bid,
                        actor_clean,
                        json.dumps(before_obj, sort_keys=True),
                        json.dumps(after_obj, sort_keys=True),
                        now,
                    ),
                )
                updated_review_txns += 1

        all_aliases = [
            str(r["norm_payee"])
            for r in con.execute(
                "SELECT norm_payee FROM payee_aliases WHERE vendor_id = ? ORDER BY norm_payee ASC",
                (vendor_id,),
            ).fetchall()
        ]

        con.execute("COMMIT")
        in_tx = False
        return {
            "vendor_id": vendor_id,
            "canonical_payee": canonical_name,
            "merged_aliases": alias_keys,
            "all_aliases": all_aliases,
            "updated_review_txns": updated_review_txns,
            "actor": actor_clean,
            "updated_at": now,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def _is_personal_draw_merchant(norm_upper: str, raw_upper: str) -> bool:
    if _PERSONAL_TRANSFER_RE.search(norm_upper) or _PERSONAL_TRANSFER_RE.search(raw_upper):
        return True
    if _matches_any(_PERSONAL_DRAW_PATTERNS, norm_upper, raw_upper):
        return True
    if _matches_any(_AMBIGUOUS_RETAIL_PATTERNS, norm_upper, raw_upper):
        return True
    return False


def evaluate_personal_card_batch(
    parsed_rows: Iterable[Dict[str, Any]],
    *,
    min_rows: int = 4,
) -> Optional[Dict[str, Any]]:
    """
    Deterministic personal-card heuristic for credit-card statement imports.
    Returns a non-blocking warning dict when `>= min_rows` charge rows are present and
    strictly `> 50%` match consumer/personal-draw merchant patterns; else `None`.
    """
    min_r = strict_int(min_rows, "min_rows")
    if min_r < 1:
        raise ValueError("min_rows must be >= 1")

    rows_list = list(parsed_rows or [])
    if not rows_list:
        return None

    # Evaluate credit-card charge outflows (exclude card-payment inflows when signed_cents is present)
    charge_rows: List[Dict[str, Any]] = []
    has_signed = any(r.get("signed_cents") is not None for r in rows_list)
    if has_signed:
        for r in rows_list:
            sc = r.get("signed_cents")
            if sc is not None and int(sc) < 0:
                charge_rows.append(r)
    else:
        charge_rows = rows_list

    total_count = len(charge_rows)
    if total_count < min_r:
        return None

    matched_count = 0
    sample_payees: List[str] = []
    seen_samples: Set[str] = set()

    for r in charge_rows:
        raw_desc = str(r.get("raw_description") or "")
        norm_p = str(r.get("norm_payee") or "")
        raw_u = " ".join(raw_desc.upper().split())
        norm_u = " ".join(norm_p.upper().split()) if norm_p else normalize_payee(raw_u)
        if _is_personal_draw_merchant(norm_u, raw_u):
            matched_count += 1
            label = norm_u or raw_u
            if label and label not in seen_samples:
                seen_samples.add(label)
                sample_payees.append(label)

    # Exact integer check for strictly > 50% (zero float arithmetic)
    if matched_count * 2 <= total_count:
        return None

    pct_whole = (matched_count * 100) // total_count
    ratio_bps = (matched_count * 10000) // total_count
    examples = ", ".join(sample_payees[:3])
    return {
        "warning_code": "possible_personal_card",
        "severity": "warning",
        "matched_rows": matched_count,
        "evaluated_rows": total_count,
        "personal_ratio_bps": ratio_bps,
        "sample_payees": sample_payees[:5],
        "message": (
            f"Possible personal credit card detected: {matched_count} of {total_count} "
            f"charge(s) ({pct_whole}%) match consumer/personal-draw patterns"
            f"{f' (e.g., {examples})' if examples else ''}. "
            f"Verify whether this card is personal or commingled before categorizing charges as business expenses."
        ),
    }


def detect_cross_account_duplicates(
    slug: Union[str, Path],
    *,
    window_days: int = 5,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Read-only detector that flags pairs of outflow transactions with identical exact
    `abs(signed_cents)` and matching normalized/canonical vendor across *different*
    `bank_account_id`s within `±window_days`, excluding paired transfers and transfer lines.
    """
    from .schema_smb import has_smb_schema
    from .workspaces import open_workspace_ledger_ro

    win = strict_int(window_days, "window_days")
    if win < 0:
        raise ValueError("window_days must be >= 0")

    con = open_workspace_ledger_ro(str(slug), data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return []

        alias_to_vendor: Dict[str, int] = {
            str(r["norm_payee"]).strip().upper(): int(r["vendor_id"])
            for r in con.execute("SELECT norm_payee, vendor_id FROM payee_aliases").fetchall()
            if str(r["norm_payee"] or "").strip()
        }
        vendor_id_to_name: Dict[int, str] = {
            int(r["id"]): str(r["name"] or "").strip()
            for r in con.execute("SELECT id, name FROM vendors").fetchall()
        }

        rows = con.execute(
            """
            SELECT bt.id,
                   bt.bank_account_id,
                   ba.account_code,
                   ba.institution,
                   ba.last4,
                   ba.kind AS bank_kind,
                   bt.txn_date,
                   bt.raw_description,
                   bt.norm_payee,
                   bt.signed_cents,
                   COALESCE(tr.status, 'needs_review') AS status,
                   tr.target_account_code,
                   tr.vendor_id,
                   tr.paired_bank_txn_id
            FROM bank_txns bt
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
            WHERE bt.signed_cents < 0
              AND COALESCE(tr.status, 'needs_review') != 'excluded_dup'
              AND tr.paired_bank_txn_id IS NULL
            ORDER BY bt.txn_date ASC, bt.id ASC
            """
        ).fetchall()
    finally:
        con.close()

    by_amount: Dict[int, List[Dict[str, Any]]] = {}
    for r in rows:
        target_acct = str(r["target_account_code"] or "").strip()
        if target_acct == "1099":
            continue
        raw_desc = str(r["raw_description"] or "")
        norm_p = str(r["norm_payee"] or "").strip()
        sc = int(r["signed_cents"])
        bkind = str(r["bank_kind"] or "checking")
        if has_transfer_signal(raw_desc, norm_p, sc, bank_kind=bkind):
            continue
        try:
            dt = datetime.date.fromisoformat(str(r["txn_date"]))
        except ValueError:
            continue

        norm_u = norm_p.upper()
        vid = int(r["vendor_id"]) if r["vendor_id"] is not None else alias_to_vendor.get(norm_u)
        stem = _canonical_vendor_stem(norm_u)
        if not norm_u and vid is None:
            continue

        item = {
            "id": int(r["id"]),
            "bank_account_id": int(r["bank_account_id"]),
            "account_code": str(r["account_code"]),
            "institution": str(r["institution"] or ""),
            "last4": str(r["last4"] or ""),
            "bank_kind": bkind,
            "txn_date": str(r["txn_date"]),
            "_dt": dt,
            "raw_description": raw_desc,
            "norm_payee": norm_p,
            "_norm_u": norm_u,
            "_stem": stem,
            "_vendor_id": vid,
            "signed_cents": sc,
            "status": str(r["status"]),
        }
        by_amount.setdefault(abs(sc), []).append(item)

    def _acct_label(it: Dict[str, Any]) -> str:
        inst = it["institution"].strip()
        last4 = it["last4"].strip()
        if inst and last4:
            return f"{inst} (..{last4})"
        return inst or it["account_code"]

    findings: List[Dict[str, Any]] = []
    for abs_cents, items in by_amount.items():
        if len(items) < 2:
            continue
        for i in range(len(items)):
            a = items[i]
            for j in range(i + 1, len(items)):
                b = items[j]
                if a["bank_account_id"] == b["bank_account_id"]:
                    continue
                days_apart = abs((a["_dt"] - b["_dt"]).days)
                if days_apart > win:
                    continue

                same_vendor = False
                if a["_vendor_id"] is not None and b["_vendor_id"] is not None:
                    same_vendor = a["_vendor_id"] == b["_vendor_id"]
                if not same_vendor and a["_norm_u"] and a["_norm_u"] == b["_norm_u"]:
                    same_vendor = True
                if not same_vendor and a["_stem"] and b["_stem"] and _stems_match(a["_stem"], b["_stem"]):
                    same_vendor = True
                if not same_vendor:
                    continue

                if a["_vendor_id"] is not None and a["_vendor_id"] in vendor_id_to_name:
                    canon_vendor = vendor_id_to_name[a["_vendor_id"]]
                else:
                    canon_vendor = a["norm_payee"] or b["norm_payee"]

                findings.append(
                    {
                        "finding_type": "cross_account_duplicate_expense",
                        "severity": "high",
                        "amount_cents": abs_cents,
                        "days_apart": days_apart,
                        "canonical_vendor": canon_vendor,
                        "txn_a": {
                            "bank_txn_id": a["id"],
                            "bank_account_id": a["bank_account_id"],
                            "account_code": a["account_code"],
                            "bank_kind": a["bank_kind"],
                            "institution": a["institution"],
                            "txn_date": a["txn_date"],
                            "norm_payee": a["norm_payee"],
                            "raw_description": a["raw_description"],
                            "signed_cents": a["signed_cents"],
                            "status": a["status"],
                        },
                        "txn_b": {
                            "bank_txn_id": b["id"],
                            "bank_account_id": b["bank_account_id"],
                            "account_code": b["account_code"],
                            "bank_kind": b["bank_kind"],
                            "institution": b["institution"],
                            "txn_date": b["txn_date"],
                            "norm_payee": b["norm_payee"],
                            "raw_description": b["raw_description"],
                            "signed_cents": b["signed_cents"],
                            "status": b["status"],
                        },
                        "reason": (
                            f"Possible duplicate expense of {_fmt_cents_exact(abs_cents)} to {canon_vendor} "
                            f"across {_acct_label(a)} ({a['txn_date']}) and {_acct_label(b)} "
                            f"({b['txn_date']}, ±{days_apart}d)."
                        ),
                    }
                )

    findings.sort(
        key=lambda f: (
            -f["amount_cents"],
            f["days_apart"],
            f["txn_a"]["bank_txn_id"],
            f["txn_b"]["bank_txn_id"],
        )
    )
    return findings


def _prev_ym(ym: str) -> str:
    year = int(ym[:4])
    month = int(ym[5:7])
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def detect_missing_recurring_deposits(
    slug: Union[str, Path],
    *,
    as_of_month: Optional[str] = None,
    min_prior_months: int = 3,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Read-only detector that finds recurring monthly inflows (same normalized payee
    appearing in `>= min_prior_months` consecutive prior months, excluding transfers
    and owner contributions) that are absent in `as_of_month` (defaulting to the
    latest statement month in the workspace).
    """
    from .schema_smb import has_smb_schema
    from .workspaces import open_workspace_ledger_ro

    min_m = strict_int(min_prior_months, "min_prior_months")
    if min_m < 1:
        raise ValueError("min_prior_months must be >= 1")

    target_ym: Optional[str] = None
    if as_of_month is not None:
        target_ym = str(as_of_month).strip()
        if not _YM_RE.match(target_ym):
            raise ValueError(f"as_of_month must be in 'YYYY-MM' format (got {as_of_month!r}).")

    con = open_workspace_ledger_ro(str(slug), data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return []

        if target_ym is None:
            row_max = con.execute(
                """
                SELECT MAX(substr(bt.txn_date, 1, 7)) AS max_ym
                FROM bank_txns bt
                JOIN bank_accounts ba ON ba.id = bt.bank_account_id
                LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
                WHERE ba.kind != 'credit_card'
                  AND COALESCE(tr.status, 'needs_review') != 'excluded_dup'
                """
            ).fetchone()
            max_ym = str(row_max["max_ym"] or "").strip() if row_max else ""
            if not _YM_RE.match(max_ym):
                return []
            target_ym = max_ym

        rows = con.execute(
            """
            SELECT bt.txn_date,
                   bt.raw_description,
                   bt.norm_payee,
                   bt.signed_cents,
                   ba.kind AS bank_kind,
                   tr.target_account_code,
                   tr.paired_bank_txn_id
            FROM bank_txns bt
            JOIN bank_accounts ba ON ba.id = bt.bank_account_id
            LEFT JOIN txn_review tr ON tr.bank_txn_id = bt.id
            WHERE bt.signed_cents > 0
              AND ba.kind != 'credit_card'
              AND COALESCE(tr.status, 'needs_review') != 'excluded_dup'
              AND tr.paired_bank_txn_id IS NULL
            ORDER BY bt.txn_date ASC, bt.id ASC
            """
        ).fetchall()
    finally:
        con.close()

    # Map norm_payee_upper -> {ym: total_cents}
    by_payee_months: Dict[str, Dict[str, int]] = {}
    display_names: Dict[str, str] = {}

    for r in rows:
        target_acct = str(r["target_account_code"] or "").strip()
        if target_acct in ("1099", "3100", "3200", "3300"):
            continue
        raw_desc = str(r["raw_description"] or "")
        norm_p = str(r["norm_payee"] or "").strip()
        if not norm_p:
            continue
        sc = int(r["signed_cents"])
        bkind = str(r["bank_kind"] or "checking")
        if has_transfer_signal(raw_desc, norm_p, sc, bank_kind=bkind):
            continue
        raw_u = " ".join(raw_desc.upper().split())
        norm_u = " ".join(norm_p.upper().split())
        if _matches_any(_OWNER_CONTRIBUTION_PATTERNS, norm_u, raw_u):
            continue

        ym = str(r["txn_date"] or "")[:7]
        if not _YM_RE.match(ym):
            continue

        display_names.setdefault(norm_u, norm_p)
        m_map = by_payee_months.setdefault(norm_u, {})
        m_map[ym] = m_map.get(ym, 0) + sc

    findings: List[Dict[str, Any]] = []
    assert target_ym is not None
    for norm_u, m_map in by_payee_months.items():
        if target_ym in m_map:
            continue

        consecutive: List[str] = []
        cur = _prev_ym(target_ym)
        while cur in m_map:
            consecutive.append(cur)
            cur = _prev_ym(cur)

        if len(consecutive) < min_m:
            continue

        consecutive.reverse()
        prior_totals = [m_map[ym] for ym in consecutive]
        avg_cents = sum(prior_totals) // len(prior_totals)
        last_seen_month = consecutive[-1]
        last_seen_cents = m_map[last_seen_month]
        display_payee = display_names[norm_u]

        ask_prompt = (
            f"We noticed a recurring monthly deposit from {display_payee} "
            f"(avg {_fmt_cents_exact(avg_cents)}/mo for the prior {len(consecutive)} consecutive months "
            f"through {last_seen_month}), but no deposit appeared in {target_ym}. "
            f"Was this payment delayed, deposited into a different account, or did the contract end?"
        )
        findings.append(
            {
                "finding_type": "missing_recurring_deposit",
                "severity": "medium",
                "norm_payee": display_payee,
                "as_of_month": target_ym,
                "consecutive_prior_months": len(consecutive),
                "prior_months": consecutive,
                "last_seen_month": last_seen_month,
                "last_seen_cents": last_seen_cents,
                "avg_monthly_cents": avg_cents,
                "ask_client_prompt": ask_prompt,
                "reason": (
                    f"Recurring monthly deposit from {display_payee} ({len(consecutive)} consecutive "
                    f"prior months, avg {_fmt_cents_exact(avg_cents)}/mo) is missing in {target_ym}."
                ),
            }
        )

    findings.sort(
        key=lambda f: (
            -f["avg_monthly_cents"],
            -f["consecutive_prior_months"],
            f["norm_payee"].upper(),
        )
    )
    return findings


def run_quietly_wrong_checks(
    slug: Union[str, Path],
    *,
    tax_year: Optional[int] = None,
    window_days: int = 5,
    as_of_month: Optional[str] = None,
    min_prior_months: int = 3,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Unified read-only aggregator for Wave 5A "Quietly Wrong" detectors:
      - Vendor alias clusters & 1099-NEC threshold split detection
      - Cross-account duplicate expense detection
      - Missing recurring monthly deposit detection
    """
    clusters_res = detect_vendor_alias_clusters(slug, tax_year=tax_year, data_dir=data_dir)
    cross_dups = detect_cross_account_duplicates(slug, window_days=window_days, data_dir=data_dir)
    missing_deps = detect_missing_recurring_deposits(
        slug,
        as_of_month=as_of_month,
        min_prior_months=min_prior_months,
        data_dir=data_dir,
    )
    return {
        "slug": str(slug),
        "vendor_alias_clusters": clusters_res,
        "cross_account_duplicates": cross_dups,
        "missing_recurring_deposits": missing_deps,
        "summary": {
            "vendor_alias_cluster_count": clusters_res["cluster_count"],
            "splits_1099_threshold_count": clusters_res["splits_1099_count"],
            "cross_account_duplicate_count": len(cross_dups),
            "missing_recurring_deposit_count": len(missing_deps),
            "total_findings": (
                clusters_res["cluster_count"] + len(cross_dups) + len(missing_deps)
            ),
        },
    }
