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

    def test_check_je_and_17_tools(self):
        bad = check_journal_entry([
            {"side": "DR", "account": "Allowance for Credit Losses", "amount": 5000},
            {"side": "CR", "account": "Credit Loss Expense", "amount": 4000},
        ])
        self.assertFalse(bad["balanced"])
        self.assertGreaterEqual(len(bad["warnings"]), 2)
        self.assertEqual(len(TOOL_DEFINITIONS), 17)
        self.assertEqual(dispatch_calc("calc_expr", {"expr": "2 + 2"})["rounded_2"], 4.0)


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
        self.assertEqual(len(lines[4]["result"]["tools"]), 30)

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


if __name__ == "__main__":
    unittest.main()
