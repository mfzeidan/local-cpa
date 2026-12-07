"""
Comprehensive Unit & Red-Team Test Suite for LocalCPA Tax Planning, OBBBA 2026,
Form 7203 Basis, EMTR Cliff Scanner, Form 2210 Penalty Cure, and K-1 Opening Tie-Out.
"""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path

from local_cpa.calc import TOOL_DEFINITIONS, calc_tax1040, dispatch_calc
from local_cpa.ledger import post_entry
from local_cpa.mcp_server import MCP_TOOLS
from local_cpa.packet import build_year_end_packet, get_close_readiness
from local_cpa.roll_forward import (
    roll_forward_workspace,
    set_prior_year_k1_tieout,
    verify_prior_year_k1_tieout,
)
from local_cpa.tax_planning import (
    calc_estimated_penalty,
    calc_marginal_cliffs,
    calc_scorp_basis,
    calc_scorp_comp,
)
from local_cpa.web import CALC_EXAMPLES, _select_institutional_tools
from local_cpa.workspaces import create_workspace, resolve_workspace_paths


class TestTax1040OBBBA2026(unittest.TestCase):
    def test_senior_bonus_deduction_single_and_mfj_phaseout(self) -> None:
        # Single age 65+ at $75,000 AGI: full $2,050 IRC § 63(f) + full $6,000 OBBBA bonus
        r1 = calc_tax1040(agi=75000, year=2026, status="single", seniors_65_plus=1)
        self.assertEqual(r1["additional_std_deduction_65"], 2050.0)
        self.assertEqual(r1["obbba_senior_bonus_deduction"], 6000.0)
        # TI = 75,000 - (16,100 + 2,050) - 6,000 = 50,850
        self.assertEqual(r1["taxable_income"], 50850.0)

        # MFJ both 65+ at $200,000 AGI ($50k over $150k -> 6%*$50k = $3k reduction per spouse -> $3k * 2 = $6,000)
        r2 = calc_tax1040(agi=200000, year=2026, status="mfj", seniors_65_plus=2)
        self.assertEqual(r2["additional_std_deduction_65"], 3300.0)  # 2 * $1,650
        self.assertEqual(r2["obbba_senior_bonus_deduction"], 6000.0)
        # TI = 200,000 - (32,200 + 3,300) - 6,000 = 158,500
        self.assertEqual(r2["taxable_income"], 158500.0)

        # MFJ both 65+ at $250,000 AGI: OBBBA senior bonus fully phased out ($0)
        r3 = calc_tax1040(agi=250000, year=2026, status="mfj", seniors_65_plus=2)
        self.assertEqual(r3["obbba_senior_bonus_deduction"], 0.0)

        # MFS is statutorily ineligible for OBBBA senior bonus
        r4 = calc_tax1040(agi=60000, year=2026, status="mfs", seniors_65_plus=1)
        self.assertEqual(r4["obbba_senior_bonus_deduction"], 0.0)
        self.assertEqual(r4["additional_std_deduction_65"], 1650.0)
        self.assertIn("senior_deduction_note", r4)

        # Passing taxable_income without agi + seniors > 0 returns NEEDS_FACTS
        nf = calc_tax1040(taxable_income=80000, year=2026, status="single", seniors_65_plus=1)
        self.assertEqual(nf["status"], "NEEDS_FACTS")
        self.assertIn("agi", nf["missing_facts"])

    def test_2026_charitable_non_itemizer_and_floor_optimization(self) -> None:
        # Non-itemizer Single: $1,500 cash charity -> $1,000 above-the-line IRC § 170(p)
        r_std = calc_tax1040(agi=100000, year=2026, status="single", charitable_cash=1500)
        self.assertEqual(r_std["deduction_type"], "standard")
        self.assertEqual(r_std["non_itemizer_charitable_deduction"], 1000.0)
        self.assertEqual(r_std["taxable_income"], 82900.0)  # 100,000 - 16,100 - 1,000

        # Non-itemizer MFJ: $2,500 cash charity -> $2,000 cap
        r_mfj = calc_tax1040(agi=120000, year=2026, status="mfj", charitable_cash=2500)
        self.assertEqual(r_mfj["non_itemizer_charitable_deduction"], 2000.0)
        self.assertEqual(r_mfj["taxable_income"], 85800.0)  # 120,000 - 32,200 - 2,000

        # Subtle trap: gross itemized ($16,800) > std ($16,100), BUT std + $1,000 charity ($17,100) wins!
        r_opt = calc_tax1040(
            agi=100000,
            year=2026,
            status="single",
            salt_paid=10000,
            itemized_other=5800,
            charitable_cash=1500,  # after 0.5% floor ($500) => $1,000 itemized -> $16,800 < $17,100 std package
        )
        self.assertEqual(r_opt["deduction_type"], "standard")
        self.assertEqual(r_opt["taxable_income"], 82900.0)

        # True itemizer: $200,000 AGI -> 0.5% floor = $1,000; $10,000 charity -> $9,000 allowed
        r_item = calc_tax1040(
            agi=200000,
            year=2026,
            status="single",
            salt_paid=20000,
            charitable_cash=10000,
        )
        self.assertEqual(r_item["deduction_type"], "itemized")
        self.assertEqual(r_item["charitable_deduction_used"], 9000.0)
        self.assertEqual(r_item["charitable_agi_floor_disallowed"], 1000.0)
        self.assertEqual(r_item["deduction_used"], 29000.0)

    def test_ty2026_apply_irc_68_exact_parity_with_opentax(self) -> None:
        # Verified S13 parity case from docs/competitive-eval.md:
        # TY2026 Single $800k AGI + $60k itemized -> ordinary tax without § 68 = $229,757.25;
        # with § 68 (2/37 * $60k = $3,243.24 deduction haircut * 37% = +$1,200.00 exact) = $230,957.25!
        pre = calc_tax1040(agi=800000, year=2026, status="single", itemized_other=50000, salt_paid=10000)
        post = calc_tax1040(
            agi=800000, year=2026, status="single", itemized_other=50000, salt_paid=10000, apply_irc_68=True
        )
        self.assertEqual(pre["ordinary_income_tax"], 229757.25)
        self.assertTrue(post["irc_68_applied"])
        self.assertEqual(post["irc_68_haircut_applied"], 3243.24)
        self.assertEqual(post["ordinary_income_tax"], 230957.25)
        self.assertEqual(round(post["ordinary_income_tax"] - pre["ordinary_income_tax"], 2), 1200.00)

        # Edge case: IRC § 68 haircut drops itemized below standard deduction -> snaps to standard!
        # Single std = $16,100; gross itemized = $16,500; 2/37 haircut = $891.89 -> net itemized = $15,608.11 < $16,100
        snap = calc_tax1040(
            agi=800000, year=2026, status="single", itemized_other=6500, salt_paid=10000, apply_irc_68=True
        )
        self.assertEqual(snap["deduction_type"], "standard")
        self.assertEqual(snap["deduction_used"], 16100.0)


