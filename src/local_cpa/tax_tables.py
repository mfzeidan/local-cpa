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
    "s_corp_officer_comp": "IRC § 1366 / Rev. Rul. 74-44 (Reasonable compensation to shareholder-employees on Form 1120-S Line 7)",
    "s_corp_aaa": "IRC § 1368(e)(1) (Accumulated Adjustments Account & Shareholder Distributions — Schedule M-2)",
    "partnership_guaranteed_pmts": "IRC § 707(c) (Guaranteed payments to partners deductible on Form 1065 Line 10 & reported on Schedule K-1)",
    "schedule_e_rental": "IRC § 212 / § 469 (Rental real estate income, expenses & depreciation on Form 1040 Schedule E Part I)",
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


# ---------------- Form 1120-S (S-Corporation) Line Map ----------------

FORM_1120S_LINES: Dict[str, Dict[str, object]] = {
    "L1a_gross_receipts": {"form_line": "1a", "label": "Gross receipts or sales", "part": "Income", "order": 10},
    "L1b_returns_allowances": {"form_line": "1b", "label": "Returns and allowances", "part": "Income", "order": 20},
    "L2_cogs": {"form_line": "2", "label": "Cost of goods sold (Form 1125-A)", "part": "COGS", "order": 30},
    "L5_other_income": {"form_line": "5", "label": "Other income (loss)", "part": "Income", "order": 50},
    "L7_officer_comp": {"form_line": "7", "label": "Compensation of officers", "part": "Deductions", "order": 70},
    "L8_salaries_wages": {"form_line": "8", "label": "Salaries and wages (less employment credits)", "part": "Deductions", "order": 80},
    "L9_repairs": {"form_line": "9", "label": "Repairs and maintenance", "part": "Deductions", "order": 90},
    "L10_bad_debts": {"form_line": "10", "label": "Bad debts", "part": "Deductions", "order": 100},
    "L11_rents": {"form_line": "11", "label": "Rents", "part": "Deductions", "order": 110},
    "L12_taxes_licenses": {"form_line": "12", "label": "Taxes and licenses", "part": "Deductions", "order": 120},
    "L13_interest": {"form_line": "13", "label": "Interest", "part": "Deductions", "order": 130},
    "L14_depreciation": {"form_line": "14", "label": "Depreciation (Form 4562)", "part": "Deductions", "order": 140},
    "L15_depletion": {"form_line": "15", "label": "Depletion", "part": "Deductions", "order": 150},
    "L16_advertising": {"form_line": "16", "label": "Advertising", "part": "Deductions", "order": 160},
    "L17_pension_plans": {"form_line": "17", "label": "Pension, profit-sharing, etc., plans", "part": "Deductions", "order": 170},
    "L18_employee_benefits": {"form_line": "18", "label": "Employee benefit programs", "part": "Deductions", "order": 180},
    "L19_other_deductions": {"form_line": "19", "label": "Other deductions (attach statement)", "part": "Other Deductions", "order": 190},
    "NONE_nondeductible": {"form_line": "M-1", "label": "Nondeductible expenses (Schedule M-1 Line 3b)", "part": "Reconciliation", "order": 900},
    "NONE_balance_sheet": {"form_line": "N/A", "label": "Balance sheet / Schedule L / M-2 (not on Page 1)", "part": "Balance Sheet", "order": 990},
}


def _tax_entry(
    tax_form: str,
    tax_line: str,
    report_section: str,
    cash_flow_section: str = "operating",
    deductibility_bps: int = 10000,
    track_1099: int = 0,
) -> Dict[str, object]:
    return {
        "tax_form": tax_form,
        "tax_line": tax_line,
        "report_section": report_section,
        "cash_flow_section": cash_flow_section,
        "deductibility_bps": deductibility_bps,
        "track_1099": track_1099,
    }


