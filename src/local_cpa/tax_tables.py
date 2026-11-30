"""
Statutory US federal tax tables and Schedule C line mappings for LocalCPA v0.3+.

All monetary thresholds are stored in exact integer cents and all percentages
are stored in exact integer basis points (10000 = 100%, 5000 = 50%, 0 = 0%).
Zero floating-point literals or external dependencies.
"""
from __future__ import annotations

from typing import Dict, Tuple

SUPPORTED_TAX_YEARS: Tuple[int, ...] = (2025, 2026)

# Form 1099-NEC / 1099-MISC reporting thresholds (integer cents)
# Authority:
#   - TY2025: IRC § 6041(a) / § 6041A(a) ($600 threshold)
#   - TY2026: IRC § 6041(a) / § 6041A(a) as amended by OBBBA ($2,000 threshold;
#             indexed for inflation beginning TY2027)
NEC_1099_THRESHOLD_CENTS: Dict[int, int] = {
    2025: 600_00,
    2026: 2000_00,
}

# Form 1099-K third-party settlement organization (TPSO) reporting thresholds:
# (gross_payments_cents, transaction_count)
# Authority: IRC § 6050W(e) as restored by OBBBA ($20,000 AND 200 transactions)
K_1099_THRESHOLD: Dict[int, Tuple[int, int]] = {
    2025: (20000_00, 200),
    2026: (20000_00, 200),
}

# Tangible property de minimis safe harbor capitalization thresholds (integer cents)
# Authority: Treas. Reg. § 1.263(a)-1(f)(1)(ii) ($2,500 without AFS) and
#            Treas. Reg. § 1.263(a)-1(f)(1)(i) ($5,000 with Applicable Financial Statement)
DE_MINIMIS_SAFE_HARBOR_CENTS: int = 2500_00
DE_MINIMIS_AFS_SAFE_HARBOR_CENTS: int = 5000_00

# Business meals deductibility limit (basis points: 5000 = 50%)
# Authority: IRC § 274(n)
MEALS_DEDUCTIBILITY_BPS: int = 5000

# Form 1040-ES Prior-Year Estimated Tax Safe Harbor
# Authority: IRC § 6654(d)(1)(C) (100% of prior-year tax, or 110% if prior-year AGI
# exceeds $150,000, or $75,000 for Married Filing Separately)
SAFE_HARBOR_PRIOR_TAX_BPS: Dict[str, int] = {
    "standard": 10000,
    "high_agi": 11000,
}

SAFE_HARBOR_HIGH_AGI_CENTS: Dict[str, int] = {
    "single": 150000_00,
    "mfj": 150000_00,
    "hoh": 150000_00,
    "mfs": 75000_00,
}

# Statutory authority citations for workpaper footnotes
TAX_AUTHORITIES: Dict[str, str] = {
    "1099_nec_2025": "IRC § 6041(a) / § 6041A(a) ($600 reporting threshold for TY2025)",
    "1099_nec_2026": "IRC § 6041(a) / § 6041A(a) as amended by OBBBA ($2,000 reporting threshold for TY2026)",
    "1099_k": "IRC § 6050W(e) as restored by OBBBA ($20,000 gross payments and 200 transactions)",
    "de_minimis_safe_harbor": "Treas. Reg. § 1.263(a)-1(f) ($2,500 per item/invoice without AFS; $5,000 with AFS)",
    "meals_limit": "IRC § 274(n) (50% deductibility limit on business meals)",
    "nondeductible_penalties": "IRC § 162(f) (0% deductibility for government fines and penalties)",
    "safe_harbor_1040es": "IRC § 6654(d)(1)(C) (100% prior-year tax; 110% if prior-year AGI > $150,000 / $75,000 MFS)",
}