class TestSCorpCompOptimizer(unittest.TestCase):
    def test_needs_facts_on_missing_floor_and_missing_sstb(self) -> None:
        nf1 = calc_scorp_comp(net_business_profit_before_salary=250000, year=2026, status="single")
        self.assertEqual(nf1["status"], "NEEDS_FACTS")
        self.assertIn("reasonable_comp_floor", nf1["missing_facts"])

        nf2 = calc_scorp_comp(
            net_business_profit_before_salary=300000,
            year=2026,
            status="single",
            reasonable_comp_floor=90000,
        )
        self.assertEqual(nf2["status"], "NEEDS_FACTS")
        self.assertIn("is_sstb", nf2["missing_facts"])

    def test_four_way_coupled_tradeoff_and_401k_fill(self) -> None:
        # @TheAgencyCPA scenario: MFJ $400,000 profit before salary, Solo 401(k), non-SSTB
        r120 = calc_scorp_comp(
            net_business_profit_before_salary=400000,
            year=2026,
            status="mfj",
            candidate_salary=120000,
            is_sstb=False,
            want_solo_401k=True,
        )
        r190 = calc_scorp_comp(
            net_business_profit_before_salary=400000,
            year=2026,
            status="mfj",
            candidate_salary=190000,
            is_sstb=False,
            want_solo_401k=True,
        )
        # At $120k salary: 401(k) = $24,500 + 25%*$120k ($30,000) = $54,500
        self.assertEqual(r120["candidate_scorp"]["solo_401k_total"], 54500.0)
        # At $190k salary: 401(k) = $24,500 + 25%*$190k ($47,500) = $72,000 (fills 2026 § 415(c) cap!)
        self.assertEqual(r190["candidate_scorp"]["solo_401k_total"], 72000.0)
        # Higher salary also lowers QBI base while raising payroll tax (OASDI capped at $184,500!)
        self.assertGreater(
            r190["candidate_scorp"]["total_payroll_tax"],
            r120["candidate_scorp"]["total_payroll_tax"],
        )

    def test_box5_health_insurance_trap_and_single_customer_guardrail(self) -> None:
        # Box 5 trap: $10,000 cash salary with $18,000 >2% health premiums -> $8,000 disallowed!
        res = calc_scorp_comp(
            net_business_profit_before_salary=120000,
            year=2026,
            status="single",
            candidate_salary=10000,
            health_insurance_premiums=18000,
            is_sstb=False,
        )
        self.assertEqual(res["candidate_scorp"]["health_insurance_deducted"], 10000.0)
        self.assertEqual(res["candidate_scorp"]["health_insurance_box5_disallowed"], 8000.0)
        self.assertTrue(any("BOX 5" in w for w in res["warnings"]))

        # @JTPellsCPA trap: $80k single-customer income
        jt = calc_scorp_comp(
            net_business_profit_before_salary=80000,
            year=2026,
            status="single",
            reasonable_comp_floor=50000,
            is_sstb=False,
            income_stability="single_customer",
        )
        self.assertFalse(jt["scorp_financially_justified"])
        self.assertTrue(any("single-customer" in g.lower() for g in jt["qualitative_guardrails"]))

    def test_non_sstb_qbi_2_7_rule_raises_optimal_salary_above_low_floor(self) -> None:
        # Single non-SSTB $500k profit, floor $60k -> above $276.75k QBI ceiling, 50% W-2 cap binds at $60k!
        # Raising salary toward ~2/7 of profit unlocks massive QBI deduction that beats 2.9% Medicare tax!
        res = calc_scorp_comp(
            net_business_profit_before_salary=500000,
            year=2026,
            status="single",
            reasonable_comp_floor=60000,
            is_sstb=False,
            want_solo_401k=False,
        )
        self.assertGreater(res["optimal_scorp"]["salary"], 120000.0)
        self.assertGreater(res["gross_federal_tax_savings_vs_sole_prop"], 10000.0)

    def test_age_60_63_super_catchup(self) -> None:
        res = calc_scorp_comp(
            net_business_profit_before_salary=350000,
            year=2026,
            status="mfj",
            candidate_salary=190000,
            is_sstb=False,
            want_solo_401k=True,
            owner_age=61,
        )
        # $24,500 + $11,250 super catch-up + $47,500 employer = $83,250
        self.assertEqual(res["candidate_scorp"]["solo_401k_employee_deferral"], 35750.0)
        self.assertEqual(res["candidate_scorp"]["solo_401k_total"], 83250.0)


