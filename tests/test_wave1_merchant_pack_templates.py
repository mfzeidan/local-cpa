"""
Wave 1C Unit Tests (Item #13):
Template-aware Open US Merchant Pack resolution across all 4 SMB entity COA templates:
  - schedule-c-cash
  - schedule-e-rental
  - s-corp-1120s (alias: 1120-s)
  - partnership-1065 (alias: 1065)
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Dict, Set

from local_cpa.guardrails import (
    load_merchant_pack,
    lookup_merchant_pack,
    resolve_merchant_pack_account,
)
from local_cpa.workspaces import create_workspace, open_workspace_ledger_ro


class TestMerchantPackTemplateResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _workspace_account_codes(self, slug: str, template: str) -> Set[str]:
        create_workspace(
            slug,
            f"Test {template}",
            template=template,
            tax_year=2026,
            data_dir=self.data_dir,
        )
        con = open_workspace_ledger_ro(slug, data_dir=self.data_dir)
        try:
            return {r["code"] for r in con.execute("SELECT code FROM accounts").fetchall()}
        finally:
            con.close()

    def test_home_depot_resolves_to_repairs_6140_on_schedule_e_and_preserves_schedule_c(self) -> None:
        sched_e_accts = self._workspace_account_codes("rental-hd", "schedule-e-rental")
        sched_c_accts = self._workspace_account_codes("schedc-hd", "schedule-c-cash")
        scorp_accts = self._workspace_account_codes("scorp-hd", "1120-s")
        part_accts = self._workspace_account_codes("part-hd", "1065")

        for payee in ("THE HOME DEPOT #0612", "HOME DEPOT AUSTIN TX", "HOMEDEPOT.COM"):
            # Default (Schedule C) behavior preserved
            hit_default = lookup_merchant_pack(payee)
            self.assertIsNotNone(hit_default)
            assert hit_default is not None
            self.assertEqual(hit_default["account_code"], "6220")
            self.assertIn("6220", sched_c_accts)

            # Schedule E -> 6140 (Repairs), NOT 6150 (Supplies)
            hit_e = lookup_merchant_pack(
                payee,
                template="schedule-e-rental",
                valid_accounts=sched_e_accts,
            )
            self.assertIsNotNone(hit_e)
            assert hit_e is not None
            self.assertEqual(hit_e["account_code"], "6140")
            self.assertIn("6140", sched_e_accts)

            # 1120-S -> 6194 (Office Expense & Supplies)
            hit_1120s = lookup_merchant_pack(
                payee,
                template="1120-s",
                valid_accounts=scorp_accts,
            )
            self.assertIsNotNone(hit_1120s)
            assert hit_1120s is not None
            self.assertEqual(hit_1120s["account_code"], "6194")
            self.assertIn("6194", scorp_accts)

            # 1065 -> 6205 (Office Expense & Supplies)
            hit_1065 = lookup_merchant_pack(
                payee,
                template="1065",
                valid_accounts=part_accts,
            )
            self.assertIsNotNone(hit_1065)
            assert hit_1065 is not None
            self.assertEqual(hit_1065["account_code"], "6205")
            self.assertIn("6205", part_accts)

    def test_schedule_e_semantic_distinctions_and_rent_exclusions(self) -> None:
        sched_e_accts = self._workspace_account_codes("rental-sem", "schedule-e-rental")

        expected_codes: Dict[str, str] = {
            "LOWE'S HOME IMPROVEMENT": "6140",     # Repairs
            "FERGUSON ENTERPRISES": "6140",        # Repairs
            "SHERWIN-WILLIAMS PAINT": "6140",      # Repairs
            "ACE HARDWARE": "6140",                # Repairs
            "HD SUPPLY FACILITIES": "6140",        # Repairs
            "SITEONE LANDSCAPE": "6070",           # Cleaning and Maintenance
            "ULINE SHIP SUPPLIES": "6150",         # Supplies
            "STAPLES OFFICE": "6150",              # Supplies
            "META ADS 12345": "6050",              # Advertising
            "SHELL OIL": "6060",                   # Auto and Travel
            "DELTA AIR LINES": "6060",             # Auto and Travel
            "STATE FARM INSURANCE": "6090",        # Insurance
            "PG&E UTILITY": "6170",                # Utilities
            "WASTE MANAGEMENT": "6170",            # Utilities
            "QUICKBOOKS ONLINE": "6192",           # Software & Bank Fees
            "STARBUCKS COFFEE": "6193",            # Business Meals - 50% Limit
            "USPS POSTAGE": "6150",                # Supplies
        }
        for payee, want_code in expected_codes.items():
            hit = lookup_merchant_pack(
                payee,
                template="schedule-e-rental",
                valid_accounts=sched_e_accts,
            )
            self.assertIsNotNone(hit, f"Expected match for {payee!r} on schedule-e-rental")
            assert hit is not None
            self.assertEqual(
                hit["account_code"],
                want_code,
                f"Wrong schedule-e-rental code for {payee!r}: got {hit['account_code']}, want {want_code}",
            )
            self.assertIn(hit["account_code"], sched_e_accts)

        # Schedule E has no Rents Paid expense line -> 6201/6202 merchants are intentionally excluded (None)
        for excluded_payee in ("UNITED RENTALS", "U-HAUL MOVING", "REGUS MANAGEMENT", "PUBLIC STORAGE"):
            self.assertIsNone(
                lookup_merchant_pack(
                    excluded_payee,
                    template="schedule-e-rental",
                    valid_accounts=sched_e_accts,
                ),
                f"Expected {excluded_payee!r} to be excluded on schedule-e-rental",
            )

    def test_representative_mappings_on_1120s_and_1065(self) -> None:
        scorp_accts = self._workspace_account_codes("scorp-rep", "s-corp-1120s")
        part_accts = self._workspace_account_codes("part-rep", "partnership-1065")

        cases = [
            # (payee, 1120-s code, 1065 code)
            ("GOOGLE ADS", "6160", "6201"),
            ("CHEVRON STATION", "6196", "6207"),
            ("HISCOX INSURANCE", "6193", "6204"),
            ("OFFICE DEPOT", "6194", "6205"),
            ("UNITED RENTALS", "6110", "6130"),
            ("WEWORK", "6110", "6130"),
            ("THE HOME DEPOT", "6194", "6205"),
            ("MARRIOTT COURTYARD", "6196", "6207"),
            ("CHIPOTLE", "6197", "6208"),
            ("VERIZON WIRELESS", "6195", "6206"),
            ("GITHUB INC", "6198", "6209"),
            ("FEDEX EXPRESS", "6194", "6205"),
            ("AICPA DUES", "6194", "6205"),
        ]
        for payee, want_1120s, want_1065 in cases:
            hit_s = lookup_merchant_pack(payee, template="1120-s", valid_accounts=scorp_accts)
            self.assertIsNotNone(hit_s, f"Expected match for {payee!r} on 1120-s")
            assert hit_s is not None
            self.assertEqual(hit_s["account_code"], want_1120s)
            self.assertIn(want_1120s, scorp_accts)

            hit_p = lookup_merchant_pack(payee, template="1065", valid_accounts=part_accts)
            self.assertIsNotNone(hit_p, f"Expected match for {payee!r} on 1065")
            assert hit_p is not None
            self.assertEqual(hit_p["account_code"], want_1065)
            self.assertIn(want_1065, part_accts)

    def test_every_merchant_pack_entry_resolves_to_valid_coa_code_across_all_4_templates(self) -> None:
        pack = load_merchant_pack()
        self.assertGreaterEqual(len(pack), 120)

        templates = [
            ("ws-sched-c", "schedule-c-cash"),
            ("ws-sched-e", "schedule-e-rental"),
            ("ws-1120s", "1120-s"),
            ("ws-1065", "1065"),
        ]
        for slug, tpl in templates:
            coa_codes = self._workspace_account_codes(slug, tpl)
            resolved_count = 0
            for entry in pack:
                # 1. Direct entry resolution without valid_accounts must STILL be valid in the template's COA (or None)
                code_no_filter = resolve_merchant_pack_account(entry, template=tpl)
                if code_no_filter is not None:
                    self.assertIn(
                        code_no_filter,
                        coa_codes,
                        f"Template {tpl!r} resolved {entry['pattern']!r} to nonexistent code {code_no_filter!r}",
                    )
                    resolved_count += 1
                else:
                    # Only Schedule E rent codes (6201/6202) should be excluded among SMB templates
                    self.assertEqual(tpl, "schedule-e-rental")
                    self.assertIn(entry["account_code"], {"6201", "6202"})

                # 2. Resolution with active workspace valid_accounts must agree exactly
                code_with_filter = resolve_merchant_pack_account(
                    entry,
                    template=tpl,
                    valid_accounts=coa_codes,
                )
                self.assertEqual(code_with_filter, code_no_filter)

                # 3. lookup_merchant_pack on the entry's own pattern must return valid COA code (or None if excluded)
                hit = lookup_merchant_pack(
                    entry["pattern"],
                    template=tpl,
                    valid_accounts=coa_codes,
                )
                if code_no_filter is None:
                    self.assertIsNone(hit)
                else:
                    self.assertIsNotNone(hit)
                    assert hit is not None
                    self.assertIn(hit["account_code"], coa_codes)

            self.assertGreater(resolved_count, 200, f"Unexpectedly few resolved merchants for {tpl!r}")

    def test_valid_accounts_guard_and_non_smb_templates_never_suggest_invalid_codes(self) -> None:
        # Restricted COA missing 6140 -> Home Depot on schedule-e-rental must return None
        self.assertIsNone(
            lookup_merchant_pack(
                "THE HOME DEPOT",
                template="schedule-e-rental",
                valid_accounts={"1010", "6150"},
            )
        )

        # Non-SMB templates must never leak Schedule C account codes
        for non_smb in ("commercial", "gasb-municipal"):
            self.assertIsNone(lookup_merchant_pack("THE HOME DEPOT", template=non_smb))
            self.assertIsNone(lookup_merchant_pack("ADOBE CREATIVE CLOUD", template=non_smb))


if __name__ == "__main__":
    unittest.main()
