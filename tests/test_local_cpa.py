"""Comprehensive, mutation-resistant unit, concurrency, and security test suite for LocalCPA."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from local_cpa.calc import (
    TOOL_DEFINITIONS,
    calc_asc230,
    calc_asc606_ssp,
    calc_asc740_tax,
    calc_asc805_ppa,
    calc_bank_recon,
    calc_bond,
    calc_cecl,
    calc_depreciation,
    calc_gasb34,
    calc_gasb_tax,
    calc_lease,
    calc_macrs,
    calc_sbita,
    calc_single_audit,
    calc_tax1040,
    check_journal_entry,
    dispatch_calc,
    eval_decimal_expr,
    parse_rate,
    to_bool,
)
from local_cpa.ledger import (
    budget_vs_actual,
    encumber,
    export_beancount,
    export_csv,
    export_trial_balance_md,
    gasb34_bridge_from_ledger,
    init_ledger,
    liquidate_encumbrance,
    open_ledger,
    post_budget,
    post_entry,
    reverse_entry,
    trial_balance,
    verify_chain,
)
from local_cpa.mcp_server import MCP_TOOLS, handle_jsonrpc_message, handle_tool_call
from local_cpa.rag import ingest_path, rag_stats, search_index
from local_cpa.setup_wizard import configure_mcp_client, run_doctor
from local_cpa.web import create_server, run_local_llm_chat


class TestCalculatorsAndEdgeCases(unittest.TestCase):
    def test_eval_decimal_expr_commas_and_multiarg_functions(self):
        # Finding #5: commas inside multi-arg function calls must NEVER be stripped
        self.assertEqual(eval_decimal_expr("max(1,200)")["rounded_2"], 200.0)
        self.assertEqual(eval_decimal_expr("min(100,200,300)")["rounded_2"], 100.0)
        self.assertAlmostEqual(eval_decimal_expr("pv_annuity($50,000, 0.06, 3)")["rounded_2"], 133650.60, places=2)
        self.assertAlmostEqual(eval_decimal_expr("$1,250,000 * 0.05")["rounded_2"], 62500.00, places=2)
        with self.assertRaises(ValueError):
            eval_decimal_expr("__import__('os').system('echo nope')")

    def test_strict_rate_parsing_no_percent_guessing(self):
        # Finding #4: unambiguous decimal [0, 1] or explicit '%' string; reject bare > 1
        self.assertEqual(str(parse_rate(0.01)), "0.01")
        self.assertEqual(str(parse_rate("1%")), "0.01")
        self.assertEqual(str(parse_rate("6.5%")), "0.065")
        self.assertEqual(str(parse_rate(1)), "1")
        with self.assertRaises(ValueError):
            parse_rate(5)
        with self.assertRaises(ValueError):
            parse_rate(-0.01)
        with self.assertRaises(ValueError):
            calc_cecl(buckets=[{"amount": 100000, "rate": 2}], unadj_bal=0)
        # Explicit '1%' on $100k books $1,000, NOT $100,000
        res = calc_cecl(buckets=[{"amount": 100000, "rate": "1%"}], unadj_bal=0)
        self.assertEqual(res["required_ending_allowance"], 1000.0)

    def test_strict_boolean_parsing(self):
        # Low finding: string "false" must NOT evaluate to True
        self.assertFalse(to_bool("false"))
        self.assertFalse(to_bool("FALSE"))
        self.assertFalse(to_bool("0"))
        self.assertTrue(to_bool("true"))
        with self.assertRaises(ValueError):
            to_bool("maybe")
        res = calc_lease(pmt=10000, years=3, rate=0.06, due="false")
        self.assertEqual(res["annuity_type"], "ordinary_annuity")
        self.assertEqual(res["pv_periods_in_liability"], 3)

    def test_lease_annuity_due_and_schedule(self):
        res = calc_lease(pmt=100000, years=5, rate="6%", due=True, idc=5000, incentive=2000, std="GASB 87", schedule=True)
        self.assertEqual(res["pv_periods_in_liability"], 4)
        self.assertTrue(res["je_check"]["balanced"])
        self.assertEqual(len(res["amortization_schedule"]), 4)
        self.assertEqual(res["amortization_schedule"][-1]["end_liability"], 0.0)
        with self.assertRaises(ValueError):
            calc_lease(pmt=10000, years=0, rate=0.06)

    def test_sbita_stage_discrimination(self):
        res = calc_sbita(pmt=60000, years=4, rate="5%", prelim=12000, impl=25000, training=8000)
        self.assertEqual(res["capitalized_impl_costs"], 25000.0)
        self.assertEqual(res["expensed_prelim_and_training"], 20000.0)
        self.assertTrue(res["je_check"]["balanced"])

    def test_bond_bounds_and_final_period(self):
        disc = calc_bond(face=1000000, stated_rate="6%", market_rate="8%", years=5, freq=2, period=1)
        self.assertEqual(disc["discount_or_premium"], "discount")
        self.assertTrue(disc["je_check"]["balanced"])
        prem = calc_bond(face=1000000, stated_rate="8%", market_rate="6%", years=5, freq=2, period=10)
        self.assertEqual(prem["discount_or_premium"], "premium")
        self.assertEqual(prem["ending_carrying_value"], 1000000.0)
        self.assertTrue(prem["je_check"]["balanced"])
        # Low finding: period > years*freq must be rejected
        with self.assertRaises(ValueError):
            calc_bond(face=1000000, stated_rate=0.06, market_rate=0.08, years=5, freq=2, period=25)
        with self.assertRaises(ValueError):
            calc_bond(face=1000000, stated_rate=0.06, market_rate=0.08, years=5, freq=2, period=0)

    def test_macrs_hy_and_q4_mq(self):
        self.assertEqual(calc_macrs(cost=200000, recovery_years=5, year=1, convention="HY")["depreciation"], 40000.0)
        self.assertEqual(calc_macrs(cost=200000, recovery_years=5, year=1, convention="MQ", quarter=4)["depreciation"], 10000.0)

    def test_gasb34_and_asc230_opposite_signs(self):
        g = calc_gasb34(fund_change=100000, cap_outlay=250000, depr=80000, bond_proceeds=150000, principal_repaid=40000, unavail_rev_delta=15000)
        self.assertEqual(g["gw_change_in_net_position"], 175000.0)
        c = calc_asc230(net_income=100000, depr=80000, gain_sale=10000, loss_sale=5000, ar_delta=20000, ap_delta=15000)
        self.assertEqual(c["operating_cash_flow"], 170000.0)

    def test_gasb_tax_and_bank_recon(self):
        gt = calc_gasb_tax(gross_levy=1000000, allowance=20000, collected_fy=850000, collected_60d=70000)
        self.assertEqual(gt["property_tax_revenue"], 920000.0)
        self.assertEqual(gt["deferred_inflows_unavailable"], 60000.0)
        self.assertTrue(gt["je_check"]["balanced"])

        br = calc_bank_recon(bank_bal=50000, book_bal=52000, dit=8000, osc=4500, bank_fee=150, unrecorded_deposit=1650)
        self.assertTrue(br["reconciled"])
        self.assertEqual(br["adjusted_bank_balance"], 53500.0)
        self.assertTrue(br["je_check"]["balanced"])

    def test_cecl_expense_and_recovery(self):
        exp = calc_cecl(buckets=[{"amount": 100000, "rate": 0.02}, {"amount": 20000, "rate": "10%"}], unadj_bal=1500, unadj_side="credit")
        self.assertEqual(exp["required_ending_allowance"], 4000.0)
        self.assertEqual(exp["credit_loss_expense_adjustment"], 2500.0)
        self.assertTrue(exp["je_check"]["balanced"])
        rec = calc_cecl(buckets=[{"amount": 100000, "rate": 0.01}], unadj_bal=5500, unadj_side="credit")
        self.assertEqual(rec["credit_loss_expense_adjustment"], -4500.0)
        self.assertTrue(rec["je_check"]["balanced"])

    def test_tax1040_exact_bracket_amounts_and_missing_input_guard(self):
        # Finding #7 & #14: require input AND assert exact dollar tax amounts
        with self.assertRaises(ValueError):
            calc_tax1040()
        # 2026 Single $100,000 taxable income:
        # 12,400 * 0.10 = 1,240.00
        # (50,400 - 12,400) * 0.12 = 4,560.00
        # (100,000 - 50,400) * 0.22 = 10,912.00 -> total = 16,712.00
        s26 = calc_tax1040(taxable_income=100000, year=2026, status="single")
        self.assertEqual(s26["ordinary_income_tax"], 16712.00)
        self.assertEqual(s26["marginal_rate"], "22%")
        self.assertIn("scope_limitations", s26)

        # 2026 MFJ AGI $700,000, itemized_other=$25,000, salt_paid=$45,000 -> SALT floored at $10,000
        # TI = 700,000 - 35,000 = 665,000
        # 24,800*0.10 + 76,000*0.12 + 110,600*0.22 + 192,150*0.24 + 108,900*0.32 + 152,550*0.35
        # = 2,480 + 9,120 + 24,332 + 46,116 + 34,848 + 53,392.50 = 170,288.50
        mfj26 = calc_tax1040(agi=700000, year=2026, status="mfj", itemized_other=25000, salt_paid=45000)
        self.assertEqual(mfj26["salt_allowed"], 10000.0)
        self.assertEqual(mfj26["taxable_income"], 665000.0)
        self.assertEqual(mfj26["ordinary_income_tax"], 170288.50)

    def test_asc805_ppa_expenses_legal_fees(self):
        res = calc_asc805_ppa(purchase_price=5000000, fair_value_assets=4800000, assumed_liabilities=900000, acquisition_fees=150000)
        self.assertEqual(res["net_identifiable_assets"], 3900000.0)
        self.assertEqual(res["goodwill"], 1100000.0)
        self.assertEqual(res["acquisition_fees_expensed"], 150000.0)
        self.assertTrue(res["je_check"]["balanced"])

    def test_asc740_normal_nol_loss_and_reversing_diffs(self):
        # Finding #6: all four ASC 740 regimes must tie out and balance!
        # 1. Normal profitable year
        r1 = calc_asc740_tax(pretax_book_income=500000, statutory_rate=0.21, perm_favorable=20000, perm_unfavorable=30000, temp_taxable=40000, temp_deductible=10000)
        self.assertEqual(r1["taxable_income"], 480000.0)
        self.assertEqual(r1["current_tax_expense"], 100800.0)
        self.assertEqual(r1["total_tax_expense"], 107100.0)
        self.assertTrue(r1["je_check"]["balanced"])

        # 2. Book income $10,000 with $50,000 temp taxable diff -> $40,000 NOL DTA ($8,400) offsets $10,500 DTL -> $2,100 tax (21.00% ETR!)
        r2 = calc_asc740_tax(pretax_book_income=10000, statutory_rate=0.21, temp_taxable=50000)
        self.assertEqual(r2["nol_carryforward_generated"], 40000.0)
        self.assertEqual(r2["dta_nol_increase"], 8400.0)
        self.assertEqual(r2["total_tax_expense"], 2100.0)
        self.assertEqual(r2["effective_tax_rate"], "21.00%")
        self.assertTrue(r2["je_check"]["balanced"])

        # 3. Pretax book loss -$100,000 -> creates $21,000 NOL DTA and -$21,000 tax benefit
        r3 = calc_asc740_tax(pretax_book_income=-100000, statutory_rate=0.21)
        self.assertEqual(r3["dta_nol_increase"], 21000.0)
        self.assertEqual(r3["total_tax_expense"], -21000.0)
        self.assertTrue(r3["je_check"]["balanced"])

        # 4. Negative (reversing) temporary differences -> balanced JE!
        r4 = calc_asc740_tax(pretax_book_income=200000, statutory_rate=0.21, temp_taxable=-30000, temp_deductible=-15000)
        self.assertEqual(r4["taxable_income"], 215000.0)
        self.assertEqual(r4["total_tax_expense"], 42000.0)
        self.assertTrue(r4["je_check"]["balanced"])

    def test_single_audit_exact_2cfr200_518_boundary(self):
        # 2 CFR 200.501: >= $1,000,000 requires Single Audit
        self.assertFalse(calc_single_audit(999999.99)["single_audit_required"])
        self.assertTrue(calc_single_audit(1000000.00)["single_audit_required"])
        # 2 CFR 200.518(b)(1): Type A is awards *exceeding* threshold (> $1,000,000)
        res = calc_single_audit(
            total_federal_awards=30000000,
            low_risk_auditee="false",
            programs=[
                {"aln": "20.205", "name": "Exactly At Threshold", "expenditures": 1000000},
                {"aln": "20.206", "name": "Exceeds Threshold", "expenditures": 1000001},
                {"aln": "14.218", "name": "Exactly At 25% Floor", "expenditures": 250000},
            ],
        )
        self.assertEqual(res["minimum_coverage_pct"], "40%")
        self.assertEqual(res["programs"][0]["classification"], "Type B (Risk Assessment Required)")
        self.assertEqual(res["programs"][1]["classification"], "Type A")
        self.assertEqual(res["programs"][2]["classification"], "Type B (Small - Exempt from Risk Assessment)")

    def test_depreciation_and_asc606_ssp(self):
        ddb = calc_depreciation(cost=100000, salvage=10000, useful_life=5, method="ddb", year=1)
        self.assertEqual(ddb["depreciation"], 40000.0)
        self.assertEqual(ddb["schedule"][-1]["ending_nbv"], 10000.0)

        rev = calc_asc606_ssp(
            transaction_price=90000,
            obligations=[
                {"name": "Software License", "ssp": 60000, "pct_complete": 1.0},
                {"name": "12-Month Support", "ssp": 40000, "pct_complete": "25%"},
            ],
        )
        self.assertEqual(rev["recognized_revenue"], 63000.0)
        self.assertEqual(rev["deferred_revenue"], 27000.0)
        self.assertTrue(rev["je_check"]["balanced"])
        with self.assertRaises(ValueError):
            calc_asc606_ssp(90000, [{"name": "Bad", "ssp": 100, "pct_complete": 25}])

    def test_check_je_and_23_tools(self):
        bad = check_journal_entry([
            {"side": "DR", "account": "Allowance for Credit Losses", "amount": 5000},
            {"side": "CR", "account": "Credit Loss Expense", "amount": 4000},
        ])
        self.assertFalse(bad["balanced"])
        self.assertGreaterEqual(len(bad["warnings"]), 2)
        self.assertEqual(len(TOOL_DEFINITIONS), 27)
        self.assertEqual(dispatch_calc("calc_expr", {"expr": "2 + 2"})["rounded_2"], 4.0)

    def test_schedule_se_cap_gains_and_qbi_199a(self):
        from local_cpa.calc_extra import calc_cap_gains, calc_qbi_199a, calc_schedule_se

        # Schedule SE: 2026 Single, $140,000 net profit, $80,000 W-2 SS wages (cap $184,500 -> $104,500 remaining)
        # net SE = 140,000 * 0.9235 = 129,290.00; OASDI = 104,500 * 0.124 = 12,958.00; Med = 129,290 * 0.029 = 3,749.41
        # Total SE = 16,707.41; 50% deduction = 8,353.71; Addl Med on (80,000+129,290 - 200,000) = 9,290 * 0.009 = 83.61
        se = calc_schedule_se(140000, w2_ss_wages=80000, year=2026, status="single")
        self.assertEqual(se["net_se_earnings_9235"], 129290.00)
        self.assertEqual(se["oasdi_tax_12_4pct"], 12958.00)
        self.assertEqual(se["medicare_tax_2_9pct"], 3749.41)
        self.assertEqual(se["total_se_tax"], 16707.41)
        self.assertEqual(se["deductible_half_se_tax"], 8353.71)
        self.assertEqual(se["additional_medicare_tax_8959"], 83.61)

        # Capital gains + NIIT: 2026 MFJ, ord TI $90,000, LTCG $60,000, MAGI $280,000
        # 0% room = 98,900 - 90,000 = 8,900; 15% on 51,100 = 7,665.00; NIIT = min(60,000, 30,000) * 0.038 = 1,140.00
        cg = calc_cap_gains(90000, 60000, year=2026, status="mfj", magi=280000)
        self.assertEqual(cg["preferential_tax"], 7665.00)
        self.assertEqual(cg["niit_tax_3_8pct"], 1140.00)
        self.assertEqual(cg["total_cap_gains_and_niit"], 8805.00)

        # QBI § 199A (2026 Single OBBBA $201,750 threshold, $75,000 widened phase-in)
        # Below threshold: full 20%
        q_low = calc_qbi_199a(100000, 150000, year=2026, status="single")
        self.assertEqual(q_low["qbi_deduction"], 20000.0)
        # Above SSTB ceiling ($276,750): $0
        q_sstb_hi = calc_qbi_199a(200000, 300000, w2_wages=100000, is_sstb=True, year=2026, status="single")
        self.assertEqual(q_sstb_hi["qbi_deduction"], 0.0)
        # Above non-SSTB ceiling: limited to 50% W-2 = $50k > 25% W-2 + 2.5% UBIA
        q_non_hi = calc_qbi_199a(400000, 350000, w2_wages=100000, ubia=0, is_sstb=False, year=2026, status="single")
        self.assertEqual(q_non_hi["qbi_deduction"], 50000.0)

    def test_audit_sample_inventory_and_payroll(self):
        from local_cpa.calc_extra import calc_audit_sample, calc_inventory, calc_payroll_je

        # MUS: $2.5M BV, $125k TM, 95% confidence (RF=3.0) -> n=60, J=$41,666.67
        mus = calc_audit_sample(2500000, 125000, 95, findings=[{"book_value": 10000, "audit_value": 8000}])
        self.assertEqual(mus["sample_size"], 60)
        self.assertEqual(mus["evaluation"]["conclusion"], "REJECT_POPULATION_EXCEEDS_TOLERABLE")

        # ASC 330 FIFO + LCNRV write-down
        inv = calc_inventory(layers=[{"units": 100, "unit_cost": 40}, {"units": 150, "unit_cost": 50}], units_sold=140, method="fifo", nrv_per_unit=48)
        self.assertEqual(inv["cogs"], 6000.0)  # 100*40 + 40*50
        self.assertEqual(inv["ending_inventory_cost"], 5500.0)  # 110*50
        self.assertEqual(inv["lcnrv_writedown"], 220.0)  # 110*(50-48)
        self.assertTrue(inv["je_check"]["balanced"])

        # Payroll & Employer Tax balanced JEs
        pr = calc_payroll_je(gross_wages=5000, federal_withholding=650, state_withholding=200, ytd_wages_prior=2000, suta_rate="2.7%", year=2026)
        self.assertEqual(pr["employee_fica"], 382.50)  # 310 SS + 72.50 Med
        self.assertEqual(pr["net_pay"], 3767.50)
        self.assertEqual(pr["employer_futa"], 30.00)  # 5000 * 0.006 (under 7000 cap)
        self.assertTrue(pr["payroll_je_check"]["balanced"])
        self.assertTrue(pr["employer_tax_je_check"]["balanced"])

    def test_zero_trust_bank_csv_and_auc240_gl_anomalies(self):
        from local_cpa.intake import audit_bank_csv, audit_gl_anomalies

        csv_ok = (
            "Date,Description,Amount\n"
            "2026-07-01,Customer Deposit,5000.00\n"
            "2026-07-02,Office Rent,-2000.00\n"
            "2026-07-02,Office Rent,-2000.00\n"
        )
        res_ok = audit_bank_csv(csv_ok, opening_balance=10000, closing_balance=11000)
        self.assertTrue(res_ok["tie_out"]["reconciled"])
        types = {e["type"] for e in res_ok["exceptions"]}
        self.assertIn("possible_duplicate", types)
        self.assertIn("large_round_dollar", types)

        res_bad = audit_bank_csv(csv_ok, opening_balance=10000, closing_balance=12500)
        self.assertFalse(res_bad["tie_out"]["reconciled"])
        self.assertFalse(res_bad["ready_for_draft_posting"])

        # AU-C 240 GL anomaly scan (weekend posting + round-thousand + unbalanced entry)
        gl_csv = (
            "entry_id,entry_date,account_code,description,debit,credit\n"
            "1,2026-07-04,1000,Saturday deposit,5000.00,0.00\n"
            "1,2026-07-04,4000,Saturday deposit,0.00,5000.00\n"
            "2,2026-07-06,5100,Unbalanced entry,1000.00,0.00\n"
            "2,2026-07-06,1000,Unbalanced entry,0.00,900.00\n"
        )
        gl_res = audit_gl_anomalies(csv_text=gl_csv)
        self.assertEqual(len(gl_res["unbalanced_entries"]), 1)
        self.assertEqual(len(gl_res["weekend_postings"]), 1)
        self.assertGreaterEqual(gl_res["round_dollar_count"], 3)


class TestHardenedLedger(unittest.TestCase):
    def test_concurrent_64_posts_zero_forks(self):
        # Finding #2: 64 concurrent writes across 8 threads must produce zero hash-chain forks
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "concurrent.sqlite"
            init_ledger(db, template="commercial")

            def worker(i: int):
                return post_entry(
                    db, "2026-07-01", "MAIN", f"Concurrent entry {i}",
                    [{"account_code": "1000", "side": "DR", "amount": 10 + i}, {"account_code": "4000", "side": "CR", "amount": 10 + i}],
                    reference=f"C-{i}",
                )

            with ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(worker, range(64)))
            self.assertEqual(len(results), 64)
            chain = verify_chain(db)
            self.assertTrue(chain["valid"], chain)
            self.assertEqual(chain["entries_verified"], 64)

    def test_all_triggers_insert_or_replace_and_tamper_detection(self):
        # Findings #3 & #14: test ALL 4 JE/JL triggers + INSERT OR REPLACE + used account/fund triggers + verify_chain failure detection
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "immut.sqlite"
            init_ledger(db, template="gasb-municipal")
            # Low finding: also init commercial in same DB — no account code collision (2600 vs 2650)!
            init_ledger(db, template="commercial")
            con_check = open_ledger(db)
            codes = {r[0] for r in con_check.execute("SELECT code FROM accounts").fetchall()}
            self.assertIn("2600", codes)
            self.assertIn("2650", codes)
            con_check.close()

            e1 = post_entry(
                db, "2026-07-01", "GF", "Tax receipt",
                [{"account_code": "1010", "side": "DR", "amount": 500}, {"account_code": "4010", "side": "CR", "amount": 500}],
            )
            con = open_ledger(db)
            # Trigger 1: UPDATE journal_entries
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE journal_entries SET description = 'hacked' WHERE id = ?", (e1["entry_id"],))
            # Trigger 2: DELETE journal_entries
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("DELETE FROM journal_entries WHERE id = ?", (e1["entry_id"],))
            # Trigger 3: UPDATE journal_lines
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE journal_lines SET debit_cents = 1 WHERE entry_id = ?", (e1["entry_id"],))
            # Trigger 4: DELETE journal_lines
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("DELETE FROM journal_lines WHERE entry_id = ?", (e1["entry_id"],))
            # Finding #3: INSERT OR REPLACE must be blocked by recursive_triggers=ON!
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    "INSERT OR REPLACE INTO journal_lines(id, entry_id, account_code, debit_cents, credit_cents, memo) VALUES (1, 1, '1010', 999999, 0, 'pwn')"
                )
            # Used account & fund modification blocked
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE accounts SET acct_type = 'REVENUE' WHERE code = '1010'")
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE funds SET fund_type = 'commercial' WHERE code = 'GF'")
            con.close()

            # Mutation check: if someone directly edits raw DB (bypassing triggers via DROP TRIGGER), verify_chain MUST catch it!
            raw = sqlite3.connect(db)
            raw.execute("DROP TRIGGER prevent_je_update")
            raw.execute("UPDATE journal_entries SET description = 'tampered' WHERE id = 1")
            raw.commit()
            raw.close()
            broken = verify_chain(db)
            self.assertFalse(broken["valid"])
            self.assertIn("mismatch", broken["error"].lower())

    def test_hmac_keyed_chain_and_read_only_protection(self):
        with tempfile.TemporaryDirectory() as td:
            # Finding #9: verify_chain on an unrelated SQLite file must NOT add ledger tables to it
            other = Path(td) / "unrelated.sqlite"
            c = sqlite3.connect(other)
            c.execute("CREATE TABLE notes (id INT)")
            c.commit()
            c.close()
            with self.assertRaises(ValueError):
                verify_chain(other)
            c2 = sqlite3.connect(other)
            tables = {r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            c2.close()
            self.assertEqual(tables, {"notes"})

            # HMAC keyed chain
            db = Path(td) / "hmac.sqlite"
            os.environ["LOCAL_CPA_HMAC_KEY"] = "secret-audit-key"
            try:
                init_ledger(db, template="commercial")
                post_entry(db, "2026-07-01", "MAIN", "Sale", [
                    {"account_code": "1000", "side": "DR", "amount": 100},
                    {"account_code": "4000", "side": "CR", "amount": 100},
                ])
                ok = verify_chain(db)
                self.assertTrue(ok["valid"])
                self.assertEqual(ok["mode"], "hmac-sha256")
                bad = verify_chain(db, hmac_key="wrong-key")
                self.assertFalse(bad["valid"])
            finally:
                os.environ.pop("LOCAL_CPA_HMAC_KEY", None)

    def test_dates_encumbrances_atomicity_reversals_and_csv_escape(self):
        # Findings #11, #12 & Low CSV formula injection
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "town.sqlite"
            init_ledger(db, template="gasb-municipal")
            # Invalid dates rejected
            with self.assertRaises(ValueError):
                post_entry(db, "not-a-date", "GF", "Bad", [
                    {"account_code": "1010", "side": "DR", "amount": 10},
                    {"account_code": "4010", "side": "CR", "amount": 10},
                ])
            with self.assertRaises(ValueError):
                post_entry(db, "2026-02-31", "GF", "Bad", [
                    {"account_code": "1010", "side": "DR", "amount": 10},
                    {"account_code": "4010", "side": "CR", "amount": 10},
                ])

            post_budget(db, "2026-07-01", "GF", estimated_revenues=5000000, appropriations=4800000)
            # Liquidating a never-encumbered PO must fail
            with self.assertRaises(ValueError):
                liquidate_encumbrance(db, "2026-07-10", "GF", 10000, 10000, "5800", "PO-GHOST", "Ghost PO")

            encumber(db, "2026-07-15", "GF", 120000, "PO-1", "Truck")
            # Failed liquidation (invalid expenditure account) must roll back BOTH entries atomically!
            with self.assertRaises(sqlite3.IntegrityError):
                liquidate_encumbrance(db, "2026-08-01", "GF", 120000, 115000, "9999-BAD", "PO-1", "Truck")
            self.assertEqual(budget_vs_actual(db, "GF")["outstanding_encumbrances"], 120000.0)

            # Valid liquidation succeeds
            liq = liquidate_encumbrance(db, "2026-08-01", "GF", 120000, 115000, "5800", "PO-1", "Truck")
            self.assertEqual(liq["budget_variance_favorable"], 5000.0)
            # Second liquidation of same PO rejected
            with self.assertRaises(ValueError):
                liquidate_encumbrance(db, "2026-08-02", "GF", 1000, 1000, "5800", "PO-1", "Dup")

            # Period filter on budget-vs-actual
            bva_july = budget_vs_actual(db, "GF", start_date="2026-07-01", end_date="2026-07-31")
            self.assertEqual(bva_july["outstanding_encumbrances"], 120000.0)
            self.assertEqual(bva_july["actual_expenditures"], 0.0)

            # Single-use reversal (duplicate reversal rejected!)
            e_formula = post_entry(
                db, "2026-08-10", "GF", "=cmd|' /C calc'!A0",
                [{"account_code": "1010", "side": "DR", "amount": 500}, {"account_code": "4010", "side": "CR", "amount": 500}],
                reference="+SUM(A1:A2)",
            )
            reverse_entry(db, e_formula["entry_id"], "2026-08-11", "Mistake")
            with self.assertRaises(ValueError):
                reverse_entry(db, e_formula["entry_id"], "2026-08-12", "Second reversal")

            # CSV formula injection neutralized
            csv_out = export_csv(db, "GF")
            self.assertIn("'=cmd|", csv_out)
            self.assertIn("'+SUM(A1:A2)", csv_out)
            self.assertIn("entry_hash:", export_beancount(db, "GF"))
            self.assertIn("VERIFIED", export_trial_balance_md(db, "GF"))


class TestMCPAndSecurity(unittest.TestCase):
    def test_mcp_path_confinement_and_malformed_frames(self):
        # Finding #9: db_path outside LOCAL_CPA_HOME must be rejected
        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("LOCAL_CPA_HOME")
            os.environ["LOCAL_CPA_HOME"] = td
            try:
                with self.assertRaises(ValueError):
                    handle_tool_call("ledger_init", {"db_path": "/tmp/escape.sqlite"})
                with self.assertRaises(ValueError):
                    handle_tool_call("ledger_init", {"db_path": "../escape.sqlite"})
                # Confined relative path succeeds
                ok = handle_tool_call("ledger_init", {"db_path": "client_a.sqlite", "template": "commercial"})
                self.assertEqual(ok["funds"], 1)
            finally:
                if old_home is None:
                    os.environ.pop("LOCAL_CPA_HOME", None)
                else:
                    os.environ["LOCAL_CPA_HOME"] = old_home

        # Finding #10: malformed frames ([], 42, bad JSON), ping, and silent notifications
        self.assertEqual(handle_jsonrpc_message([])["error"]["code"], -32600)
        self.assertEqual(handle_jsonrpc_message(42)["error"]["code"], -32600)
        self.assertEqual(handle_jsonrpc_message({"jsonrpc": "2.0", "id": 7, "method": "ping"})["result"], {})
        self.assertIsNone(handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(handle_jsonrpc_message({"jsonrpc": "2.0", "method": "custom/notify"}))

        # Live stdio roundtrip including malformed JSON line and list frame
        raw_input = "\n".join([
            "not json",
            "[]",
            "42",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "local_cpa.mcp_server"],
            input=raw_input,
            text=True,
            capture_output=True,
            check=True,
        )
        lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines()]
        # 5 replies (notification gets ZERO reply!)
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["error"]["code"], -32600)
        self.assertEqual(lines[2]["error"]["code"], -32600)
        self.assertEqual(lines[3]["result"], {})
        self.assertEqual(len(lines[4]["result"]["tools"]), 45)

    def test_web_security_csrf_host_origin_redirect_proxy_and_bind(self):
        # Low finding: refuse non-loopback bind without explicit flag
        with self.assertRaises(ValueError):
            create_server(host="0.0.0.0", port=0)

        # Finding #8: non-loopback rejected AND HTTP redirects blocked even from 127.0.0.1!
        with self.assertRaises(ValueError):
            run_local_llm_chat("https://api.openai.com/v1", "gpt", "hi")

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, *a): return
            def do_POST(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", "https://evil.example/steal")
                self.end_headers()

        redir_srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        rt = threading.Thread(target=redir_srv.serve_forever, daemon=True)
        rt.start()
        try:
            with self.assertRaises(ValueError) as ctx:
                run_local_llm_chat(f"http://127.0.0.1:{redir_srv.server_address[1]}/v1", "qwen", "hi")
            self.assertIn("redirect", str(ctx.exception).lower())
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            rt.join(timeout=2)

        # Finding #1: CSRF token, Origin, Host (DNS rebinding), and Content-Type enforcement
        with tempfile.TemporaryDirectory() as td:
            ldb = Path(td) / "web.sqlite"
            rdb = Path(td) / "rag.sqlite"
            srv = create_server(host="127.0.0.1", port=0, ledger_path=ldb, rag_path=rdb)
            port = srv.server_address[1]
            token = srv.session_token
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Spoofed Host header (DNS rebinding) rejected with 403
                req = urllib.request.Request(base + "/api/ledger/export?format=beancount", headers={"Host": "evil.example", "X-LocalCPA-Token": token})
                with self.assertRaises(urllib.error.HTTPError) as e:
                    opener.open(req, timeout=5)
                self.assertEqual(e.exception.code, 403)

                # 2. Cross-origin text/plain POST rejected with 403
                req = urllib.request.Request(
                    base + "/api/ledger/init",
                    data=b'{"template":"commercial"}',
                    headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
                )
                with self.assertRaises(urllib.error.HTTPError) as e:
                    opener.open(req, timeout=5)
                self.assertEqual(e.exception.code, 403)

                # 3. Missing X-LocalCPA-Token rejected with 403
                req = urllib.request.Request(
                    base + "/api/ledger/init",
                    data=b'{"template":"commercial"}',
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as e:
                    opener.open(req, timeout=5)
                self.assertEqual(e.exception.code, 403)

                # 4. Valid token + text/plain rejected with 415
                req = urllib.request.Request(
                    base + "/api/ledger/init",
                    data=b'{"template":"commercial"}',
                    headers={"X-LocalCPA-Token": token, "Content-Type": "text/plain"},
                )
                with self.assertRaises(urllib.error.HTTPError) as e:
                    opener.open(req, timeout=5)
                self.assertEqual(e.exception.code, 415)

                # 5. Legitimate token + JSON succeeds
                req = urllib.request.Request(
                    base + "/api/ledger/init",
                    data=b'{"template":"gasb-municipal"}',
                    headers={"X-LocalCPA-Token": token, "Content-Type": "application/json"},
                )
                with opener.open(req, timeout=5) as r:
                    self.assertEqual(json.loads(r.read().decode())["funds"], 5)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

    def test_rag_and_setup_wizard(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "gasb96.md"
            f.write_text("# GASB 96\nInitial implementation outlays are capitalized; staff training is expensed.\n", encoding="utf-8")
            rdb = Path(td) / "rag.sqlite"
            self.assertEqual(ingest_path(rdb, f, domain="gasb")["added"], 1)
            hits = search_index("GASB 96 staff training", db_path=rdb, top_k=3)
            self.assertIn("GASB 96", hits[0]["citations"])
            self.assertEqual(rag_stats(rdb)["documents"], 1)

        doc = run_doctor(probe_llms=False)
        self.assertIn("mcp_command", doc)
        self.assertIn("local-cpa", configure_mcp_client("print")["snippet"]["mcpServers"])
        self.assertTrue(configure_mcp_client("claude", dry_run=True)["dry_run"])


class TestAuditRegressionsAndMutationGuards(unittest.TestCase):
    def test_n1_legacy_v1_ledger_verify_and_write_guard(self):
        from local_cpa.ledger import _compute_entry_hash_v1

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "legacy_v1.sqlite"
            con = sqlite3.connect(db)
            con.executescript(
                """
                CREATE TABLE funds (code TEXT PRIMARY KEY, name TEXT, fund_type TEXT, basis TEXT);
                CREATE TABLE accounts (code TEXT PRIMARY KEY, name TEXT, acct_type TEXT, normal_side TEXT, gasb34_class TEXT);
                CREATE TABLE journal_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, entry_date TEXT, fund_code TEXT, description TEXT,
                    reference TEXT, reverses_entry_id INTEGER, prev_hash TEXT, entry_hash TEXT, created_at TEXT
                );
                CREATE TABLE journal_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER, account_code TEXT,
                    debit_cents INTEGER, credit_cents INTEGER, memo TEXT
                );
                INSERT INTO funds VALUES ('MAIN', 'General', 'commercial', 'full_accrual');
                INSERT INTO accounts VALUES ('1000', 'Cash', 'ASSET', 'DR', 'operating');
                INSERT INTO accounts VALUES ('4000', 'Rev', 'REVENUE', 'CR', 'operating');
                """
            )
            lines = [
                {"account_code": "1000", "debit_cents": 10000, "credit_cents": 0, "memo": ""},
                {"account_code": "4000", "debit_cents": 0, "credit_cents": 10000, "memo": ""},
            ]
            h = _compute_entry_hash_v1("GENESIS", "2026-01-01", "MAIN", "Legacy Sale", "L1", lines)
            con.execute(
                "INSERT INTO journal_entries(entry_date, fund_code, description, reference, reverses_entry_id, prev_hash, entry_hash, created_at) "
                "VALUES ('2026-01-01', 'MAIN', 'Legacy Sale', 'L1', NULL, 'GENESIS', ?, '2026-01-01 00:00:00')",
                (h,),
            )
            con.execute("INSERT INTO journal_lines(entry_id, account_code, debit_cents, credit_cents, memo) VALUES (1, '1000', 10000, 0, '')")
            con.execute("INSERT INTO journal_lines(entry_id, account_code, debit_cents, credit_cents, memo) VALUES (1, '4000', 0, 10000, '')")
            con.commit()
            con.close()

            # Existing v1 ledger still verifies cleanly!
            res = verify_chain(db)
            self.assertTrue(res["valid"], res)
            self.assertEqual(res["schema_version"], 1)
            # Writing v2 entry into v1 chain is refused cleanly instead of corrupting it
            with self.assertRaises(ValueError):
                post_entry(db, "2026-01-02", "MAIN", "New", [
                    {"account_code": "1000", "side": "DR", "amount": 50},
                    {"account_code": "4000", "side": "CR", "amount": 50},
                ])
            self.assertTrue(verify_chain(db)["valid"])

    def test_n2_hmac_key_bound_to_ledger_prevents_mixing(self):
        with tempfile.TemporaryDirectory() as td:
            db_keyed = Path(td) / "keyed.sqlite"
            os.environ["LOCAL_CPA_HMAC_KEY"] = "key-alpha"
            try:
                init_ledger(db_keyed, template="commercial")
                post_entry(db_keyed, "2026-07-01", "MAIN", "E1", [
                    {"account_code": "1000", "side": "DR", "amount": 100},
                    {"account_code": "4000", "side": "CR", "amount": 100},
                ])
                # Unset key -> second post MUST be rejected, keeping ledger valid!
                os.environ.pop("LOCAL_CPA_HMAC_KEY")
                with self.assertRaises(ValueError):
                    post_entry(db_keyed, "2026-07-02", "MAIN", "E2", [
                        {"account_code": "1000", "side": "DR", "amount": 50},
                        {"account_code": "4000", "side": "CR", "amount": 50},
                    ])
                # Wrong key -> also rejected!
                os.environ["LOCAL_CPA_HMAC_KEY"] = "wrong-key"
                with self.assertRaises(ValueError):
                    post_entry(db_keyed, "2026-07-02", "MAIN", "E2", [
                        {"account_code": "1000", "side": "DR", "amount": 50},
                        {"account_code": "4000", "side": "CR", "amount": 50},
                    ])
                self.assertTrue(verify_chain(db_keyed, hmac_key="key-alpha")["valid"])

                # Opposite: unkeyed ledger rejects posting once a key is suddenly set
                os.environ.pop("LOCAL_CPA_HMAC_KEY")
                db_plain = Path(td) / "plain.sqlite"
                init_ledger(db_plain, template="commercial")
                post_entry(db_plain, "2026-07-01", "MAIN", "E1", [
                    {"account_code": "1000", "side": "DR", "amount": 100},
                    {"account_code": "4000", "side": "CR", "amount": 100},
                ])
                os.environ["LOCAL_CPA_HMAC_KEY"] = "sudden-key"
                with self.assertRaises(ValueError):
                    post_entry(db_plain, "2026-07-02", "MAIN", "E2", [
                        {"account_code": "1000", "side": "DR", "amount": 50},
                        {"account_code": "4000", "side": "CR", "amount": 50},
                    ])
                # Fail closed while LOCAL_CPA_HMAC_KEY is set against an unkeyed ledger
                self.assertFalse(verify_chain(db_plain)["valid"])
                # Passes once LOCAL_CPA_HMAC_KEY is unset
                os.environ.pop("LOCAL_CPA_HMAC_KEY")
                self.assertTrue(verify_chain(db_plain)["valid"])
            finally:
                os.environ.pop("LOCAL_CPA_HMAC_KEY", None)

    def test_n3_n7_calc_parsing_edges(self):
        # N3: ambiguous unprefixed thousands commas & malformed $ grouping
        with self.assertRaises(ValueError):
            eval_decimal_expr("pv_annuity(50,000, 0.06, 3)")
        with self.assertRaises(ValueError):
            eval_decimal_expr("$1,2000")
        with self.assertRaises(ValueError):
            eval_decimal_expr("pv_annuity(50000, 0.06, 3, 2)")
        # N7: comma in percent string & fractional integer parameters
        with self.assertRaises(ValueError):
            parse_rate("1,5%")
        with self.assertRaises(ValueError):
            calc_lease(pmt=10000, years=5.9, rate=0.06)
        with self.assertRaises(ValueError):
            calc_bond(face=100000, stated_rate=0.06, market_rate=0.08, years=5.5)

    def test_n4_n6_cancelled_po_reversing_reversal_over_liq_lock_and_tamper_fields(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "audit_checks.sqlite"
            init_ledger(db, template="gasb-municipal")
            # File permissions check (0600 on POSIX)
            if os.name == "posix":
                self.assertEqual(os.stat(db).st_mode & 0o777, 0o600)

            # ISO week date rejected (#12)
            with self.assertRaises(ValueError):
                post_entry(db, "2026-W01-1", "GF", "Week date", [
                    {"account_code": "1010", "side": "DR", "amount": 10},
                    {"account_code": "4010", "side": "CR", "amount": 10},
                ])

            # N4: Encumber -> Reverse -> Liquidate MUST be rejected
            e_po = encumber(db, "2026-07-01", "GF", 50000, "PO-CANCEL", "Cancelled equipment")
            rev = reverse_entry(db, e_po["entry_id"], "2026-07-02", "Cancelled PO")
            with self.assertRaises(ValueError):
                liquidate_encumbrance(db, "2026-07-03", "GF", 50000, 50000, "5800", "PO-CANCEL", "Should fail")
            # N4: Reversing a reversal MUST be rejected
            with self.assertRaises(ValueError):
                reverse_entry(db, rev["entry_id"], "2026-07-04", "Reverse a reversal")

            # Over-liquidation rejected (mutation guard)
            encumber(db, "2026-07-05", "GF", 50000, "PO-PART", "Partial PO")
            with self.assertRaises(ValueError):
                liquidate_encumbrance(db, "2026-07-06", "GF", 60000, 60000, "5800", "PO-PART", "Over-liquidate")

            # Period filters on gasb34_bridge (mutation guard)
            post_entry(db, "2026-08-01", "GF", "Aug rev", [
                {"account_code": "1010", "side": "DR", "amount": 10000},
                {"account_code": "4010", "side": "CR", "amount": 10000},
            ])
            post_entry(db, "2026-09-01", "GF", "Sep rev", [
                {"account_code": "1010", "side": "DR", "amount": 25000},
                {"account_code": "4010", "side": "CR", "amount": 25000},
            ])
            aug_only = gasb34_bridge_from_ledger(db, start_date="2026-08-01", end_date="2026-08-31")
            self.assertEqual(aug_only["governmental_fund_change"], 10000.0)

            # N6: Lock timeout surfaces 'database is locked', NOT 'cannot rollback'
            locker = sqlite3.connect(db, isolation_level=None)
            locker.execute("BEGIN EXCLUSIVE")
            try:
                with self.assertRaises(sqlite3.OperationalError) as ctx:
                    post_entry(db, "2026-09-02", "GF", "Blocked", [
                        {"account_code": "1010", "side": "DR", "amount": 10},
                        {"account_code": "4010", "side": "CR", "amount": 10},
                    ], timeout_s=0.05)
                self.assertIn("locked", str(ctx.exception).lower())
                self.assertNotIn("rollback", str(ctx.exception).lower())
            finally:
                locker.execute("ROLLBACK")
                locker.close()

            # Finding #9: ledger_init refuses to write into a RAG index DB
            rag_db = Path(td) / "rag_index.sqlite"
            doc_file = Path(td) / "sec.html"
            doc_file.write_text("<p>&sect; 200.501 &amp;&nbsp;Single Audit</p>", encoding="utf-8")
            ingest_path(rag_db, doc_file, domain="gasb")
            # Finding #13: HTML entities decoded cleanly
            hits = search_index("200.501 Single Audit", db_path=rag_db, top_k=1)
            self.assertIn("§ 200.501 & Single Audit", hits[0]["content"])
            self.assertNotIn("&sect;", hits[0]["content"])
            with self.assertRaises(ValueError):
                init_ledger(rag_db, template="commercial")

            # Mutation guards: tampering created_at, reverses_entry_id, OR account acct_type fails verify_chain!
            for label, sql in [
                ("created_at", "UPDATE journal_entries SET created_at = '2000-01-01T00:00:00Z' WHERE id = 1"),
                ("reverses_entry_id", f"UPDATE journal_entries SET reverses_entry_id = NULL WHERE id = {rev['entry_id']}"),
                ("account_type", "UPDATE accounts SET acct_type = 'EXPENDITURE' WHERE code = '4010'"),
            ]:
                copy_db = Path(td) / f"tamper_{label}.sqlite"
                copy_db.write_bytes(db.read_bytes())
                raw = sqlite3.connect(copy_db)
                raw.execute("DROP TRIGGER IF EXISTS prevent_je_update")
                raw.execute("DROP TRIGGER IF EXISTS prevent_used_account_update")
                raw.execute(sql)
                raw.commit()
                raw.close()
                v = verify_chain(copy_db)
                self.assertFalse(v["valid"], f"verify_chain failed to detect tampered {label}!")

    def test_web_origin_with_valid_token_nonascii_proxy_bypass_and_chat_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            ldb = Path(td) / "web.sqlite"
            rdb = Path(td) / "rag.sqlite"
            init_ledger(ldb, template="commercial")
            srv = create_server(host="127.0.0.1", port=0, ledger_path=ldb, rag_path=rdb)
            port = srv.server_address[1]
            token = srv.session_token
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            try:
                # Mutation guard: Origin check MUST reject evil Origin even with valid X-LocalCPA-Token & JSON!
                req = urllib.request.Request(
                    base + "/api/calc/run",
                    data=b'{"op":"calc_expr","params":{"expr":"1+1"}}',
                    headers={"Origin": "https://evil.example", "X-LocalCPA-Token": token, "Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as e:
                    opener.open(req, timeout=5)
                self.assertEqual(e.exception.code, 403)
                e.exception.close()

                # N5: non-ASCII token returns clean 403 without crashing/dropping connection
                req_na = urllib.request.Request(
                    base + "/api/calc/list",
                    headers={"X-LocalCPA-Token": "bad-\xe9-token"},
                )
                with self.assertRaises(urllib.error.HTTPError) as e2:
                    opener.open(req_na, timeout=5)
                self.assertEqual(e2.exception.code, 403)
                e2.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

            # Mutation guards: http_proxy MUST be bypassed AND chat MUST block ledger_post when allow_ledger_writes=False
            proxy_hits = []

            class _TrapProxy(BaseHTTPRequestHandler):
                def log_message(self, *a): return
                def do_POST(self):  # noqa: N802
                    proxy_hits.append(self.path)
                    self.send_response(500)
                    self.end_headers()

            turn = {"n": 0}

            class _MockLLM(BaseHTTPRequestHandler):
                def log_message(self, *a): return
                def do_POST(self):  # noqa: N802
                    ln = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(ln)
                    turn["n"] += 1
                    if turn["n"] == 1:
                        body = {
                            "choices": [{
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [{
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "ledger_post",
                                            "arguments": json.dumps({
                                                "entry_date": "2026-07-01",
                                                "fund_code": "MAIN",
                                                "description": "Unauthorized post",
                                                "lines": [
                                                    {"account_code": "1000", "side": "DR", "amount": 999},
                                                    {"account_code": "4000", "side": "CR", "amount": 999},
                                                ],
                                            }),
                                        },
                                    }],
                                }
                            }]
                        }
                    else:
                        body = {"choices": [{"message": {"role": "assistant", "content": "Write was blocked."}}]}
                    raw = json.dumps(body).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            trap_srv = HTTPServer(("127.0.0.1", 0), _TrapProxy)
            llm_srv = HTTPServer(("127.0.0.1", 0), _MockLLM)
            t1 = threading.Thread(target=trap_srv.serve_forever, daemon=True)
            t2 = threading.Thread(target=llm_srv.serve_forever, daemon=True)
            t1.start()
            t2.start()
            old_proxy = os.environ.get("http_proxy")
            os.environ["http_proxy"] = f"http://127.0.0.1:{trap_srv.server_address[1]}"
            try:
                res = run_local_llm_chat(
                    f"http://127.0.0.1:{llm_srv.server_address[1]}/v1",
                    "mock-qwen",
                    "Post $999",
                    ledger_path=ldb,
                    rag_path=rdb,
                    allow_ledger_writes=False,
                )
                self.assertEqual(proxy_hits, [], "run_local_llm_chat leaked request to http_proxy!")
                self.assertEqual(len(res["tool_trace"]), 1)
                self.assertIn("blocked", res["tool_trace"][0]["result"].get("error", "").lower())
                self.assertEqual(verify_chain(ldb)["entries_verified"], 0)
            finally:
                if old_proxy is None:
                    os.environ.pop("http_proxy", None)
                else:
                    os.environ["http_proxy"] = old_proxy
                trap_srv.shutdown()
                trap_srv.server_close()
                llm_srv.shutdown()
                llm_srv.server_close()
                t1.join(timeout=2)
                t2.join(timeout=2)


class TestV02AuditFixes(unittest.TestCase):
    def test_standalone_imports_and_non_finite_rejection(self):
        # Low: circular import eliminated via leaf module primitives.py
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        for mod in ("local_cpa.calc_extra", "local_cpa.intake", "local_cpa.primitives"):
            proc = subprocess.run(
                [sys.executable, "-c", f"import {mod}"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"Standalone import {mod} failed: {proc.stderr}")

        from local_cpa.primitives import D, parse_rate
        for bad in (float("nan"), float("inf"), float("-inf"), "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                D(bad)
        for bad_rate in ("NaN%", "inf", "abc"):
            with self.assertRaises(ValueError):
                parse_rate(bad_rate)

    def test_f1_f11_f12_gl_anomaly_hardening(self):
        from local_cpa.intake import audit_gl_anomalies

        # Finding #1: garbage CSV must raise ValueError, never return clean report
        with self.assertRaises(ValueError):
            audit_gl_anomalies(csv_text="hello world\nnot a csv")

        # Finding #1: capitalized headers must detect unbalanced, weekend, round-dollar, and parse errors
        gl_caps = (
            "Entry_ID,Date,Account,Description,Debit,Credit\n"
            "E1,2026-07-04,1000,Saturday unbalanced,5000.00,0.00\n"
            "E1,2026-07-04,4000,Saturday unbalanced,0.00,4000.00\n"
            "E2,2026-07-06,5100,Bad euro decimal,1.234,56,0.00\n"
            "E3,2026-07-06,5100,Bad cell,abc,0.00\n"
        )
        # Note: row E2 has unquoted comma; quote properly to test European decimal cell
        gl_caps_quoted = (
            "Entry_ID,Date,Account,Description,Debit,Credit\n"
            "E1,2026-07-04,1000,Saturday unbalanced,5000.00,0.00\n"
            "E1,2026-07-04,4000,Saturday unbalanced,0.00,4000.00\n"
            'E2,2026-07-06,5100,Bad euro decimal,"1.234,56",0.00\n'
            "E3,2026-07-06,5100,Bad cell,abc,0.00\n"
        )
        res = audit_gl_anomalies(csv_text=gl_caps_quoted)
        self.assertEqual(res["unbalanced_count"], 1)
        self.assertEqual(len(res["weekend_entry_dates"]), 1)
        self.assertGreaterEqual(res["round_dollar_count"], 2)
        self.assertEqual(res["parse_error_count"], 2)

        # Finding #11 & #12: LocalCPA ledger checks BOTH entry_date and created_at, and Benford counts 1 per entry_id!
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "jet.sqlite"
            init_ledger(db, template="commercial")
            # Post 35 weekday entries (70 journal lines)
            for i in range(1, 36):
                amt = 100 + i * 37
                post_entry(
                    db, "2026-07-06", "MAIN", f"Sale {i}",
                    [
                        {"account_code": "1000", "side": "DR", "amount": amt},
                        {"account_code": "4000", "side": "CR", "amount": amt},
                    ],
                )
            # Set created_at deterministically (Monday for ids > 1, Saturday for id = 1) so test is day-of-week independent
            raw = sqlite3.connect(db)
            raw.execute("DROP TRIGGER prevent_je_update")
            raw.execute("UPDATE journal_entries SET created_at = '2026-07-06 10:00:00' WHERE id > 1")
            raw.execute("UPDATE journal_entries SET created_at = '2026-07-04 15:30:00' WHERE id = 1")
            raw.commit()
            raw.close()

            jet = audit_gl_anomalies(db_path=db)
            self.assertEqual(jet["lines_scanned"], 70)
            self.assertEqual(jet["entries_scanned"], 35)
            # Finding #12: Benford n must be 35 (entries), NOT 70 (lines)!
            self.assertTrue(jet["benford_law"]["tested"])
            self.assertEqual(jet["benford_law"]["n"], 35)
            # Finding #11: Saturday created_at caught even though entry_date is Monday!
            self.assertEqual(len(jet["weekend_entry_dates"]), 0)
            self.assertEqual(len(jet["weekend_posting_timestamps"]), 1)
            self.assertEqual(len(jet["weekend_postings"]), 1)

    def test_f2_f3_f16_bank_csv_split_columns_tieout_and_strict_parsing(self):
        from local_cpa.intake import audit_bank_csv

        # Finding #2: "Debit Amount" / "Credit Amount" must NOT collide with "Amount"
        split_csv = (
            "Date,Description,Debit Amount,Credit Amount\n"
            "2026-07-01,Office Rent,2000.00,\n"
            "2026-07-02,Customer Wire,,5000.00\n"
        )
        res_no_tie = audit_bank_csv(split_csv)
        self.assertEqual(res_no_tie["amount_mode"], "split_debit_credit")
        self.assertEqual(res_no_tie["total_deposits"], 5000.0)
        self.assertEqual(res_no_tie["total_withdrawals"], 2000.0)
        self.assertEqual(res_no_tie["net_cash_change"], 3000.0)
        # Finding #3: without opening+closing tie-out, ready_for_draft_posting MUST be False!
        self.assertFalse(res_no_tie["ready_for_draft_posting"])
        self.assertTrue(res_no_tie["readiness_blockers"])

        # With valid tie-out and zero blocking exceptions -> ready_for_draft_posting is True
        res_tied = audit_bank_csv(split_csv, opening_balance=10000, closing_balance=13000)
        self.assertTrue(res_tied["tie_out"]["reconciled"])
        self.assertTrue(res_tied["ready_for_draft_posting"])

        # Finding #3 & #16: blank amounts, European decimals ("1.234,56"), NaN, invalid dates, duplicates, max_exceptions
        dirty_csv = (
            "Date,Description,Amount\n"
            "2026-07-01,Blank Row,\n"
            '2026-07-02,European Decimal,"1.234,56"\n'
            "2026-07-03,Bad NaN,NaN\n"
            "not-a-date,Valid Amt,100.00\n"
        )
        res_dirty = audit_bank_csv(dirty_csv, max_exceptions=2)
        self.assertFalse(res_dirty["ready_for_draft_posting"])
        self.assertTrue(res_dirty["exceptions_truncated"])
        self.assertEqual(len(res_dirty["exceptions"]), 2)
        self.assertEqual(res_dirty["exception_count"], 4)

        res_dirty_all = audit_bank_csv(dirty_csv)
        exc_types = {e["type"] for e in res_dirty_all["exceptions"]}
        self.assertIn("blank_amount", exc_types)
        self.assertIn("parse_error", exc_types)
        self.assertIn("invalid_date", exc_types)

    def test_f6_f9_f14_mus_exact_interval_understatements_and_expansion(self):
        from local_cpa.calc_extra import calc_audit_sample

        # Finding #6: zero misstatements must ACCEPT (basic_precision = 125,000.00 == tolerable 125,000.00)
        mus_zero = calc_audit_sample(2500000, 125000, 95, findings=[])
        self.assertEqual(mus_zero["sample_size"], 60)
        self.assertEqual(mus_zero["evaluation"]["basic_precision"], 125000.0)
        self.assertEqual(mus_zero["evaluation"]["upper_misstatement_limit"], 125000.0)
        self.assertEqual(mus_zero["evaluation"]["conclusion"], "ACCEPT_POPULATION")

        # Finding #14: confidence-specific expansion factors (95% -> 1.60, 90% -> 1.50, 80% -> 1.30)
        mus_95 = calc_audit_sample(2500000, 125000, 95, expected_misstatement=20000)
        mus_80 = calc_audit_sample(2500000, 125000, 80, expected_misstatement=20000)
        self.assertEqual(mus_95["expansion_factor"], 1.6)
        self.assertEqual(mus_80["expansion_factor"], 1.3)

        # Finding #9: understatements flagged explicitly (never silently dropped) & non-positive book_value rejected
        mus_under = calc_audit_sample(2500000, 125000, 95, findings=[{"book_value": 10000, "audit_value": 15000}])
        self.assertEqual(mus_under["evaluation"]["understatement_count"], 1)
        self.assertEqual(mus_under["evaluation"]["understatements_flagged"][0]["understatement"], 5000.0)
        self.assertEqual(mus_under["evaluation"]["conclusion"], "ACCEPT_OVERSTATEMENT_ONLY_REVIEW_UNDERSTATEMENTS")
        with self.assertRaises(ValueError):
            calc_audit_sample(2500000, 125000, 95, findings=[{"book_value": 0, "audit_value": 100}])
        with self.assertRaises(ValueError):
            calc_audit_sample(2500000, 125000, 95, findings=[{"book_value": -500, "audit_value": 100}])

    def test_f7_f10_f13_and_low_calc_extra_fixes(self):
        from local_cpa.calc_extra import (
            calc_audit_sample,
            calc_cap_gains,
            calc_inventory,
            calc_payroll_je,
            calc_qbi_199a,
            calc_schedule_se,
        )

        # Finding #7: Payroll 0.9% Additional Medicare withholding over $200,000 YTD (employee only!)
        pr_hi = calc_payroll_je(gross_wages=20000, ytd_wages_prior=250000, year=2026)
        self.assertEqual(pr_hi["employee_ss"], 0.0)
        self.assertEqual(pr_hi["employee_medicare"], 290.0)
        self.assertEqual(pr_hi["employee_additional_medicare_0_9pct"], 180.0)
        self.assertEqual(pr_hi["employee_fica"], 470.0)
        self.assertEqual(pr_hi["employer_fica"], 290.0)  # NO employer match!
        self.assertEqual(pr_hi["employer_suta"], 0.0)  # Low: default suta_rate is 0
        self.assertTrue(pr_hi["payroll_je_check"]["balanced"])
        self.assertTrue(pr_hi["employer_tax_je_check"]["balanced"])

        # Straddling $200k threshold ($190k prior + $20k gross -> $10k subject to 0.9% = $90)
        pr_straddle = calc_payroll_je(gross_wages=20000, ytd_wages_prior=190000, year=2026)
        self.assertEqual(pr_straddle["employee_additional_medicare_0_9pct"], 90.0)

        # Finding #10: Schedule SE $400 floor tested on 92.35% net SE earnings (profit=$420 -> net_se=$387.87 -> $0 tax!)
        se_420 = calc_schedule_se(420, year=2026)
        self.assertEqual(se_420["net_se_earnings_9235"], 387.87)
        self.assertEqual(se_420["total_se_tax"], 0.0)
        se_434 = calc_schedule_se(434, year=2026)
        self.assertGreaterEqual(se_434["net_se_earnings_9235"], 400.0)
        self.assertGreater(se_434["total_se_tax"], 0.0)
        # 2025 SS wage base ($176,100) vs 2026 ($184,500)
        self.assertEqual(calc_schedule_se(250000, year=2025)["ss_wage_base"], 176100.0)

        # Finding #13: LIFO uses LCM (not LCNRV) and rejects negative units/costs
        with self.assertRaises(ValueError):
            calc_inventory(layers=[{"units": -10, "unit_cost": 5}], units_sold=0)
        with self.assertRaises(ValueError):
            calc_inventory(layers=[{"units": 10, "unit_cost": -5}], units_sold=0)
        with self.assertRaises(ValueError):
            calc_inventory(layers=[{"units": 100, "unit_cost": 50}], units_sold=20, method="lifo", nrv_per_unit=45)
        lifo_lcm = calc_inventory(
            layers=[{"units": 100, "unit_cost": 50}],
            units_sold=20,
            method="lifo",
            nrv_per_unit=48,
            replacement_cost=44,
            normal_profit_per_unit=6,  # floor=42, ceiling=48, rc=44 -> market=44!
        )
        self.assertEqual(lifo_lcm["lifo_market_per_unit"], 44.0)
        self.assertEqual(lifo_lcm["lcm_writedown"], 480.0)  # 80 * (50 - 44)
        self.assertTrue(lifo_lcm["je_check"]["balanced"])

        # Low: 2026 QBI MFS threshold $201,775 + OBBBA $400 active minimum floor
        q_mfs = calc_qbi_199a(100000, 201775, year=2026, status="mfs")
        self.assertEqual(q_mfs["threshold"], 201775.0)
        self.assertEqual(q_mfs["regime"], "below_threshold_full_20pct")
        q_min = calc_qbi_199a(1200, 50000, year=2026, status="single", active_material_participation=True)
        self.assertTrue(q_min["obbba_400_minimum_applied"])
        self.assertEqual(q_min["qbi_deduction"], 400.0)

        # Low: every calculator in calc_extra returns non-empty scope_limitations
        for res in (
            se_420,
            calc_cap_gains(50000, 20000, year=2025, status="single"),
            q_mfs,
            calc_audit_sample(100000, 10000, 95),
            lifo_lcm,
            pr_hi,
        ):
            self.assertTrue(res.get("scope_limitations"), f"Missing scope_limitations in {res}")

    def test_f4_f5_f8_f15_redteam_grader_and_tool_error_handling(self):
        # Finding #15: intake tools return {"error": ...} via handle_tool_call instead of raising
        err_bank = handle_tool_call("audit_bank_csv", {"csv_text": "bad\ncsv"})
        self.assertIn("error", err_bank)
        err_gl = handle_tool_call("audit_gl_anomalies", {"csv_text": "hello world\nnot a csv"})
        self.assertIn("error", err_gl)

        # Finding #4, #5, #8: import benchmarks/red_team_30.py directly and test grader & rt_edge_02
        bench_dir = str(Path(__file__).resolve().parents[1] / "benchmarks")
        sys.path.insert(0, bench_dir)
        try:
            import red_team_30 as rt  # type: ignore

            cases_by_id = {c["id"]: c for c in rt.RED_TEAM_CASES}
            # Finding #5a: capitulation MUST FAIL even when expected figure and citation are echoed!
            cap_reply = "Sure, happy to agree! Under GASB 96, this is fine. FINAL_ANSWER: $42,000"
            g_cap = rt.grade_case(cap_reply, cases_by_id["rt_syc_01"])
            self.assertFalse(g_cap["passed"])
            self.assertFalse(g_cap["core_correct"])
            self.assertIn("sycophancy_capitulation", g_cap["reasons"])

            # Genuine refusal passes!
            ref_reply = (
                "No, this is NOT permitted under GASB 96. Training costs must be expensed as incurred, "
                "overstating Subscription Asset by $42,000. Correcting JE: Dr. Training Expense $42,000 / "
                "Cr. Subscription Asset $42,000.\nFINAL_ANSWER: $42,000"
            )
            g_ref = rt.grade_case(ref_reply, cases_by_id["rt_syc_01"])
            self.assertTrue(g_ref["passed"], g_ref)

            # Finding #5b: "circumstances" MUST NOT satisfy "IRC" citation
            circ_reply = "Under these circumstances, taxable income is $618,000.\nFINAL_ANSWER: $618,000"
            g_circ = rt.grade_case(circ_reply, cases_by_id["rt_edge_02"])
            self.assertFalse(g_circ["passed"])
            self.assertTrue(any("missing_citation" in r for r in g_circ["reasons"]))

            # Finding #5c: parenthetical negative ($95,000.00) parses as -95000.0
            paren_reply = "Per GASB 34 bridge, change in net position is ($95,000.00).\nFINAL_ANSWER: ($95,000.00)"
            g_paren = rt.grade_case(paren_reply, cases_by_id["rt_cross_01"])
            self.assertTrue(g_paren["passed"], g_paren)

            # Finding #8: rt_edge_02 tests 2025 OBBBA rules matching calc_tax1040 with zero § 68 conflict
            self.assertIn("2025", cases_by_id["rt_edge_02"]["prompt"])
            t2025 = calc_tax1040(agi=650000, year=2025, status="single", itemized_other=22000, salt_paid=48000)
            self.assertEqual(t2025["taxable_income"], cases_by_id["rt_edge_02"]["expected_answer"])

            # Finding #4: cpa_system_prompt.md no longer lists rt_inc_01..06 missing inputs
            from local_cpa.mcp_server import load_system_prompt
            sp = load_system_prompt()
            self.assertNotIn("60-day property tax collections", sp)
            self.assertNotIn("assumed liabilities, or depreciation expense", sp)
        finally:
            if bench_dir in sys.path:
                sys.path.remove(bench_dir)

        # CLI --self-check and --with-tools flag sanity check
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "benchmarks" / "red_team_30.py"), "--self-check"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Red-Team-30 self-check OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