class TestSCorpBasisForm7203(unittest.TestCase):
    def test_bank_guaranteed_loan_excluded_and_distribution_ordering(self) -> None:
        # Beg stock = $20k, income = $5k, distributions = $30k -> $5k capital gain (even with $40k debt basis!)
        # Bank-guaranteed loan of $100k MUST contribute $0 to basis.
        res = calc_scorp_basis(
            beginning_stock_basis=20000,
            income_items=5000,
            distributions=30000,
            current_year_losses=50000,
            beginning_debt_basis=40000,
            bank_guaranteed_loans=100000,
        )
        self.assertEqual(res["tax_free_distributions"], 25000.0)
        self.assertEqual(res["taxable_capital_gain_distributions"], 5000.0)
        self.assertEqual(res["ending_stock_basis"], 0.0)
        # Debt basis ($40k) was untouched by distributions and absorbs $40k of the $50k loss; $10k suspended
        self.assertEqual(res["loss_absorbed_by_debt_basis"], 40000.0)
        self.assertEqual(res["total_allowed_losses"], 40000.0)
        self.assertEqual(res["total_suspended_losses"], 10000.0)
        self.assertEqual(res["ending_debt_basis"], 0.0)
        self.assertEqual(res["bank_guaranteed_loans_excluded"], 100000.0)
        self.assertTrue(any("BANK-GUARANTEED LOAN EXCLUDED" in w for w in res["warnings"]))

    def test_debt_basis_restoration_and_repayment_gain_character(self) -> None:
        # Prior losses reduced $50k loan down to $20k debt basis. Current year income = $40k, dist = $25k.
        # Net increase = 40k - 25k = $15k -> restores debt basis to $35k FIRST; remaining $25k income -> stock basis $25k -> $25k dist tax-free!
        r_rest = calc_scorp_basis(
            beginning_stock_basis=0,
            income_items=40000,
            distributions=25000,
            beginning_debt_basis=20000,
            debt_face_value=50000,
        )
        self.assertEqual(r_rest["debt_basis_restored"], 15000.0)
        self.assertEqual(r_rest["ending_debt_basis"], 35000.0)
        self.assertEqual(r_rest["taxable_capital_gain_distributions"], 0.0)
        self.assertEqual(r_rest["ending_stock_basis"], 0.0)

        # Loan repayment on reduced-basis open-account debt triggers ORDINARY income
        r_open = calc_scorp_basis(
            beginning_stock_basis=0,
            beginning_debt_basis=25000,
            debt_face_value=50000,
            loan_repayments=10000,
            is_formal_note=False,
        )
        self.assertEqual(r_open["loan_repayment_gain"], 5000.0)
        self.assertEqual(r_open["loan_repayment_gain_character"], "ordinary_income")

        # Formal written promissory note triggers CAPITAL gain
        r_note = calc_scorp_basis(
            beginning_stock_basis=0,
            beginning_debt_basis=25000,
            debt_face_value=50000,
            loan_repayments=10000,
            is_formal_note=True,
        )
        self.assertEqual(r_note["loan_repayment_gain"], 5000.0)
        self.assertEqual(r_note["loan_repayment_gain_character"], "capital_gain")

    def test_pro_rata_allocation_and_1367_1g_election(self) -> None:
        # Basis = $30k; nondeductible = $5k; losses = {$30k ordinary, $15k sec179, $15k ltcg} = $60k
        # Default: $5k nonded first -> $25k left for $60k losses -> pro-rata exact $25,000.00!
        r_def = calc_scorp_basis(
            beginning_stock_basis=30000,
            nondeductible_expenses=5000,
            current_year_losses={"ordinary_loss": 30000, "section_179": 15000, "long_term_cap_loss": 15000},
            elect_1367_1g=False,
        )
        self.assertEqual(r_def["total_allowed_losses"], 25000.0)
        self.assertEqual(r_def["total_suspended_losses"], 35000.0)
        self.assertEqual(sum(r_def["allowed_losses_by_category"].values()), 25000.0)
        self.assertEqual(r_def["election_1367_1g_extra_deductible_loss"], 5000.0)

        # With § 1.1367-1(g) election: full $30k goes to losses, $5k nondeductible carries over!
        r_1g = calc_scorp_basis(
            beginning_stock_basis=30000,
            nondeductible_expenses=5000,
            current_year_losses={"ordinary_loss": 30000, "section_179": 15000, "long_term_cap_loss": 15000},
            elect_1367_1g=True,
        )
        self.assertEqual(r_1g["total_allowed_losses"], 30000.0)
        self.assertEqual(r_1g["nondeductible_carryover_1367_1g"], 5000.0)


