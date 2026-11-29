"""
LocalCPA v0.3 M7: NEEDS_FACTS Statutory Threshold Refusals + IRS Form Rounding Parity.

Covers:
1. calc_qbi_199a strict NEEDS_FACTS refusal above IRC § 199A threshold when is_sstb is omitted,
   clean execution below threshold / zero QBI, and MCP inputSchema verification (no default=False).
2. calc_tax1040 IRC § 163(h)(3)(F) mortgage interest NEEDS_FACTS refusal and $750k / $375k MFS proration.
3. calc_tax1040 TY2026+ OBBBA IRC § 68 warning, 2/37ths haircut estimate, and strict_scope=True refusal.
4. calc_tax1040 IRS Form 1040 Tax Table (IRC § 3) rounding (< $100k) and calc_schedule_se whole-dollar
   rounding reproducing exact @invaro/opentax parity across S01, S02, S06, S08, S09, and S12.
5. estimate_1040_es_safe_harbor tax_profile presence check & IRC § 199A(d)(2) SSTB confirmation advisory.
"""
from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from local_cpa.calc import TOOL_DEFINITIONS, calc_tax1040, dispatch_calc
from local_cpa.calc_extra import calc_qbi_199a, calc_schedule_se
from local_cpa.ledger import post_entry
from local_cpa.mcp_server import MCP_TOOLS
from local_cpa.reports import estimate_1040_es_safe_harbor
from local_cpa.workspaces import create_workspace, open_workspace_ledger, resolve_workspace_paths


