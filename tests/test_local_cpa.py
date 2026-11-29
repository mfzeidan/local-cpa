"""Comprehensive unit & integration test suite for LocalCPA."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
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
    post_budget,
    post_entry,
    reverse_entry,
    trial_balance,
    verify_chain,
)
from local_cpa.mcp_server import MCP_TOOLS, handle_tool_call
from local_cpa.rag import ingest_path, rag_stats, search_index


class TestCalculators(unittest.TestCase):
    def test_eval_decimal_expr_commas_and_pv(self):
        r1 = eval_decimal_expr("pv_annuity(50,000, 0.06, 3)")
        self.assertAlmostEqual(r1["rounded_2"], 133650.60, places=2)
        with self.assertRaises(ValueError):
            eval_decimal_expr("__import__('os').system('echo nope')")

    def test_lease_annuity_due_and_schedule(self):
        res = calc_lease(pmt=100000, years=5, rate=0.06, due=True, idc=5000, incentive=2000, std="GASB 87", schedule=True)
        self.assertEqual(res["pv_periods_in_liability"], 4)
        self.assertTrue(res["je_check"]["balanced"])
        self.assertEqual(len(res["amortization_schedule"]), 4)
        self.assertEqual(res["amortization_schedule"][-1]["end_liability"], 0.0)

    def test_sbita_stage_discrimination(self):
        res = calc_sbita(pmt=60000, years=4, rate=5.0, prelim=12000, impl=25000, training=8000)
        self.assertEqual(res["capitalized_impl_costs"], 25000.0)
        self.assertEqual(res["expensed_prelim_and_training"], 20000.0)
        self.assertTrue(res["je_check"]["balanced"])

    def test_bond_premium_and_discount(self):
        disc = calc_bond(face=1000000, stated_rate=6.0, market_rate=8.0, years=5, freq=2, period=1)
        self.assertEqual(disc["discount_or_premium"], "discount")
        self.assertTrue(disc["je_check"]["balanced"])
        prem = calc_bond(face=1000000, stated_rate=8.0, market_rate=6.0, years=5, freq=2, period=1)
        self.assertEqual(prem["discount_or_premium"], "premium")
        self.assertTrue(prem["je_check"]["balanced"])

    def test_macrs_hy_and_q4_mq(self):
        hy = calc_macrs(cost=200000, recovery_years=5, year=1, convention="HY")
        self.assertEqual(hy["depreciation"], 40000.0)
        mq = calc_macrs(cost=200000, recovery_years=5, year=1, convention="MQ", quarter=4)
        self.assertEqual(mq["depreciation"], 10000.0)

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
        exp = calc_cecl(buckets=[{"amount": 100000, "rate": 2.0}, {"amount": 20000, "rate": 10.0}], unadj_bal=1500, unadj_side="credit")
        self.assertEqual(exp["required_ending_allowance"], 4000.0)
        self.assertEqual(exp["credit_loss_expense_adjustment"], 2500.0)
        self.assertTrue(exp["je_check"]["balanced"])
        rec = calc_cecl(buckets=[{"amount": 100000, "rate": 0.01}], unadj_bal=5500, unadj_side="credit")
        self.assertEqual(rec["credit_loss_expense_adjustment"], -4500.0)
        self.assertTrue(rec["je_check"]["balanced"])

    def test_tax1040_2026_obbba_salt_phaseout(self):
        # High-AGI taxpayer hits $10,000 SALT floor under 2026 OBBBA rules
        res = calc_tax1040(agi=700000, year=2026, status="mfj", itemized_other=25000, salt_paid=45000)
        self.assertEqual(res["salt_allowed"], 10000.0)
        self.assertEqual(res["deduction_type"], "itemized")
        self.assertEqual(res["deduction_used"], 35000.0)

    def test_asc805_ppa_expenses_legal_fees(self):
        res = calc_asc805_ppa(purchase_price=5000000, fair_value_assets=4800000, assumed_liabilities=900000, acquisition_fees=150000)
        self.assertEqual(res["net_identifiable_assets"], 3900000.0)
        self.assertEqual(res["goodwill"], 1100000.0)
        self.assertEqual(res["acquisition_fees_expensed"], 150000.0)
        self.assertTrue(res["je_check"]["balanced"])

    def test_asc740_tax_provision(self):
        # Pretax 500k - 20k muni + 30k fines - 40k excess tax depr + 10k warranty = 480k taxable
        res = calc_asc740_tax(pretax_book_income=500000, statutory_rate=0.21, perm_favorable=20000, perm_unfavorable=30000, temp_taxable=40000, temp_deductible=10000)
        self.assertEqual(res["taxable_income"], 480000.0)
        self.assertEqual(res["current_tax_expense"], 100800.0)
        self.assertEqual(res["dtl_increase"], 8400.0)
        self.assertEqual(res["dta_increase"], 2100.0)
        self.assertEqual(res["deferred_tax_expense"], 6300.0)
        self.assertEqual(res["total_tax_expense"], 107100.0)
        self.assertTrue(res["je_check"]["balanced"])

    def test_single_audit_2024_thresholds(self):
        exempt = calc_single_audit(total_federal_awards=920000)
        self.assertFalse(exempt["single_audit_required"])
        req = calc_single_audit(
            total_federal_awards=30000000,
            low_risk_auditee=True,
            programs=[
                {"aln": "20.205", "name": "Highway Planning", "expenditures": 1200000},
                {"aln": "14.218", "name": "CDBG", "expenditures": 400000},
                {"aln": "97.036", "name": "FEMA Small", "expenditures": 100000},
            ],
        )
        self.assertTrue(req["single_audit_required"])
        self.assertEqual(req["type_a_threshold"], 1000000.0)
        self.assertEqual(req["type_b_assessment_floor"], 250000.0)
        self.assertEqual(req["minimum_coverage_pct"], "20%")
        self.assertEqual(req["programs"][0]["classification"], "Type A")
        self.assertEqual(req["programs"][1]["classification"], "Type B (Risk Assessment Required)")
        self.assertEqual(req["programs"][2]["classification"], "Type B (Small - Exempt from Risk Assessment)")

    def test_depreciation_and_asc606_ssp(self):
        ddb = calc_depreciation(cost=100000, salvage=10000, useful_life=5, method="ddb", year=1)
        self.assertEqual(ddb["depreciation"], 40000.0)
        self.assertEqual(ddb["schedule"][-1]["ending_nbv"], 10000.0)

        rev = calc_asc606_ssp(
            transaction_price=90000,
            obligations=[
                {"name": "Software License", "ssp": 60000, "pct_complete": 100},
                {"name": "12-Month Support", "ssp": 40000, "pct_complete": 25},
            ],
        )
        self.assertEqual(rev["recognized_revenue"], 63000.0)
        self.assertEqual(rev["deferred_revenue"], 27000.0)
        self.assertTrue(rev["je_check"]["balanced"])

    def test_check_je_catches_unbalanced_and_normal_balance_warning(self):
        bad = check_journal_entry([
            {"side": "DR", "account": "Allowance for Credit Losses", "amount": 5000},
            {"side": "CR", "account": "Credit Loss Expense", "amount": 4000},
        ])
        self.assertFalse(bad["balanced"])
        self.assertGreaterEqual(len(bad["warnings"]), 2)

    def test_all_17_calc_tools_dispatch(self):
        self.assertEqual(len(TOOL_DEFINITIONS), 17)
        self.assertEqual(dispatch_calc("calc_expr", {"expr": "2 + 2"})["rounded_2"], 4.0)


class TestImmutableLedgerAndGASB(unittest.TestCase):
    def test_nocrud_immutability_encumbrances_gasb34_and_exports(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "town.sqlite"
            init_res = init_ledger(db, template="gasb-municipal")
            self.assertEqual(init_res["funds"], 5)

            # 1. Adopt GASB budget
            bud = post_budget(db, "2026-07-01", "GF", estimated_revenues=5000000, appropriations=4800000)
            self.assertEqual(bud["planned_budgetary_balance_change"], 200000.0)

            # 2. Encumber a PO and liquidate at lower actual invoice
            encumber(db, "2026-07-15", "GF", amount=120000, po_number="PO-2026-01", description="Dump Truck")
            bva_mid = budget_vs_actual(db, "GF")
            self.assertEqual(bva_mid["outstanding_encumbrances"], 120000.0)
            self.assertEqual(bva_mid["available_unencumbered_balance"], 4680000.0)

            liq = liquidate_encumbrance(
                db, "2026-08-01", "GF",
                encumbered_amount=120000, actual_amount=115000,
                expenditure_account="5800", po_number="PO-2026-01", description="Dump Truck Delivered",
            )
            self.assertEqual(liq["budget_variance_favorable"], 5000.0)

            bva_end = budget_vs_actual(db, "GF")
            self.assertEqual(bva_end["outstanding_encumbrances"], 0.0)
            self.assertEqual(bva_end["actual_expenditures"], 115000.0)
            self.assertEqual(bva_end["available_unencumbered_balance"], 4685000.0)

            # 3. Post tax revenue & verify GASB 34 bridge
            e_tax = post_entry(
                db, "2026-08-15", "GF", "Property tax collection",
                [{"account_code": "1010", "side": "DR", "amount": 500000}, {"account_code": "4010", "side": "CR", "amount": 500000}],
                reference="TAX-01",
            )
            bridge = gasb34_bridge_from_ledger(db, depreciation=30000)
            # Fund change = 500,000 - 115,000 = 385,000; + 115,000 cap outlay - 30,000 depr = 470,000
            self.assertEqual(bridge["governmental_fund_change"], 385000.0)
            self.assertEqual(bridge["gw_change_in_net_position"], 470000.0)

            # 4. Reject unbalanced entry & enforce NoCRUD SQLite triggers
            with self.assertRaises(ValueError):
                post_entry(db, "2026-08-20", "GF", "Bad JE", [
                    {"account_code": "1010", "side": "DR", "amount": 100},
                    {"account_code": "4010", "side": "CR", "amount": 90},
                ])

            con = sqlite3.connect(db)
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("DELETE FROM journal_entries WHERE id = ?", (e_tax["entry_id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE journal_lines SET debit_cents = 1 WHERE id = 1")
            con.close()

            # 5. Reversing entry + hash chain + exports
            reverse_entry(db, e_tax["entry_id"], "2026-08-21", reason="Duplicate posting")
            chain = verify_chain(db)
            self.assertTrue(chain["valid"])
            self.assertEqual(chain["entries_verified"], 6)

            tb = trial_balance(db, fund_code="GF")
            self.assertTrue(tb["balanced"])

            bc = export_beancount(db, fund_code="GF")
            self.assertIn('option "operating_currency" "USD"', bc)
            self.assertIn("entry_hash:", bc)

            csv_txt = export_csv(db, fund_code="GF")
            self.assertIn("entry_id,entry_date,fund_code", csv_txt)

            md_txt = export_trial_balance_md(db, fund_code="GF")
            self.assertIn("BALANCED", md_txt)
            self.assertIn("VERIFIED", md_txt)


class TestHybridRAGAndMCP(unittest.TestCase):
    def test_hybrid_rag_ingest_and_search(self):
        with tempfile.TemporaryDirectory() as td:
            doc_file = Path(td) / "gasb96_notes.md"
            doc_file.write_text(
                "# GASB 96 SBITA Stage Costs\n\n"
                "Under GASB 96, initial implementation stage outlays are capitalized into the Subscription Asset. "
                "Preliminary project stage evaluation costs and staff training outlays must be expensed as incurred.\n\n"
                "# OMB 2 CFR 200.501 Single Audit\n\n"
                "For fiscal years beginning on or after October 1, 2024, the Single Audit threshold under 2 CFR 200.501 is $1,000,000.\n",
                encoding="utf-8",
            )
            rag_db = Path(td) / "rag.sqlite"
            res = ingest_path(rag_db, doc_file, domain="gasb")
            self.assertEqual(res["added"], 1)
            self.assertGreaterEqual(res["chunks"], 1)

            hits = search_index("GASB 96 staff training capitalization", db_path=rag_db, top_k=3, domain="gasb")
            self.assertGreaterEqual(len(hits), 1)
            self.assertIn("GASB 96", hits[0]["citations"])

            st = rag_stats(rag_db)
            self.assertEqual(st["documents"], 1)

    def test_mcp_stdio_roundtrip(self):
        self.assertEqual(len(MCP_TOOLS), 30)
        # Live stdio JSON-RPC test against `python -m local_cpa.mcp_server`
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "prompts/list", "params": {}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "calc_single_audit", "arguments": {"total_federal_awards": 30000000, "low_risk_auditee": True}}},
        ]
        proc = subprocess.run(
            [sys.executable, "-m", "local_cpa.mcp_server"],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            text=True,
            capture_output=True,
            check=True,
        )
        out_lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines()]
        self.assertEqual(len(out_lines), 4)
        self.assertEqual(out_lines[0]["result"]["serverInfo"]["name"], "local-cpa")
        self.assertEqual(len(out_lines[1]["result"]["tools"]), 30)
        self.assertEqual(out_lines[2]["result"]["prompts"][0]["name"], "cpa_workbench_prompt")
        payload = json.loads(out_lines[3]["result"]["content"][0]["text"])
        self.assertTrue(payload["single_audit_required"])
        self.assertEqual(payload["type_a_threshold"], 1000000.0)


class TestSetupAndWebServer(unittest.TestCase):
    def test_doctor_and_setup_dry_run(self):
        from local_cpa.setup_wizard import configure_mcp_client, run_doctor

        doc = run_doctor(probe_llms=False)
        self.assertIn("version", doc)
        self.assertIn("mcp_command", doc)

        pr = configure_mcp_client("print")
        self.assertIn("local-cpa", pr["snippet"]["mcpServers"])

        dry = configure_mcp_client("claude", dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertNotIn("written", dry)

    def test_web_server_roundtrip_and_loopback_privacy_guard(self):
        import threading
        import urllib.error
        import urllib.request
        from local_cpa.web import create_server, run_local_llm_chat

        # Privacy guard must strictly reject any non-loopback endpoint (zero cloud egress / zero SSRF)
        with self.assertRaises(ValueError):
            run_local_llm_chat("https://api.openai.com/v1", "gpt-4o", "hello")
        with self.assertRaises(ValueError):
            run_local_llm_chat("http://192.168.1.50:18080/v1", "qwen", "hello")

        with tempfile.TemporaryDirectory() as td:
            ldb = Path(td) / "web_ledger.sqlite"
            rdb = Path(td) / "web_rag.sqlite"
            srv = create_server(host="127.0.0.1", port=0, ledger_path=ldb, rag_path=rdb)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # HTML landing page
                with urllib.request.urlopen(base + "/", timeout=5) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("LocalCPA", html)
                    self.assertIn("ZERO CLOUD EGRESS", html)

                # Health check
                with urllib.request.urlopen(base + "/api/health", timeout=5) as r:
                    h = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(h["ok"])

                # Deterministic calculator POST
                req = urllib.request.Request(
                    base + "/api/calc/run",
                    data=json.dumps({"op": "calc_gasb34", "params": {"fund_change": 100000, "cap_outlay": 200000, "depr": 50000}}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    res = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(res["gw_change_in_net_position"], 250000.0)

                # Ledger init + post + export
                req = urllib.request.Request(
                    base + "/api/ledger/init",
                    data=json.dumps({"template": "gasb-municipal"}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(json.loads(r.read().decode("utf-8"))["funds"], 5)

                req = urllib.request.Request(
                    base + "/api/ledger/post",
                    data=json.dumps({
                        "entry_date": "2026-07-01",
                        "fund_code": "GF",
                        "description": "Tax receipt",
                        "lines": [
                            {"account_code": "1010", "side": "DR", "amount": 1000},
                            {"account_code": "4010", "side": "CR", "amount": 1000},
                        ],
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(json.loads(r.read().decode("utf-8"))["total"], 1000.0)

                with urllib.request.urlopen(base + "/api/ledger/export?format=beancount", timeout=5) as r:
                    bc = json.loads(r.read().decode("utf-8"))["content"]
                    self.assertIn("Tax receipt", bc)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