class TestMarginalCliffsScanner(unittest.TestCase):
    def test_salt_torpedo_45_5_emtr_and_no_false_positive_for_standard(self) -> None:
        # Single $525k AGI, $45k SALT, $25k other itemized -> INSIDE 35% bracket & 30% SALT phaseout!
        # Plus 0.5% charitable AGI floor on $5k cash charity: 35% * (1 + 0.30 + 0.005) = 45.675% -> 45.68% EMTR!
        res = calc_marginal_cliffs(
            agi=525000,
            year=2026,
            status="single",
            salt_paid=45000,
            itemized_other=25000,
            charitable_cash=5000,
            pretax_ira_balance=30000,
        )
        self.assertEqual(res["statutory_marginal_bracket"], "35%")
        self.assertEqual(res["effective_marginal_rate_next_income_pct"], 45.68)
        self.assertEqual(res["tax_saved_per_10k_pretax_deferral"], 4567.5)
        cliff_names = {c["cliff"] for c in res["active_and_nearby_cliffs"]}
        self.assertIn("obbba_salt_phaseout_torpedo", cliff_names)
        self.assertIn("charitable_0_5pct_agi_floor", cliff_names)
        self.assertIn("backdoor_roth_pro_rata_12_31", cliff_names)

        # Pure SALT torpedo without charity (Single $525k): exact 35% * 1.30 = 45.50%!
        res_pure = calc_marginal_cliffs(
            agi=525000, year=2026, status="single", salt_paid=45000, itemized_other=25000
        )
        self.assertEqual(res_pure["effective_marginal_rate_next_income_pct"], 45.5)
        self.assertEqual(res_pure["tax_saved_per_10k_pretax_deferral"], 4550.0)

        # Standard deduction filer at $525k must NOT get a false-positive SALT torpedo alert
        r_std = calc_marginal_cliffs(agi=525000, year=2026, status="mfj", salt_paid=12000, itemized_other=0)
        self.assertEqual(r_std["deduction_type"], "standard")
        self.assertNotIn("obbba_salt_phaseout_torpedo", {c["cliff"] for c in r_std["active_and_nearby_cliffs"]})

    def test_aca_400_fpl_cliff_and_qbi_needs_facts(self) -> None:
        # Family of 4 at $130,000 AGI in 2026 -> 400% FPL = $128,600 -> breached by $1,400!
        aca = calc_marginal_cliffs(
            agi=130000, year=2026, status="mfj", aca_marketplace_plan=True, household_size=4
        )
        aca_cliffs = [c for c in aca["active_and_nearby_cliffs"] if c["cliff"] == "aca_400pct_fpl_subsidy_cliff"]
        self.assertEqual(len(aca_cliffs), 1)
        self.assertEqual(aca_cliffs[0]["status"], "BREACHED")
        self.assertEqual(aca_cliffs[0]["fpl_400_threshold"], 128600.0)
        self.assertEqual(aca_cliffs[0]["excess_over_cliff"], 1400.0)

        # QBI above threshold without is_sstb propagates NEEDS_FACTS
        nf = calc_marginal_cliffs(agi=260000, year=2026, status="single", qbi=150000)
        self.assertEqual(nf["status"], "NEEDS_FACTS")
        self.assertIn("is_sstb", nf["missing_facts"])