DEFAULT_1120S_TAX_MAP: Dict[str, Dict[str, object]] = {
    "1010": _tax_entry("1120s", "NONE_balance_sheet", "asset", "cash", 0),
    "1020": _tax_entry("1120s", "NONE_balance_sheet", "asset", "cash", 0),
    "1099": _tax_entry("1120s", "NONE_balance_sheet", "asset", "operating", 0),
    "1500": _tax_entry("1120s", "NONE_balance_sheet", "asset", "investing", 0),
    "1510": _tax_entry("1120s", "NONE_balance_sheet", "asset", "investing", 0),
    "2110": _tax_entry("1120s", "NONE_balance_sheet", "liability", "operating", 0),
    "2200": _tax_entry("1120s", "NONE_balance_sheet", "liability", "operating", 0),
    "2500": _tax_entry("1120s", "NONE_balance_sheet", "liability", "financing", 0),
    "2600": _tax_entry("1120s", "NONE_balance_sheet", "liability", "financing", 0),
    "3000": _tax_entry("1120s", "NONE_balance_sheet", "equity", "financing", 0),
    "3100": _tax_entry("1120s", "NONE_balance_sheet", "equity", "financing", 0),
    "3200": _tax_entry("1120s", "NONE_balance_sheet", "equity", "financing", 0),
    "3300": _tax_entry("1120s", "NONE_balance_sheet", "equity", "financing", 0),
    "4010": _tax_entry("1120s", "L1a_gross_receipts", "income", "operating", 10000),
    "4020": _tax_entry("1120s", "L1b_returns_allowances", "income", "operating", 10000),
    "4090": _tax_entry("1120s", "L5_other_income", "income", "operating", 10000),
    "5010": _tax_entry("1120s", "L2_cogs", "cogs", "operating", 10000),
    "5020": _tax_entry("1120s", "L2_cogs", "cogs", "operating", 10000),
    "6070": _tax_entry("1120s", "L7_officer_comp", "expense", "operating", 10000),
    "6080": _tax_entry("1120s", "L8_salaries_wages", "expense", "operating", 10000),
    "6090": _tax_entry("1120s", "L9_repairs", "expense", "operating", 10000, track_1099=1),
    "6100": _tax_entry("1120s", "L10_bad_debts", "expense", "operating", 10000),
    "6110": _tax_entry("1120s", "L11_rents", "expense", "operating", 10000, track_1099=1),
    "6120": _tax_entry("1120s", "L12_taxes_licenses", "expense", "operating", 10000),
    "6130": _tax_entry("1120s", "L13_interest", "expense", "operating", 10000),
    "6140": _tax_entry("1120s", "L14_depreciation", "expense", "operating", 10000),
    "6150": _tax_entry("1120s", "L15_depletion", "expense", "operating", 10000),
    "6160": _tax_entry("1120s", "L16_advertising", "expense", "operating", 10000),
    "6170": _tax_entry("1120s", "L17_pension_plans", "expense", "operating", 10000),
    "6180": _tax_entry("1120s", "L18_employee_benefits", "expense", "operating", 10000),
    "6191": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000, track_1099=1),
    "6192": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000, track_1099=1),
    "6193": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000),
    "6194": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000),
    "6195": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000),
    "6196": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000),
    "6197": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", MEALS_DEDUCTIBILITY_BPS),
    "6198": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000),
    "6199": _tax_entry("1120s", "L19_other_deductions", "expense", "operating", 10000),
    "6990": _tax_entry("1120s", "NONE_nondeductible", "nondeductible", "operating", 0),
}


# ---------------- Form 1065 (Partnership) Line Map ----------------