# Canonical Schedule C (Form 1040) line metadata, ordered for Lead Sheet reporting
SCHEDULE_C_LINES: Dict[str, Dict[str, object]] = {
    "L1_gross_receipts": {
        "form_line": "1",
        "label": "Gross receipts or sales",
        "part": "Part I",
        "order": 10,
    },
    "L2_returns_allowances": {
        "form_line": "2",
        "label": "Returns and allowances",
        "part": "Part I",
        "order": 20,
    },
    "L6_other_income": {
        "form_line": "6",
        "label": "Other income",
        "part": "Part I",
        "order": 30,
    },
    "L36_purchases": {
        "form_line": "36",
        "label": "Purchases (COGS)",
        "part": "Part III",
        "order": 40,
    },
    "L38_materials_supplies": {
        "form_line": "38",
        "label": "Materials and supplies (COGS)",
        "part": "Part III",
        "order": 50,
    },
    "L8_advertising": {
        "form_line": "8",
        "label": "Advertising",
        "part": "Part II",
        "order": 80,
    },
    "L9_car_truck": {
        "form_line": "9",
        "label": "Car and truck expenses",
        "part": "Part II",
        "order": 90,
    },
    "L10_commissions": {
        "form_line": "10",
        "label": "Commissions and fees",
        "part": "Part II",
        "order": 100,
    },
    "L11_contract_labor": {
        "form_line": "11",
        "label": "Contract labor",
        "part": "Part II",
        "order": 110,
    },
    "L13_depreciation": {
        "form_line": "13",
        "label": "Depreciation and section 179 expense deduction",
        "part": "Part II",
        "order": 130,
    },
    "L14_employee_benefits": {
        "form_line": "14",
        "label": "Employee benefit programs",
        "part": "Part II",
        "order": 140,
    },
    "L15_insurance": {
        "form_line": "15",
        "label": "Insurance (other than health)",
        "part": "Part II",
        "order": 150,
    },
    "L16a_mortgage_interest": {
        "form_line": "16a",
        "label": "Interest: Mortgage (paid to banks, etc.)",
        "part": "Part II",
        "order": 161,
    },
    "L16b_other_interest": {
        "form_line": "16b",
        "label": "Interest: Other",
        "part": "Part II",
        "order": 162,
    },
    "L17_legal_professional": {
        "form_line": "17",
        "label": "Legal and professional services",
        "part": "Part II",
        "order": 170,
    },
    "L18_office_expense": {
        "form_line": "18",
        "label": "Office expense",
        "part": "Part II",
        "order": 180,
    },
    "L20a_equipment_rent": {
        "form_line": "20a",
        "label": "Rent or lease: Vehicles, machinery, and equipment",
        "part": "Part II",
        "order": 201,
    },
    "L20b_property_rent": {
        "form_line": "20b",
        "label": "Rent or lease: Other business property",
        "part": "Part II",
        "order": 202,
    },
    "L21_repairs": {
        "form_line": "21",
        "label": "Repairs and maintenance",
        "part": "Part II",
        "order": 210,
    },
    "L22_supplies": {
        "form_line": "22",
        "label": "Supplies",
        "part": "Part II",
        "order": 220,
    },
    "L23_taxes_licenses": {
        "form_line": "23",
        "label": "Taxes and licenses",
        "part": "Part II",
        "order": 230,
    },
    "L24a_travel": {
        "form_line": "24a",
        "label": "Travel",
        "part": "Part II",
        "order": 241,
    },
    "L24b_meals": {
        "form_line": "24b",
        "label": "Deductible meals (50% limit)",
        "part": "Part II",
        "order": 242,
    },
    "L25_utilities": {
        "form_line": "25",
        "label": "Utilities",
        "part": "Part II",
        "order": 250,
    },
    "L26_wages": {
        "form_line": "26",
        "label": "Wages",
        "part": "Part II",
        "order": 260,
    },
    "L27a_other_expenses": {
        "form_line": "27a",
        "label": "Other expenses (Part V)",
        "part": "Part V",
        "order": 271,
    },
    "NONE_nondeductible": {
        "form_line": "N/A",
        "label": "Nondeductible items (Book only)",
        "part": "Reconciliation",
        "order": 900,
    },
    "NONE_balance_sheet": {
        "form_line": "N/A",
        "label": "Balance sheet / equity (not on Schedule C)",
        "part": "Balance Sheet",
        "order": 990,
    },
}