class TestEstimatedPenaltyForm2210(unittest.TestCase):
    def test_exact_day_counts_and_withholding_cure_beats_dec_estimated_payment(self) -> None:
        # Required annual payment = min(90%*50k=45k, 110%*40k=44k) = $44,000 ($11k/qtr); $0 paid all year
        res = calc_estimated_penalty(
            current_year_tax=50000,
            prior_year_tax=40000,
            prior_year_agi=200000,
            status="mfj",
            year=2026,
            total_withholding=0,
            as_of_date="2026-12-15",
        )
        self.assertEqual(res["required_annual_payment"], 44000.0)
        self.assertEqual(res["safe_harbor_basis"], "110%_prior_year_tax")
        self.assertGreater(res["current_trajectory_penalty"], 1500.0)
        # Paying $44,000 on Dec 15 via 1040-ES still leaves substantial accrued penalty from Apr/Jun/Sep
        est_rem = res["catchup_estimated_payment_scenario"]["remaining_penalty"]
        self.assertGreater(est_rem, 800.0)
        # Retroactive Dec 31 W-2/IRA withholding of $44,000 wipes penalty completely to $0.00!
        wh_scen = res["dec31_withholding_cure_scenario"]
        self.assertEqual(wh_scen["additional_withholding_needed_for_zero_penalty"], 44000.0)
        self.assertEqual(wh_scen["remaining_penalty"], 0.0)
        self.assertEqual(wh_scen["extra_penalty_saved_vs_estimated_payment"], est_rem)

    def test_exact_five_day_late_q1_payment(self) -> None:
        # Q1 due 2026-04-15 ($10,000); paid 5 days late on 2026-04-20 at 6% Q2 2026 rate.
        # Exact simple daily interest: 10000 * 0.06 * (5 / 365) = $8.22!
        res = calc_estimated_penalty(
            current_year_tax=50000,
            prior_year_tax=40000,
            prior_year_agi=100000,
            status="single",
            year=2026,
            total_withholding=0,
            estimated_payments=[
                {"date": "2026-04-20", "amount": 10000},
                {"date": "2026-06-15", "amount": 10000},
                {"date": "2026-09-15", "amount": 10000},
                {"date": "2027-01-15", "amount": 10000},
            ],
        )
        expected = float((Decimal("10000") * Decimal("0.06") * Decimal("5") / Decimal("365")).quantize(Decimal("0.01")))
        self.assertEqual(res["current_trajectory_penalty"], expected)

    def test_de_minimis_and_zero_prior_year_exceptions(self) -> None:
        r_dm = calc_estimated_penalty(
            current_year_tax=10800, prior_year_tax=20000, total_withholding=10000, year=2026
        )
        self.assertEqual(r_dm["current_trajectory_penalty"], 0.0)
        self.assertIn("6654(e)(1)", r_dm["penalty_exception_applied"])

        r_zp = calc_estimated_penalty(
            current_year_tax=25000, prior_year_tax=0, total_withholding=0, year=2026
        )
        self.assertEqual(r_zp["current_trajectory_penalty"], 0.0)
        self.assertIn("6654(e)(2)", r_zp["penalty_exception_applied"])