class TestQbi199aNeedsFactsGuard(unittest.TestCase):
    def test_above_threshold_omitted_is_sstb_returns_needs_facts(self):
        # 2026 Single threshold = $201,750
        res = calc_qbi_199a(qbi=150000, taxable_income_before_qbi=250000, year=2026, status="single")
        self.assertEqual(res["status"], "NEEDS_FACTS")
        self.assertEqual(res["missing_facts"], ["is_sstb"])
        self.assertEqual(res["standard"], "IRC § 199A(d) (2026, SINGLE)")
        self.assertEqual(res["threshold"], 201750.0)
        self.assertEqual(res["phase_in_ceiling"], 276750.0)
        self.assertEqual(res["taxable_income_before_qbi"], 250000.0)
        self.assertIn("NEEDS_FACTS", res["error"])
        self.assertIn("IRC § 199A(d)(2)", res["error"])
        self.assertTrue(res.get("scope_limitations"))
        self.assertNotIn("qbi_deduction", res)

        # 2025 Single ($197,300), 2026 MFJ ($403,500), 2026 MFS ($201,775)
        for yr, st, ti in ((2025, "single", 197301), (2026, "mfj", 403501), (2026, "mfs", 201776)):
            r = calc_qbi_199a(qbi=100000, taxable_income_before_qbi=ti, year=yr, status=st)
            self.assertEqual(r["status"], "NEEDS_FACTS", f"Failed for {yr} {st} TI={ti}")
            self.assertEqual(r["missing_facts"], ["is_sstb"])

    def test_below_or_at_threshold_succeeds_without_is_sstb(self):
        # Below threshold ($150k <= $201,750)
        r_low = calc_qbi_199a(qbi=100000, taxable_income_before_qbi=150000, year=2026, status="single")
        self.assertNotEqual(r_low.get("status"), "NEEDS_FACTS")
        self.assertEqual(r_low["regime"], "below_threshold_full_20pct")
        self.assertIsNone(r_low["is_sstb"])
        self.assertEqual(r_low["qbi_deduction"], 20000.0)

        # Exact threshold boundary ($201,750 Single, $201,775 MFS)
        r_eq = calc_qbi_199a(qbi=100000, taxable_income_before_qbi=201750, year=2026, status="single")
        self.assertEqual(r_eq["regime"], "below_threshold_full_20pct")
        self.assertEqual(r_eq["qbi_deduction"], 20000.0)

        r_mfs = calc_qbi_199a(qbi=100000, taxable_income_before_qbi=201775, year=2026, status="mfs")
        self.assertEqual(r_mfs["regime"], "below_threshold_full_20pct")
        self.assertEqual(r_mfs["qbi_deduction"], 20000.0)

        # Explicit bool still preserved below threshold
        r_bool = calc_qbi_199a(qbi=100000, taxable_income_before_qbi=150000, is_sstb=True, year=2026, status="single")
        self.assertIs(r_bool["is_sstb"], True)
        self.assertEqual(r_bool["qbi_deduction"], 20000.0)

    def test_zero_qbi_above_threshold_does_not_refuse(self):
        r_zero = calc_qbi_199a(qbi=0, taxable_income_before_qbi=350000, year=2026, status="single")
        self.assertEqual(r_zero["regime"], "zero_qbi_or_taxable_income")
        self.assertEqual(r_zero["qbi_deduction"], 0.0)

    def test_above_threshold_with_explicit_is_sstb_succeeds(self):
        # Above ceiling SSTB -> $0
        r_sstb = calc_qbi_199a(
            qbi=200000, taxable_income_before_qbi=300000, w2_wages=100000, is_sstb=True, year=2026, status="single"
        )
        self.assertEqual(r_sstb["regime"], "above_ceiling_sstb_disallowed")
        self.assertEqual(r_sstb["qbi_deduction"], 0.0)

        # Above ceiling non-SSTB -> limited to 50% W-2 ($50k)
        r_non = calc_qbi_199a(
            qbi=400000, taxable_income_before_qbi=350000, w2_wages=100000, is_sstb=False, year=2026, status="single"
        )
        self.assertEqual(r_non["regime"], "above_ceiling_w2_ubia_limited")
        self.assertEqual(r_non["qbi_deduction"], 50000.0)

        # Phase-in non-SSTB via dispatch_calc
        r_disp = dispatch_calc(
            "calc_qbi_199a",
            {"qbi": 180000, "taxable_income_before_qbi": 230000, "w2_wages": 60000, "is_sstb": False, "year": 2026},
        )
        self.assertEqual(r_disp["regime"], "phase_in_non_sstb")
        self.assertGreater(r_disp["qbi_deduction"], 0.0)

    def test_mcp_schema_has_no_is_sstb_default_and_preserves_tool_counts(self):
        self.assertEqual(len(TOOL_DEFINITIONS), 23)
        self.assertEqual(len(MCP_TOOLS), 38)

        qbi_tool = next(t for t in MCP_TOOLS if t["name"] == "calc_qbi_199a")
        is_sstb_prop = qbi_tool["inputSchema"]["properties"]["is_sstb"]
        self.assertNotIn("default", is_sstb_prop)
        self.assertEqual(is_sstb_prop["type"], "boolean")

        tax_tool = next(t for t in MCP_TOOLS if t["name"] == "calc_tax1040")
        for prop in ("mortgage_interest", "mortgage_acquisition_debt", "strict_scope", "irs_form_rounding"):
            self.assertIn(prop, tax_tool["inputSchema"]["properties"])

        se_tool = next(t for t in MCP_TOOLS if t["name"] == "calc_schedule_se")
        self.assertIn("irs_form_rounding", se_tool["inputSchema"]["properties"])


