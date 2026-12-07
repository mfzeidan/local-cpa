"""Audit Fix Wave A tests: SMB A/B Benchmark Fairness & README Sync."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

from local_cpa.workspaces import (
    get_tax_profile,
    get_workspace,
    list_bank_accounts,
    open_workspace_ledger_ro,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_PATH = REPO_ROOT / "benchmarks" / "smb_ab_bench.py"


def _load_bench_module():
    spec = importlib.util.spec_from_file_location("smb_ab_bench_mod", BENCH_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSmbAbBenchmarkFairness(unittest.TestCase):
    def test_naked_context_matches_seeded_workspace_facts(self) -> None:
        bench = _load_bench_module()
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            slug, naked_ctx, cases = bench.build_benchmark_cases(data_dir)
            self.assertEqual(len(cases), 12)

            ws = get_workspace(slug, data_dir=data_dir)
            tp_info = get_tax_profile(slug, tax_year=int(ws["tax_year"]), data_dir=data_dir)
            tp = tp_info["tax_profile"]
            est_payments = tp_info["est_tax_payments"]
            accts = list_bank_accounts(slug, data_dir=data_dir)

            # Filing status must match seeded workspace ('single'), never stale 'MFJ'
            self.assertEqual(ws["filing_status"], "single")
            self.assertEqual(tp["filing_status"], "single")
            self.assertIn("Filing Status: single", naked_ctx)
            self.assertNotIn("Filing Status: MFJ", naked_ctx)
            self.assertNotIn("MFJ", naked_ctx)

            # Opening balances must match actual 2025-12-31 balances ($18,500.00 checking, $1,450.00 card)
            self.assertEqual(len(accts), 2)
            self.assertIn("$18,500.00", naked_ctx)
            self.assertIn("$1,450.00", naked_ctx)
            self.assertNotIn("$25,000.00", naked_ctx)

            # Prior-year tax profile must match ($24,000.00 tax, $155,000.00 AGI), never stale $28,000 / $165,000
            self.assertEqual(int(tp["prior_year_tax_cents"]), 2_400_000)
            self.assertEqual(int(tp["prior_year_agi_cents"]), 15_500_000)
            self.assertIn("$24,000.00", naked_ctx)
            self.assertIn("$155,000.00", naked_ctx)
            self.assertNotIn("$28,000.00", naked_ctx)
            self.assertNotIn("$165,000.00", naked_ctx)

            # Q1 estimated tax payment ($6,000.00) must be disclosed to the naked arm
            self.assertEqual(len(est_payments), 1)
            self.assertEqual(int(est_payments[0]["amount_cents"]), 600_000)
            self.assertIn("$6,000.00", naked_ctx)
            self.assertIn("EFTPS-Q1-2026", naked_ctx)

            # Posted vs unposted transaction counts must match the live SQLite ledger
            con = open_workspace_ledger_ro(slug, data_dir=data_dir)
            try:
                posted_cnt = int(
                    con.execute("SELECT COUNT(*) FROM txn_review WHERE status = 'posted'").fetchone()[0]
                )
                unposted_cnt = int(
                    con.execute("SELECT COUNT(*) FROM txn_review WHERE status != 'posted'").fetchone()[0]
                )
            finally:
                con.close()

            self.assertIn(f"{posted_cnt} posted, {unposted_cnt} unposted", naked_ctx)
            self.assertIn("RIDGID SEWER CAMERA PRO #4421", naked_ctx)
            self.assertIn("STRIPE PAYOUT ST-2026Q4", naked_ctx)
            self.assertIn("CHECK 1088", naked_ctx)

    def test_matches_cents_tolerance_documented(self) -> None:
        bench = _load_bench_module()
        # Exact match and within ±$1.00 (100 cents) rounding tolerance
        self.assertTrue(bench._matches_cents("Total is $17,556.37.", 1_755_637))
        self.assertTrue(bench._matches_cents("Rounded to $17,556.", 1_755_637))
        self.assertFalse(bench._matches_cents("Off by two dollars: $17,558.37.", 1_755_637))


class TestReadmeSync(unittest.TestCase):
    def test_readme_tool_counts_and_irc_68_sync(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        # Updated tool counts: 45 core + 25 SMB = 70 total
        self.assertIn("45_Core_+_25_SMB_(70_Total)", readme)
        self.assertIn("## 45 Core Deterministic Tools", readme)
        self.assertIn("**45**", readme)
        self.assertIn("**25**", readme)
        self.assertIn("**70**", readme)
        self.assertNotIn("38_Typed_Tools", readme)
        self.assertNotIn("## 38 Deterministic Tools", readme)

        # IRC § 68 accurately documented as opt-in apply_irc_68=True
        self.assertIn("apply_irc_68=True", readme)
        self.assertNotIn(
            "explicitly omits the **2026 OBBBA 35%-bracket itemized-deduction benefit cap",
            readme,
        )

        # Benchmark receipts note does not claim bundled receipts exist for external close evals
        self.assertIn("2026-12-06 8-model SMB A/B runs", readme)
        self.assertNotIn(
            "Every number below has an archived JSON receipt in [`benchmarks/results/`]",
            readme,
        )


if __name__ == "__main__":
    unittest.main()