class TestPriorYearK1OpeningTieOut(unittest.TestCase):
    def test_roll_forward_auto_ties_and_manual_variance_blocks_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ddir = Path(tmp)
            create_workspace(
                "acme-scorp-ty2025",
                display_name="Acme S-Corp Inc",
                template="s-corp-1120s",
                tax_year=2025,
                data_dir=ddir,
            )
            paths25 = resolve_workspace_paths("acme-scorp-ty2025", data_dir=ddir)
            # Post $100,000 cash contribution + $50,000 revenue -> ending equity = $150,000
            post_entry(
                paths25.books_db,
                entry_date="2025-01-10",
                fund_code="MAIN",
                description="Initial shareholder capital",
                lines=[
                    {"account_code": "1010", "side": "DR", "amount": 100000},
                    {"account_code": "3000", "side": "CR", "amount": 100000},
                ],
            )
            post_entry(
                paths25.books_db,
                entry_date="2025-06-15",
                fund_code="MAIN",
                description="Service revenue",
                lines=[
                    {"account_code": "1010", "side": "DR", "amount": 50000},
                    {"account_code": "4010", "side": "CR", "amount": 50000},
                ],
            )

            # Unconfigured passthrough on TY2025 emits non-blocking advisory warning
            cr25 = get_close_readiness("acme-scorp-ty2025", tax_year=2025, data_dir=ddir)
            self.assertEqual(cr25["k1_tieout"]["status"], "UNCONFIGURED_PASSTHROUGH")
            self.assertTrue(len(cr25["warnings"]) >= 1)

            # Roll forward into TY2026 -> automatically records $150,000.00 K-1 benchmark and ties out to $0.00!
            roll_forward_workspace(
                "acme-scorp-ty2025",
                target_slug="acme-scorp-ty2026",
                target_tax_year=2026,
                data_dir=ddir,
            )
            to26 = verify_prior_year_k1_tieout("acme-scorp-ty2026", data_dir=ddir)
            self.assertEqual(to26["status"], "TIED_OUT")
            self.assertEqual(to26["prior_year_k1_ending_equity_cents"], 15000000)
            self.assertEqual(to26["opening_ledger_equity_cents"], 15000000)
            self.assertEqual(to26["variance_cents"], 0)

            # Packet POSITIONS.md includes verified K-1 tie-out section
            pkt = build_year_end_packet("acme-scorp-ty2026", tax_year=2026, data_dir=ddir)
            with zipfile.ZipFile(pkt["output_path"], "r") as zf:
                pos_md = zf.read("POSITIONS.md").decode("utf-8")
            self.assertIn("Prior-Year Schedule K-1 / Opening Equity Tie-Out", pos_md)
            self.assertIn("`TIED_OUT`", pos_md)
            self.assertIn("$150,000.00", pos_md)

            # Recording a mismatched prior-year K-1 ending equity blocks close readiness!
            bad = set_prior_year_k1_tieout(
                "acme-scorp-ty2026",
                ending_equity_dollars="145000.00",
                k1_reference="TY2025 Filed 1120-S Sch L",
                data_dir=ddir,
            )
            self.assertEqual(bad["status"], "VARIANCE_DETECTED")
            self.assertEqual(bad["variance_cents"], 500000)
            cr26_bad = get_close_readiness("acme-scorp-ty2026", tax_year=2026, data_dir=ddir)
            self.assertEqual(cr26_bad["verdict"], "EXCEPTIONS_OPEN")
            self.assertTrue(any(b.startswith("k1_opening_equity_variance:") for b in cr26_bad["blockers"]))