FORM_1065_LINES: Dict[str, Dict[str, object]] = {
    "L1a_gross_receipts": {"form_line": "1a", "label": "Gross receipts or sales", "part": "Income", "order": 10},
    "L1b_returns_allowances": {"form_line": "1b", "label": "Returns and allowances", "part": "Income", "order": 20},
    "L2_cogs": {"form_line": "2", "label": "Cost of goods sold (Form 1125-A)", "part": "COGS", "order": 30},
    "L7_other_income": {"form_line": "7", "label": "Other income (loss)", "part": "Income", "order": 70},
    "L9_salaries_wages": {"form_line": "9", "label": "Salaries and wages (other than to partners)", "part": "Deductions", "order": 90},
    "L10_guaranteed_payments": {"form_line": "10", "label": "Guaranteed payments to partners", "part": "Deductions", "order": 100},
    "L11_repairs": {"form_line": "11", "label": "Repairs and maintenance", "part": "Deductions", "order": 110},
    "L12_bad_debts": {"form_line": "12", "label": "Bad debts", "part": "Deductions", "order": 120},
    "L13_rent": {"form_line": "13", "label": "Rent", "part": "Deductions", "order": 130},
    "L14_taxes_licenses": {"form_line": "14", "label": "Taxes and licenses", "part": "Deductions", "order": 140},
    "L15_interest": {"form_line": "15", "label": "Interest", "part": "Deductions", "order": 150},
    "L16a_depreciation": {"form_line": "16a", "label": "Depreciation (Form 4562)", "part": "Deductions", "order": 160},
    "L18_retirement_plans": {"form_line": "18", "label": "Retirement plans, etc.", "part": "Deductions", "order": 180},
    "L19_employee_benefits": {"form_line": "19", "label": "Employee benefit programs", "part": "Deductions", "order": 190},
    "L20_other_deductions": {"form_line": "20", "label": "Other deductions (attach statement)", "part": "Other Deductions", "order": 200},
    "NONE_nondeductible": {"form_line": "M-1", "label": "Nondeductible expenses (Schedule M-1 Line 4b)", "part": "Reconciliation", "order": 900},
    "NONE_balance_sheet": {"form_line": "N/A", "label": "Balance sheet / Partner Capital M-2 (not on Page 1)", "part": "Balance Sheet", "order": 990},
}

DEFAULT_1065_TAX_MAP: Dict[str, Dict[str, object]] = {
    "1010": _tax_entry("1065", "NONE_balance_sheet", "asset", "cash", 0),
    "1020": _tax_entry("1065", "NONE_balance_sheet", "asset", "cash", 0),
    "1099": _tax_entry("1065", "NONE_balance_sheet", "asset", "operating", 0),
    "1500": _tax_entry("1065", "NONE_balance_sheet", "asset", "investing", 0),
    "1510": _tax_entry("1065", "NONE_balance_sheet", "asset", "investing", 0),
    "2110": _tax_entry("1065", "NONE_balance_sheet", "liability", "operating", 0),
    "2200": _tax_entry("1065", "NONE_balance_sheet", "liability", "operating", 0),
    "2500": _tax_entry("1065", "NONE_balance_sheet", "liability", "financing", 0),
    "3000": _tax_entry("1065", "NONE_balance_sheet", "equity", "financing", 0),
    "3100": _tax_entry("1065", "NONE_balance_sheet", "equity", "financing", 0),
    "3200": _tax_entry("1065", "NONE_balance_sheet", "equity", "financing", 0),
    "3300": _tax_entry("1065", "NONE_balance_sheet", "equity", "financing", 0),
    "4010": _tax_entry("1065", "L1a_gross_receipts", "income", "operating", 10000),
    "4020": _tax_entry("1065", "L1b_returns_allowances", "income", "operating", 10000),
    "4090": _tax_entry("1065", "L7_other_income", "income", "operating", 10000),
    "5010": _tax_entry("1065", "L2_cogs", "cogs", "operating", 10000),
    "5020": _tax_entry("1065", "L2_cogs", "cogs", "operating", 10000),
    "6090": _tax_entry("1065", "L9_salaries_wages", "expense", "operating", 10000),
    "6100": _tax_entry("1065", "L10_guaranteed_payments", "expense", "operating", 10000),
    "6110": _tax_entry("1065", "L11_repairs", "expense", "operating", 10000, track_1099=1),
    "6120": _tax_entry("1065", "L12_bad_debts", "expense", "operating", 10000),
    "6130": _tax_entry("1065", "L13_rent", "expense", "operating", 10000, track_1099=1),
    "6140": _tax_entry("1065", "L14_taxes_licenses", "expense", "operating", 10000),
    "6150": _tax_entry("1065", "L15_interest", "expense", "operating", 10000),
    "6160": _tax_entry("1065", "L16a_depreciation", "expense", "operating", 10000),
    "6180": _tax_entry("1065", "L18_retirement_plans", "expense", "operating", 10000),
    "6190": _tax_entry("1065", "L19_employee_benefits", "expense", "operating", 10000),
    "6201": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000),
    "6202": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000, track_1099=1),
    "6203": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000, track_1099=1),
    "6204": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000),
    "6205": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000),
    "6206": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000),
    "6207": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000),
    "6208": _tax_entry("1065", "L20_other_deductions", "expense", "operating", MEALS_DEDUCTIBILITY_BPS),
    "6209": _tax_entry("1065", "L20_other_deductions", "expense", "operating", 10000),
    "6990": _tax_entry("1065", "NONE_nondeductible", "nondeductible", "operating", 0),
}