class TestTax1040MortgageInterestCapAndNeedsFacts(unittest.TestCase):
    def test_mortgage_interest_without_debt_returns_needs_facts(self):
        res = calc_tax1040(agi=250000, year=2026, status="single", mortgage_interest=24000)
        self.assertEqual(res["status"], "NEEDS_FACTS")
        self.assertEqual(res["missing_facts"], ["mortgage_acquisition_debt"])
        self.assertEqual(res["acquisition_debt_limit"], 750000.0)
        self.assertIn("IRC § 163(h)(3)(F)", res["error"])
        self.assertNotIn("ordinary_income_tax", res)

        # MFS cap is $375,000
        res_mfs = calc_tax1040(agi=200000, year=2026, status="mfs", mortgage_interest=24000)
        self.assertEqual(res_mfs["status"], "NEEDS_FACTS")
        self.assertEqual(res_mfs["acquisition_debt_limit"], 375000.0)

    def test_mortgage_proration_750k_and_375k_mfs(self):
        # Single, $50,000 mortgage interest on $1,000,000 debt -> 75% allowed = $37,500
        # Plus $10,000 SALT + $5,000 other itemized = $52,500 total itemized (> $16,100 std ded)
        res_s = calc_tax1040(
            agi=300000,
            year=2026,
            status="single",
            itemized_other=5000,
            salt_paid=10000,
            mortgage_interest=50000,
            mortgage_acquisition_debt=1000000,
        )
        self.assertEqual(res_s["allowed_mortgage_interest"], 37500.0)
        self.assertTrue(res_s["mortgage_interest_prorated"])
        self.assertEqual(res_s["deduction_type"], "itemized")
        self.assertEqual(res_s["deduction_used"], 52500.0)
        self.assertEqual(res_s["taxable_income"], 247500.0)

        # MFS, $50,000 mortgage interest on $1,000,000 debt -> 37.5% allowed = $18,750
        # Plus $5,000 SALT (MFS cap) + $2,000 other = $25,750 (> $16,100 std ded)
        res_mfs = calc_tax1040(
            agi=200000,
            year=2026,
            status="mfs",
            itemized_other=2000,
            salt_paid=5000,
            mortgage_interest=50000,
            mortgage_acquisition_debt=1000000,
        )
        self.assertEqual(res_mfs["allowed_mortgage_interest"], 18750.0)
        self.assertTrue(res_mfs["mortgage_interest_prorated"])
        self.assertEqual(res_mfs["deduction_used"], 25750.0)
        self.assertEqual(res_mfs["taxable_income"], 174250.0)

    def test_mortgage_under_cap_and_zero_and_validation(self):
        # Debt <= $750k -> full mortgage interest allowed
        res_ok = calc_tax1040(
            agi=250000,
            year=2026,
            status="single",
            salt_paid=10000,
            mortgage_interest=28000,
            mortgage_acquisition_debt=600000,
        )
        self.assertEqual(res_ok["allowed_mortgage_interest"], 28000.0)
        self.assertFalse(res_ok["mortgage_interest_prorated"])
        self.assertEqual(res_ok["deduction_used"], 38000.0)

        # Zero mortgage interest without debt succeeds
        res_zero = calc_tax1040(agi=100000, year=2026, status="single", mortgage_interest=0)
        self.assertEqual(res_zero["allowed_mortgage_interest"], 0.0)
        self.assertEqual(res_zero["deduction_type"], "standard")

        # Invalid negative interest or non-positive debt when interest > 0
        with self.assertRaises(ValueError):
            calc_tax1040(agi=100000, year=2026, mortgage_interest=-100)
        with self.assertRaises(ValueError):
            calc_tax1040(agi=100000, year=2026, mortgage_interest=1000, mortgage_acquisition_debt=0)