class TestToolRegistrationAndRouting(unittest.TestCase):
    def test_all_new_tools_registered_and_routed(self) -> None:
        new_names = {
            "calc_scorp_comp",
            "calc_scorp_basis",
            "calc_marginal_cliffs",
            "calc_estimated_penalty",
        }
        calc_names = {t["name"] for t in TOOL_DEFINITIONS}
        mcp_names = {t["name"] for t in MCP_TOOLS}
        self.assertTrue(new_names.issubset(calc_names))
        self.assertTrue(new_names.issubset(mcp_names))
        self.assertTrue(new_names.issubset(set(CALC_EXAMPLES.keys())))

        # Dispatch check for all 4 via dispatch_calc
        for name in new_names:
            out = dispatch_calc(name, CALC_EXAMPLES[name])
            self.assertNotIn("error", out, f"Tool {name} failed on CALC_EXAMPLES: {out}")

        # Routing check: local small-model selector ranks the exact tool #1
        all_oai = [
            {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}}
            for t in MCP_TOOLS
        ]
        routing_cases = [
            ("Optimize S-Corp officer salary for Solo 401(k) and 2% shareholder health insurance Box 5", "calc_scorp_comp"),
            ("Calculate Form 7203 S-Corp stock basis, debt basis, suspended loss, and bank-guaranteed loan exclusion", "calc_scorp_basis"),
            ("Scan year-end effective marginal rate for OBBBA SALT phaseout torpedo and ACA 400% FPL cliff", "calc_marginal_cliffs"),
            ("Compute Form 2210 IRC 6654 estimated tax underpayment penalty and December bonus withholding cure", "calc_estimated_penalty"),
        ]
        for query, expected_tool in routing_cases:
            chosen = [t["function"]["name"] for t in _select_institutional_tools(query, all_oai, max_tools=10)]
            self.assertEqual(chosen[0], expected_tool, f"Expected {expected_tool} #1 for {query!r}, got {chosen}")


if __name__ == "__main__":
    unittest.main()