# ---------------- Form 1040 Schedule E (Rental Real Estate) Line Map ----------------

SCHEDULE_E_LINES: Dict[str, Dict[str, object]] = {
    "L3_rents_received": {"form_line": "3", "label": "Rents received", "part": "Income", "order": 30},
    "L4_royalties_received": {"form_line": "4", "label": "Royalties received", "part": "Income", "order": 40},
    "L5_advertising": {"form_line": "5", "label": "Advertising", "part": "Expenses", "order": 50},
    "L6_auto_travel": {"form_line": "6", "label": "Auto and travel", "part": "Expenses", "order": 60},
    "L7_cleaning_maintenance": {"form_line": "7", "label": "Cleaning and maintenance", "part": "Expenses", "order": 70},
    "L8_commissions": {"form_line": "8", "label": "Commissions", "part": "Expenses", "order": 80},
    "L9_insurance": {"form_line": "9", "label": "Insurance", "part": "Expenses", "order": 90},
    "L10_legal_professional": {"form_line": "10", "label": "Legal and other professional fees", "part": "Expenses", "order": 100},
    "L11_management_fees": {"form_line": "11", "label": "Management fees", "part": "Expenses", "order": 110},
    "L12_mortgage_interest": {"form_line": "12", "label": "Mortgage interest paid to banks, etc.", "part": "Expenses", "order": 120},
    "L13_other_interest": {"form_line": "13", "label": "Other interest", "part": "Expenses", "order": 130},
    "L14_repairs": {"form_line": "14", "label": "Repairs", "part": "Expenses", "order": 140},
    "L15_supplies": {"form_line": "15", "label": "Supplies", "part": "Expenses", "order": 150},
    "L16_taxes": {"form_line": "16", "label": "Taxes", "part": "Expenses", "order": 160},
    "L17_utilities": {"form_line": "17", "label": "Utilities", "part": "Expenses", "order": 170},
    "L18_depreciation": {"form_line": "18", "label": "Depreciation expense or depletion", "part": "Expenses", "order": 180},
    "L19_other": {"form_line": "19", "label": "Other (HOA, software, etc.)", "part": "Other Expenses", "order": 190},
    "NONE_nondeductible": {"form_line": "N/A", "label": "Nondeductible items (Book only)", "part": "Reconciliation", "order": 900},
    "NONE_balance_sheet": {"form_line": "N/A", "label": "Balance sheet / equity (not on Schedule E)", "part": "Balance Sheet", "order": 990},
}