class TestTax1040TY2026Irc68Guard(unittest.TestCase):
    def test_s13_ty2026_single_800k_itemized_warning_and_strict_scope_refusal(self):
        # S13 from docs/competitive-eval.md: TY2026 Single $800k AGI + $60k itemized
        # Pre-§68 TI = $740,000 (> $640,600 37% threshold); ordinary tax = $229,757.25
        # IRC § 68 haircut = (2/37) * $60,000 = $3,243.24; tax understatement = 2% * $60,000 = $1,200.00
        warn_res = calc_tax1040(
            agi=800000, year=2026, status="single", itemized_other=50000, salt_paid=10000, strict_scope=False
        )
        self.assertEqual(warn_res["taxable_income"], 740000.0)
        self.assertEqual(warn_res["ordinary_income_tax"], 229757.25)
        self.assertIn("irc_68_obbba_warning", warn_res)
        self.assertIn("IRC § 68", warn_res["irc_68_obbba_warning"])
        self.assertEqual(warn_res["irc_68_estimated_haircut"], 3243.24)
        self.assertEqual(warn_res["irc_68_estimated_tax_impact"], 1200.0)

        # strict_scope=True refuses understated quote
        refusal = calc_tax1040(
            agi=800000, year=2026, status="single", itemized_other=50000, salt_paid=10000, strict_scope=True
        )
        self.assertEqual(refusal["status"], "OUT_OF_SCOPE")
        self.assertIn("IRC § 68", refusal["error"])
        self.assertEqual(refusal["irc_68_estimated_haircut"], 3243.24)
        self.assertEqual(refusal["irc_68_estimated_tax_impact"], 1200.0)
        self.assertNotIn("ordinary_income_tax", refusal)

    def test_irc_68_boundaries_2025_standard_mfj_mfs(self):
        # TY2025 does NOT trigger OBBBA IRC § 68
        r2025 = calc_tax1040(
            agi=800000, year=2025, status="single", itemized_other=50000, salt_paid=10000, strict_scope=True
        )
        self.assertNotIn("irc_68_obbba_warning", r2025)
        self.assertNotEqual(r2025.get("status"), "OUT_OF_SCOPE")

        # TY2026 taking standard deduction does NOT trigger IRC § 68
        r_std = calc_tax1040(agi=800000, year=2026, status="single", strict_scope=True)
        self.assertEqual(r_std["deduction_type"], "standard")
        self.assertNotIn("irc_68_obbba_warning", r_std)

        # TY2026 MFJ above $768,700 and MFS above $384,350 trigger refusal under strict_scope=True
        r_mfj = calc_tax1040(
            agi=900000, year=2026, status="mfj", itemized_other=50000, salt_paid=10000, strict_scope=True
        )
        self.assertEqual(r_mfj["status"], "OUT_OF_SCOPE")
        self.assertEqual(r_mfj["bracket_37_threshold"], 768700.0)

        r_mfs = calc_tax1040(
            agi=450000, year=2026, status="mfs", itemized_other=25000, salt_paid=5000, strict_scope=True
        )
        self.assertEqual(r_mfs["status"], "OUT_OF_SCOPE")
        self.assertEqual(r_mfs["bracket_37_threshold"], 384350.0)


