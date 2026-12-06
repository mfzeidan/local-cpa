"""
Deterministic SMB Payee Normalization, Accounting Guardrails, and Open US Merchant Pack
for LocalCPA v0.3+.

Zero external dependencies, zero float math on money, zero LLM calls.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .tax_tables import DE_MINIMIS_SAFE_HARBOR_CENTS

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
    re.compile(r"\bTOAST\b"),
    re.compile(r"\bPAYPAL\s+(?:TRANSFER|INST\s+XFER|PAYOUT)\b"),
)

_PROCESSOR_DEPOSIT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSTRIPE\b"),
    re.compile(r"\bSQUARE\b"),
    re.compile(r"(?:^|\b)SQ\s*\*"),
    re.compile(r"\bSHOPIFY\b"),
    re.compile(r"(?:^|\b)SP\s*\*"),
    re.compile(r"\bTOAST\b"),
    re.compile(r"(?:^|\b)TST\s*\*"),
    re.compile(r"\bPAYPAL\b"),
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
    if not (_AWS_RE.search(norm_upper) or _AWS_RE.search(raw_upper)):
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
    if _matches_any(_PROCESSOR_BLOCK_PATTERNS, norm_upper, raw_upper):
        return (
            True,
            "Payment processor transaction cannot be auto-approved; verify 1099-K gross-up for merchant fees.",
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
) -> Dict[str, Any]:
    """
    Evaluate deterministic CPA accounting & tax guardrails for a single bank/card statement line.

    Uses LocalCPA's universal cash-flow sign convention:
      - signed_cents < 0: Outflow / Spend / Card Purchase / Fee
      - signed_cents > 0: Inflow / Deposit / Refund / Credit-Card Payoff
    """
    if isinstance(signed_cents, bool) or not isinstance(signed_cents, int):
        raise ValueError("signed_cents must be an integer (exact cents).")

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

    # 7. $2,500+ de minimis safe harbor capitalization review on non-transfer/non-tax/non-payroll outflows
    if (
        signed_cents <= -DE_MINIMIS_SAFE_HARBOR_CENTS
        and not is_transfer
        and not is_tax
        and not is_payroll
    ):
        flags.append("de_minimis_2500_review")
        de_minimis_flag = True
        explanations.append(
            "Outflow meets or exceeds the $2,500 de minimis safe harbor threshold (Treas. Reg. § 1.263(a)-1(f)): review for fixed-asset capitalization vs. immediate expense."
        )

    return {
        "flags": flags,
        "auto_approve_blocked": auto_approve_blocked,
        "block_reason": block_reason,
        "de_minimis_flag": de_minimis_flag,
        "suggested_account_code": suggested_account_code,
        "explanation": " ".join(explanations),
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
        entry_copy = {
            "pattern": pat,
            "match_type": mtype,
            "account_code": str(item["account_code"]).strip(),
            "merchant_name": str(item["merchant_name"]).strip(),
            "note": str(item.get("note", "")).strip(),
            "is_tpso": bool(item.get("is_tpso", False)),
        }
        compiled.append((entry_copy, pat, _compile_merchant_pattern(pat, mtype)))
    return tuple(compiled)


def load_merchant_pack() -> List[Dict[str, Any]]:
    """Return a copy of all entries in the bundled Open US Merchant Pack."""
    return [dict(entry) for entry, _, _ in _load_compiled_merchant_pack()]


def lookup_merchant_pack(norm_payee: str) -> Optional[Dict[str, Any]]:
    """
    Look up a normalized payee against the bundled Apache-2.0 Open US Merchant Pack.
    Prefers exact match, then startswith, then contains, breaking ties by longest pattern
    so specific patterns (e.g., 'UBER EATS', 'GOOGLE ADS', 'FEDEX OFFICE') always win
    over broader patterns ('UBER', 'FEDEX').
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

    return dict(best_entry) if best_entry is not None else None