DEFAULT_SCHEDULE_E_TAX_MAP: Dict[str, Dict[str, object]] = {
    "1010": _tax_entry("sched_e", "NONE_balance_sheet", "asset", "cash", 0),
    "1020": _tax_entry("sched_e", "NONE_balance_sheet", "asset", "cash", 0),
    "1099": _tax_entry("sched_e", "NONE_balance_sheet", "asset", "operating", 0),
    "1500": _tax_entry("sched_e", "NONE_balance_sheet", "asset", "investing", 0),
    "1505": _tax_entry("sched_e", "NONE_balance_sheet", "asset", "investing", 0),
    "1510": _tax_entry("sched_e", "NONE_balance_sheet", "asset", "investing", 0),
    "2110": _tax_entry("sched_e", "NONE_balance_sheet", "liability", "operating", 0),
    "2300": _tax_entry("sched_e", "NONE_balance_sheet", "liability", "operating", 0),
    "2500": _tax_entry("sched_e", "NONE_balance_sheet", "liability", "financing", 0),
    "3000": _tax_entry("sched_e", "NONE_balance_sheet", "equity", "financing", 0),
    "3100": _tax_entry("sched_e", "NONE_balance_sheet", "equity", "financing", 0),
    "3200": _tax_entry("sched_e", "NONE_balance_sheet", "equity", "financing", 0),
    "4010": _tax_entry("sched_e", "L3_rents_received", "income", "operating", 10000),
    "4020": _tax_entry("sched_e", "L4_royalties_received", "income", "operating", 10000),
    "6050": _tax_entry("sched_e", "L5_advertising", "expense", "operating", 10000),
    "6060": _tax_entry("sched_e", "L6_auto_travel", "expense", "operating", 10000),
    "6070": _tax_entry("sched_e", "L7_cleaning_maintenance", "expense", "operating", 10000, track_1099=1),
    "6080": _tax_entry("sched_e", "L8_commissions", "expense", "operating", 10000, track_1099=1),
    "6090": _tax_entry("sched_e", "L9_insurance", "expense", "operating", 10000),
    "6100": _tax_entry("sched_e", "L10_legal_professional", "expense", "operating", 10000, track_1099=1),
    "6110": _tax_entry("sched_e", "L11_management_fees", "expense", "operating", 10000, track_1099=1),
    "6120": _tax_entry("sched_e", "L12_mortgage_interest", "expense", "operating", 10000),
    "6130": _tax_entry("sched_e", "L13_other_interest", "expense", "operating", 10000),
    "6140": _tax_entry("sched_e", "L14_repairs", "expense", "operating", 10000, track_1099=1),
    "6150": _tax_entry("sched_e", "L15_supplies", "expense", "operating", 10000),
    "6160": _tax_entry("sched_e", "L16_taxes", "expense", "operating", 10000),
    "6170": _tax_entry("sched_e", "L17_utilities", "expense", "operating", 10000),
    "6180": _tax_entry("sched_e", "L18_depreciation", "expense", "operating", 10000),
    "6191": _tax_entry("sched_e", "L19_other", "expense", "operating", 10000),
    "6192": _tax_entry("sched_e", "L19_other", "expense", "operating", 10000),
    "6193": _tax_entry("sched_e", "L19_other", "expense", "operating", MEALS_DEDUCTIBILITY_BPS),
    "6990": _tax_entry("sched_e", "NONE_nondeductible", "nondeductible", "operating", 0),
}


def canonical_template_name(template: str) -> str:
    """Normalize entity/ledger template aliases to canonical template names."""
    tpl = str(template or "").strip().lower()
    if tpl in {"schedule-c-cash", "schedule-c", "sched-c"}:
        return "schedule-c-cash"
    if tpl in {"s-corp-1120s", "1120s", "1120-s", "s-corp"}:
        return "s-corp-1120s"
    if tpl in {"partnership-1065", "1065", "partnership"}:
        return "partnership-1065"
    if tpl in {"schedule-e-rental", "schedule-e", "sched-e", "rental"}:
        return "schedule-e-rental"
    if tpl.startswith("gasb"):
        return "gasb-municipal"
    return "commercial"


def get_default_tax_map_for_template(template: str) -> Dict[str, Dict[str, object]]:
    """Return the canonical account_tax_map dictionary for a template, or empty dict if non-SMB."""
    canon = canonical_template_name(template)
    if canon == "schedule-c-cash":
        return DEFAULT_SCHEDULE_C_TAX_MAP
    if canon == "s-corp-1120s":
        return DEFAULT_1120S_TAX_MAP
    if canon == "partnership-1065":
        return DEFAULT_1065_TAX_MAP
    if canon == "schedule-e-rental":
        return DEFAULT_SCHEDULE_E_TAX_MAP
    return {}


def get_entity_type_for_template(template: str) -> str:
    """Return canonical `tax_profile.entity_type` for a template."""
    canon = canonical_template_name(template)
    return {
        "schedule-c-cash": "schedule_c",
        "s-corp-1120s": "s_corp",
        "partnership-1065": "partnership",
        "schedule-e-rental": "schedule_e",
        "gasb-municipal": "governmental",
        "commercial": "commercial",
    }.get(canon, "commercial")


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