class TestIrsFormRoundingAndOpentaxParity(unittest.TestCase):
    def test_irs_tax_table_all_bucket_tiers(self):
        # < $5 -> $0
        r0 = calc_tax1040(taxable_income=4.99, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r0["ordinary_income_tax"], 0.0)
        self.assertEqual(r0["tax_table_midpoint"], 0.0)

        # 5 <= ti < 15 -> midpoint $10 -> $1
        r10 = calc_tax1040(taxable_income=5, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r10["tax_table_midpoint"], 10.0)
        self.assertEqual(r10["ordinary_income_tax"], 1.0)

        # 15 <= ti < 25 -> midpoint $20 -> $2
        r20 = calc_tax1040(taxable_income=24.99, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r20["tax_table_midpoint"], 20.0)
        self.assertEqual(r20["ordinary_income_tax"], 2.0)

        # 25 <= ti < 3000 -> $25 buckets: [25, 50) -> midpoint 37.50 -> 3.75 -> $4
        r25 = calc_tax1040(taxable_income=25, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r25["tax_table_midpoint"], 37.5)
        self.assertEqual(r25["ordinary_income_tax"], 4.0)

        # 3000 <= ti < 100000 -> $50 buckets: [3000, 3050) -> midpoint 3025 -> 302.50 -> $303
        r3k = calc_tax1040(taxable_income=3000, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r3k["tax_table_midpoint"], 3025.0)
        self.assertEqual(r3k["ordinary_income_tax"], 303.0)

        # Half-open [85000, 85050) -> midpoint 85025
        r85k = calc_tax1040(taxable_income=85000, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r85k["tax_table_midpoint"], 85025.0)
        self.assertEqual(r85k["tax_computation_method"], "irs_tax_table_irc_sec_3")

        # >= 100000 -> Tax Computation Worksheet (no midpoint)
        r100k = calc_tax1040(taxable_income=100000, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(r100k["tax_computation_method"], "irs_tax_computation_worksheet")
        self.assertNotIn("tax_table_midpoint", r100k)
        self.assertEqual(r100k["ordinary_income_tax"], 16712.0)

    def test_schedule_se_whole_dollar_rounding(self):
        # With Form 8959 Additional Medicare also rounded to whole dollar
        se_exact = calc_schedule_se(140000, w2_ss_wages=80000, year=2026, status="single", irs_form_rounding=False)
        se_irs = calc_schedule_se(140000, w2_ss_wages=80000, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(se_exact["medicare_tax_2_9pct"], 3749.41)
        self.assertEqual(se_irs["medicare_tax_2_9pct"], 3749.0)
        self.assertEqual(se_exact["additional_medicare_tax_8959"], 83.61)
        self.assertEqual(se_irs["additional_medicare_tax_8959"], 84.0)
        self.assertEqual(se_irs["total_se_tax"], 16707.0)
        self.assertEqual(se_irs["deductible_half_se_tax"], 8354.0)
        self.assertTrue(se_irs["irs_form_rounding"])

    def test_opentax_exact_penny_parity_s01_s02_s06_s08_s09_s12(self):
        # S01: TY2025 Single, AGI $85,000 (Std Ded $15,750 -> TI $69,250) => $10,155.00
        s01 = calc_tax1040(agi=85000, year=2025, status="single", irs_form_rounding=True)
        self.assertEqual(s01["ordinary_income_tax"], 10155.00)

        # S02: TY2025 Single, Schedule C profit $120,000 => $28,728.00
        s02_se = calc_schedule_se(120000, year=2025, status="single", irs_form_rounding=True)
        self.assertEqual(s02_se["total_se_tax"], 16956.00)
        self.assertEqual(s02_se["deductible_half_se_tax"], 8478.00)
        s02_agi = Decimal("120000") - Decimal(str(s02_se["deductible_half_se_tax"]))
        s02_ti_pre_qbi = s02_agi - Decimal("15750")
        s02_qbi = calc_qbi_199a(qbi=s02_agi, taxable_income_before_qbi=s02_ti_pre_qbi, year=2025, status="single")
        s02_inc = calc_tax1040(
            agi=s02_agi,
            qbi_deduction=s02_qbi["qbi_deduction"],
            year=2025,
            status="single",
            irs_form_rounding=True,
        )
        self.assertEqual(s02_inc["ordinary_income_tax"], 11772.00)
        self.assertEqual(Decimal(str(s02_inc["ordinary_income_tax"])) + Decimal(str(s02_se["total_se_tax"])), Decimal("28728.00"))

        # S06: TY2025 MFJ, $400k W-2 AGI, $22k itemized + $40k SALT => $68,164.00 (incl. $1,350 Addl Med)
        s06_inc = calc_tax1040(
            agi=400000, year=2025, status="mfj", itemized_other=22000, salt_paid=40000, irs_form_rounding=True
        )
        s06_addl_med = (Decimal("400000") - Decimal("250000")) * Decimal("0.009")
        self.assertEqual(Decimal(str(s06_inc["ordinary_income_tax"])) + s06_addl_med, Decimal("68164.00"))

        # S08: TY2025 Single, $550k W-2 AGI, $25k itemized + $40k SALT (OBBBA phaseout -> $25k SALT) => $147,697.25
        s08_inc = calc_tax1040(
            agi=550000, year=2025, status="single", itemized_other=25000, salt_paid=40000, irs_form_rounding=True
        )
        self.assertEqual(s08_inc["salt_allowed"], 25000.0)
        self.assertEqual(s08_inc["ordinary_income_tax"], 144547.25)
        s08_addl_med = (Decimal("550000") - Decimal("200000")) * Decimal("0.009")
        self.assertEqual(Decimal(str(s08_inc["ordinary_income_tax"])) + s08_addl_med, Decimal("147697.25"))

        # S09: TY2026 Single, Schedule C profit $150,000 => $37,604.00
        s09_se = calc_schedule_se(150000, year=2026, status="single", irs_form_rounding=True)
        self.assertEqual(s09_se["total_se_tax"], 21194.00)
        self.assertEqual(s09_se["deductible_half_se_tax"], 10597.00)
        s09_agi = Decimal("150000") - Decimal(str(s09_se["deductible_half_se_tax"]))
        s09_ti_pre_qbi = s09_agi - Decimal("16100")
        s09_qbi = calc_qbi_199a(qbi=s09_agi, taxable_income_before_qbi=s09_ti_pre_qbi, year=2026, status="single")
        s09_inc = calc_tax1040(
            agi=s09_agi,
            qbi_deduction=s09_qbi["qbi_deduction"],
            year=2026,
            status="single",
            irs_form_rounding=True,
        )
        self.assertEqual(s09_inc["ordinary_income_tax"], 16410.00)
        self.assertEqual(Decimal(str(s09_inc["ordinary_income_tax"])) + Decimal(str(s09_se["total_se_tax"])), Decimal("37604.00"))

        # S12: TY2026 Single, $600k W-2 AGI, $30k itemized + $45k SALT (OBBBA phaseout -> $11,900 SALT) => $167,704.25
        s12_inc = calc_tax1040(
            agi=600000, year=2026, status="single", itemized_other=30000, salt_paid=45000, irs_form_rounding=True
        )
        self.assertEqual(s12_inc["salt_allowed"], 11900.0)
        self.assertEqual(s12_inc["ordinary_income_tax"], 164104.25)
        s12_addl_med = (Decimal("600000") - Decimal("200000")) * Decimal("0.009")
        self.assertEqual(Decimal(str(s12_inc["ordinary_income_tax"])) + s12_addl_med, Decimal("167704.25"))


class TestEstimate1040EsSafeHarborSstbAdvisory(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_advisory_above_qbi_threshold_when_is_sstb_zero_and_missing_profile(self):
        slug = "consulting-advisory"
        create_workspace(slug, "Consulting Advisory LLC", tax_year=2026, data_dir=self.data_dir)
        db = resolve_workspace_paths(slug, data_dir=self.data_dir).books_db

        # Post $260,000 net Schedule C profit -> taxable income before QBI > $201,750 Single threshold
        post_entry(
            db,
            "2026-06-30",
            "MAIN",
            "Consulting revenue",
            [{"account_code": "1010", "debit": "260000.00"}, {"account_code": "4010", "credit": "260000.00"}],
        )

        # 1. Configured tax_profile with is_sstb=0 above threshold -> warns CPA to confirm SSTB
        est_zero = estimate_1040_es_safe_harbor(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertTrue(est_zero["tax_profile_configured"])
        self.assertIs(est_zero["is_sstb"], False)
        self.assertTrue(any("tax_profile.is_sstb" in a and "199A(d)(2)" in a for a in est_zero["advisories"]))

        # 2. Configured tax_profile with is_sstb=1 above threshold -> no non-SSTB assumption advisory
        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE tax_profile SET is_sstb = 1 WHERE tax_year = 2026")
            con.execute("COMMIT")
        finally:
            con.close()

        est_sstb = estimate_1040_es_safe_harbor(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertTrue(est_sstb["tax_profile_configured"])
        self.assertIs(est_sstb["is_sstb"], True)
        self.assertEqual(est_sstb["advisories"], [])

        # 3. Missing tax_profile row above threshold -> conservative $0 QBI + NEEDS_FACTS advisory
        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM tax_profile")
            con.execute("COMMIT")
        finally:
            con.close()

        est_missing = estimate_1040_es_safe_harbor(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertFalse(est_missing["tax_profile_configured"])
        self.assertIsNone(est_missing["is_sstb"])
        self.assertEqual(est_missing["components"]["qbi_199a"]["status"], "NEEDS_FACTS")
        self.assertEqual(est_missing["qbi_deduction_cents"], 0)
        self.assertTrue(any("NEEDS_FACTS" in a and "199A(d)(2)" in a for a in est_missing["advisories"]))


if __name__ == "__main__":
    unittest.main()