# Default account_code -> Schedule C tax mapping covering every account in SCHEDULE_C_ACCOUNTS
DEFAULT_SCHEDULE_C_TAX_MAP: Dict[str, Dict[str, object]] = {
    # Assets & Liabilities (0% tax impact on Schedule C)
    "1010": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "asset",
        "cash_flow_section": "cash",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "1020": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "asset",
        "cash_flow_section": "cash",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "1099": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "asset",
        "cash_flow_section": "operating",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "1500": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "asset",
        "cash_flow_section": "investing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "1510": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "asset",
        "cash_flow_section": "investing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "2110": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "liability",
        "cash_flow_section": "operating",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "2200": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "liability",
        "cash_flow_section": "operating",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "2500": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "liability",
        "cash_flow_section": "financing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    # Equity (0% tax impact on Schedule C)
    "3000": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "equity",
        "cash_flow_section": "financing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "3100": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "equity",
        "cash_flow_section": "financing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "3200": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "equity",
        "cash_flow_section": "financing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    "3300": {
        "tax_form": "sched_c",
        "tax_line": "NONE_balance_sheet",
        "report_section": "equity",
        "cash_flow_section": "financing",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
    # Income (Schedule C Part I)
    "4010": {
        "tax_form": "sched_c",
        "tax_line": "L1_gross_receipts",
        "report_section": "income",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "4020": {
        "tax_form": "sched_c",
        "tax_line": "L2_returns_allowances",
        "report_section": "income",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "4090": {
        "tax_form": "sched_c",
        "tax_line": "L6_other_income",
        "report_section": "income",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    # Cost of Goods Sold (Schedule C Part III)
    "5010": {
        "tax_form": "sched_c",
        "tax_line": "L36_purchases",
        "report_section": "cogs",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "5020": {
        "tax_form": "sched_c",
        "tax_line": "L38_materials_supplies",
        "report_section": "cogs",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    # Schedule C Part II & Part V Expenses
    "6080": {
        "tax_form": "sched_c",
        "tax_line": "L8_advertising",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6090": {
        "tax_form": "sched_c",
        "tax_line": "L9_car_truck",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6100": {
        "tax_form": "sched_c",
        "tax_line": "L10_commissions",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6110": {
        "tax_form": "sched_c",
        "tax_line": "L11_contract_labor",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 1,
    },
    "6130": {
        "tax_form": "sched_c",
        "tax_line": "L13_depreciation",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6140": {
        "tax_form": "sched_c",
        "tax_line": "L14_employee_benefits",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6150": {
        "tax_form": "sched_c",
        "tax_line": "L15_insurance",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6161": {
        "tax_form": "sched_c",
        "tax_line": "L16a_mortgage_interest",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6162": {
        "tax_form": "sched_c",
        "tax_line": "L16b_other_interest",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6170": {
        "tax_form": "sched_c",
        "tax_line": "L17_legal_professional",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 1,
    },
    "6180": {
        "tax_form": "sched_c",
        "tax_line": "L18_office_expense",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6201": {
        "tax_form": "sched_c",
        "tax_line": "L20a_equipment_rent",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 1,
    },
    "6202": {
        "tax_form": "sched_c",
        "tax_line": "L20b_property_rent",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 1,
    },
    "6210": {
        "tax_form": "sched_c",
        "tax_line": "L21_repairs",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 1,
    },
    "6220": {
        "tax_form": "sched_c",
        "tax_line": "L22_supplies",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6230": {
        "tax_form": "sched_c",
        "tax_line": "L23_taxes_licenses",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6241": {
        "tax_form": "sched_c",
        "tax_line": "L24a_travel",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6242": {
        "tax_form": "sched_c",
        "tax_line": "L24b_meals",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": MEALS_DEDUCTIBILITY_BPS,
        "track_1099": 0,
    },
    "6250": {
        "tax_form": "sched_c",
        "tax_line": "L25_utilities",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6260": {
        "tax_form": "sched_c",
        "tax_line": "L26_wages",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6271": {
        "tax_form": "sched_c",
        "tax_line": "L27a_other_expenses",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6272": {
        "tax_form": "sched_c",
        "tax_line": "L27a_other_expenses",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6273": {
        "tax_form": "sched_c",
        "tax_line": "L27a_other_expenses",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6274": {
        "tax_form": "sched_c",
        "tax_line": "L27a_other_expenses",
        "report_section": "expense",
        "cash_flow_section": "operating",
        "deductibility_bps": 10000,
        "track_1099": 0,
    },
    "6990": {
        "tax_form": "sched_c",
        "tax_line": "NONE_nondeductible",
        "report_section": "nondeductible",
        "cash_flow_section": "operating",
        "deductibility_bps": 0,
        "track_1099": 0,
    },
}


def get_1099_nec_threshold_cents(tax_year: int) -> int:
    """Return the statutory Form 1099-NEC reporting threshold in integer cents for tax_year."""
    if isinstance(tax_year, bool) or not isinstance(tax_year, int):
        raise ValueError(f"tax_year must be an integer, got {tax_year!r}")
    if tax_year not in NEC_1099_THRESHOLD_CENTS:
        raise ValueError(
            f"Unsupported tax_year {tax_year}. Supported tax years: {SUPPORTED_TAX_YEARS}"
        )
    return NEC_1099_THRESHOLD_CENTS[tax_year]


def get_1099_k_threshold(tax_year: int) -> Tuple[int, int]:
    """Return (gross_payments_cents, transaction_count) for Form 1099-K in tax_year."""
    if isinstance(tax_year, bool) or not isinstance(tax_year, int):
        raise ValueError(f"tax_year must be an integer, got {tax_year!r}")
    if tax_year not in K_1099_THRESHOLD:
        raise ValueError(
            f"Unsupported tax_year {tax_year}. Supported tax years: {SUPPORTED_TAX_YEARS}"
        )
    return K_1099_THRESHOLD[tax_year]


def get_safe_harbor_prior_tax_bps(prior_year_agi_cents: int, filing_status: str = "single") -> int:
    """Return 10000 (100%) or 11000 (110%) prior-year tax safe-harbor multiplier per IRC § 6654(d)(1)(C)."""
    if isinstance(prior_year_agi_cents, bool) or not isinstance(prior_year_agi_cents, int):
        raise ValueError("prior_year_agi_cents must be an integer")
    status = filing_status.strip().lower()
    if status not in SAFE_HARBOR_HIGH_AGI_CENTS:
        raise ValueError(
            f"Unsupported filing_status {filing_status!r}. Choose from: {sorted(SAFE_HARBOR_HIGH_AGI_CENTS)}"
        )
    if prior_year_agi_cents > SAFE_HARBOR_HIGH_AGI_CENTS[status]:
        return SAFE_HARBOR_PRIOR_TAX_BPS["high_agi"]
    return SAFE_HARBOR_PRIOR_TAX_BPS["standard"]
