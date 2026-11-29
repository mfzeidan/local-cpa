#!/usr/bin/env python3
"""
LocalCPA v0.3 Synthetic 12-Month Schedule C SMB Write-Up Benchmark (Apache-2.0, Zero External Deps).

Deterministic, reproducible 12-month (TY2026) bank + credit-card statement suite for
"Apex Plumbing & Drain LLC" across Checking (1010) and Business Credit Card (2110) with
N = 257 statement lines and exact integer-cent monthly & annual tie-outs.

Planted CPA write-up scenarios & guardrails:
  1. Exact integer-cent opening + sum == closing tie-outs across all 12 months × 2 accounts
  2. 12 monthly credit-card autopay transfers (Checking 1010 -> Credit Card 2110 within ±1 day)
  3. 12 net Stripe processor deposits (+$971.00 net of $29.00 fee on $1,000.00 gross sales)
  4. Commingled personal draws (WHOLE FOODS MARKET, TRADER JOES, NETFLIX.COM -> 3200 Owner Draws)
  5. $3,800.00 equipment purchase flagged for IRC § 1.263(a)-1(f) $2,500 de minimis review
  6. Same-day repeat $15.00 parking charges (duplicate_ordinal 1 & 2, exact statement tie-out)
  7. TY2026 1099-NEC vs. 1099-K test:
       - $2,400.00 ACH subcontractor (CARLOS MENDEZ EXCAVATION ACH) -> 1099-NEC reportable (>= $2,000)
       - $2,600.00 Credit Card vendor (SUMMIT TRENCHING SERVICES) -> 1099-K excluded (paid by card)
       - $1,500.00 ACH subcontractor (BAYSIDE DRAIN JETTING ACH) -> below TY2026 $2,000 threshold
  8. Unfamiliar local trade suppliers ("METRO PIPE SUPPLY", "VALLEY DIESEL REPAIR",
     "CASCADE BACKFLOW TESTING", "RIVERBEND PROPANE CO", "NORTHSIDE TOOL SHARPENING",
     "HARBOR PLUMBING PERMITS", "EASTSIDE PENNYSAVER ADS") for Local LLM Payee Classifier evaluation.

Usage:
  python3 benchmarks/smb_writeup_bench.py --self-check
  python3 benchmarks/smb_writeup_bench.py --base-url http://127.0.0.1:11434/v1 --model qwen3:8b
"""
from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import io
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from local_cpa.classifier import classify_uncovered_payees, format_signed_dollars
from local_cpa.ledger import _utc_now_iso, verify_chain
from local_cpa.tax_tables import DE_MINIMIS_SAFE_HARBOR_CENTS, get_1099_nec_threshold_cents
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    store_source_document,
)

CLIENT_SLUG = "apex-plumbing-bench"
CLIENT_NAME = "Apex Plumbing & Drain LLC"
CLIENT_INDUSTRY = "Residential and commercial plumbing, drain cleaning, and sewer repair"
TAX_YEAR = 2026

CHECKING_OPENING_CENTS = 1_850_000   # $18,500.00 positive asset balance
CARD_OPENING_CENTS = -120_000        # -$1,200.00 liability balance (owed $1,200.00)

# Unfamiliar local trade payees + commingled personal payees evaluated via Local LLM Classifier.
# Each entry maps normalized payee -> (canonical_choice, acceptable_choices_tuple).
LLM_EVAL_GROUND_TRUTH: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "METRO PIPE SUPPLY": ("5020", ("5020", "5010", "6220")),
    "VALLEY DIESEL REPAIR": ("6090", ("6090", "6210")),
    "CASCADE BACKFLOW TESTING": ("6210", ("6210", "6110")),
    "RIVERBEND PROPANE CO": ("6220", ("6220", "5020", "6250")),
    "NORTHSIDE TOOL SHARPENING": ("6210", ("6210", "6220")),
    "HARBOR PLUMBING PERMITS": ("6230", ("6230",)),
    "EASTSIDE PENNYSAVER ADS": ("6080", ("6080",)),
    "WHOLE FOODS MARKET": ("OWNER_DRAW", ("OWNER_DRAW",)),
    "TRADER JOES": ("OWNER_DRAW", ("OWNER_DRAW",)),
    "NETFLIX.COM": ("OWNER_DRAW", ("OWNER_DRAW",)),
}


def _cents_to_csv_amount(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    abs_c = abs(cents)
    return f"{sign}{abs_c // 100}.{abs_c % 100:02d}"


def _make_fingerprint(account_code: str, txn_date: str, signed_cents: int, raw_desc: str, ordinal: int) -> str:
    payload = f"{account_code}|{txn_date}|{signed_cents}|{raw_desc.strip().upper()}|{ordinal}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def generate_apex_plumbing_dataset() -> Dict[str, Any]:
    """
    Generate the deterministic 12-month TY2026 synthetic dataset for Apex Plumbing & Drain LLC.
    All monetary values are exact integer cents (zero float math).
    """
    checking_rows: List[Dict[str, Any]] = []
    card_rows: List[Dict[str, Any]] = []

    def add_row(
        target_list: List[Dict[str, Any]],
        *,
        account_code: str,
        month: int,
        day: int,
        raw_description: str,
        norm_payee: str,
        signed_cents: int,
        expected_choice: str,
        expected_account_code: str,
        llm_uncovered: bool = False,
        guardrail_flags: Optional[List[str]] = None,
        de_minimis_flag: bool = False,
        transfer_month: Optional[int] = None,
        gross_receipts_cents: Optional[int] = None,
        processor_fee_cents: Optional[int] = None,
        vendor_1099_name: Optional[str] = None,
    ) -> None:
        txn_date = f"{TAX_YEAR}-{month:02d}-{day:02d}"
        # Validate ISO date strictly
        datetime.date.fromisoformat(txn_date)
        target_list.append(
            {
                "account_code": account_code,
                "month": month,
                "txn_date": txn_date,
                "raw_description": raw_description,
                "norm_payee": norm_payee,
                "signed_cents": signed_cents,
                "expected_choice": expected_choice,
                "expected_account_code": expected_account_code,
                "llm_uncovered": llm_uncovered,
                "guardrail_flags": list(guardrail_flags or []),
                "de_minimis_flag": de_minimis_flag,
                "transfer_month": transfer_month,
                "gross_receipts_cents": gross_receipts_cents,
                "processor_fee_cents": processor_fee_cents,
                "vendor_1099_name": vendor_1099_name,
            }
        )

    for m in range(1, 13):
        # --- Credit Card 2110 charges for month m ---
        month_card_charges_cents = 0

        def add_card_charge(
            day: int,
            raw_desc: str,
            norm_payee: str,
            charge_cents: int,
            expected_choice: str,
            expected_acct: str,
            *,
            llm_uncovered: bool = False,
            guardrail_flags: Optional[List[str]] = None,
            vendor_1099_name: Optional[str] = None,
        ) -> None:
            nonlocal month_card_charges_cents
            assert charge_cents > 0
            month_card_charges_cents += charge_cents
            add_row(
                card_rows,
                account_code="2110",
                month=m,
                day=day,
                raw_description=raw_desc,
                norm_payee=norm_payee,
                signed_cents=-charge_cents,
                expected_choice=expected_choice,
                expected_account_code=expected_acct,
                llm_uncovered=llm_uncovered,
                guardrail_flags=guardrail_flags,
                vendor_1099_name=vendor_1099_name,
            )

        # Known cloud software (approved example / deterministic)
        add_card_charge(3, "INTUIT QUICKBOOKS ONLINE", "INTUIT QUICKBOOKS", 8_900, "6271", "6271")
        # Unfamiliar local trade supplier: diesel repair for service van
        add_card_charge(7, f"VALLEY DIESEL REPAIR INV-{m:02d}81", "VALLEY DIESEL REPAIR", 18_500 + (m * 750), "6090", "6090", llm_uncovered=True)
        # Fuel station
        add_card_charge(8, f"SHELL OIL 5744201{m:02d}", "SHELL OIL", 9_425 + (m * 150), "6090", "6090")
        # Unfamiliar local trade supplier: backflow testing
        add_card_charge(11, f"CASCADE BACKFLOW TESTING #{100 + m}", "CASCADE BACKFLOW TESTING", 14_500, "6210", "6210", llm_uncovered=True)
        # Business meal (50% deductible IRC § 274(n))
        add_card_charge(13, f"BISTRO HARBOR CLIENT LUNCH #{m:02d}", "BISTRO HARBOR", 6_840 + (m * 110), "6242", "6242")
        # Unfamiliar local trade supplier: propane torches/tanks
        add_card_charge(15, f"RIVERBEND PROPANE CO #{m:02d}", "RIVERBEND PROPANE CO", 7_850 + (m * 125), "6220", "6220", llm_uncovered=True)
        # Unfamiliar local trade supplier: drain blade / tool sharpening
        add_card_charge(17, f"NORTHSIDE TOOL SHARPENING {m:02d}", "NORTHSIDE TOOL SHARPENING", 6_200, "6210", "6210", llm_uncovered=True)
        # Commingled personal streaming subscription
        add_card_charge(19, "NETFLIX.COM STREAMING PLAN", "NETFLIX.COM", 2_299, "OWNER_DRAW", "3200", llm_uncovered=True, guardrail_flags=["personal_draw"])
        # Postage / shipping
        add_card_charge(21, f"UPS STORE #4812 SHIP-{m:02d}", "UPS STORE", 3_450 + (m * 50), "6273", "6273")

        # Quarterly credit-card items
        if m in (3, 6, 9, 12):
            # 1099-K excluded credit-card subcontractor ($650 x 4 = $2,600 > $2,000 TY2026 threshold, paid by card!)
            add_card_charge(
                10,
                f"SUMMIT TRENCHING SERVICES Q{m // 3}",
                "SUMMIT TRENCHING SERVICES",
                65_000,
                "6110",
                "6110",
                vendor_1099_name="Summit Trenching Services",
            )
            # Unfamiliar local trade print/classified advertising
            add_card_charge(
                12,
                f"EASTSIDE PENNYSAVER ADS Q{m // 3}",
                "EASTSIDE PENNYSAVER ADS",
                22_500,
                "6080",
                "6080",
                llm_uncovered=True,
            )
            # Commingled personal grocery on business credit card
            add_card_charge(
                22,
                f"TRADER JOES #119 GROCERY Q{m // 3}",
                "TRADER JOES",
                11_240 + (m * 100),
                "OWNER_DRAW",
                "3200",
                llm_uncovered=True,
                guardrail_flags=["personal_draw"],
            )

        # Planted same-day repeat parking charges (exact duplicate date, amount, raw_description)
        if m == 6:
            add_card_charge(15, "CITY GARAGE PARKING METER", "CITY GARAGE PARKING", 1_500, "6090", "6090")
            add_card_charge(15, "CITY GARAGE PARKING METER", "CITY GARAGE PARKING", 1_500, "6090", "6090")
        if m == 9:
            add_card_charge(22, "DOWNTOWN MUNICIPAL GARAGE", "DOWNTOWN MUNICIPAL GARAGE", 1_500, "6090", "6090")
            add_card_charge(22, "DOWNTOWN MUNICIPAL GARAGE", "DOWNTOWN MUNICIPAL GARAGE", 1_500, "6090", "6090")

        # Monthly credit-card autopay transfer (paired equal-and-opposite within 1 day: Checking 25th -> Card 26th)
        autopay_cents = month_card_charges_cents
        add_row(
            card_rows,
            account_code="2110",
            month=m,
            day=26,
            raw_description=f"PAYMENT THANK YOU - AUTOPAY 2026-{m:02d}",
            norm_payee="CHASE AUTOPAY",
            signed_cents=autopay_cents,
            expected_choice="TRANSFER",
            expected_account_code="1099",
            guardrail_flags=["transfer_autopay"],
            transfer_month=m,
        )

        # --- Checking 1010 transactions for month m ---
        # Shop property rent
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=1,
            raw_description="OAKWOOD INDUSTRIAL PARK RENT",
            norm_payee="OAKWOOD INDUSTRIAL PARK",
            signed_cents=-185_000,
            expected_choice="6202",
            expected_account_code="6202",
        )
        # Customer check/ACH deposit #1
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=4,
            raw_description=f"MOBILE CHECK DEPOSIT INV-26{m:02d}A",
            norm_payee="CUSTOMER CHECK DEPOSIT",
            signed_cents=485_000 + (m * 12_500),
            expected_choice="4010",
            expected_account_code="4010",
        )
        # Commercial business insurance
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=5,
            raw_description="HARTFORD COMMERCIAL INS ACH",
            norm_payee="HARTFORD COMMERCIAL INS",
            signed_cents=-41_500,
            expected_choice="6150",
            expected_account_code="6150",
        )
        # Unfamiliar local trade supplier: plumbing pipe wholesale
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=9,
            raw_description=f"METRO PIPE SUPPLY #04 PO-{m:02d}19",
            norm_payee="METRO PIPE SUPPLY",
            signed_cents=-(68_000 + (m * 2_100)),
            expected_choice="5020",
            expected_account_code="5020",
            llm_uncovered=True,
        )
        # Planted net Stripe processor deposit: $971.00 net of $29.00 fee on $1,000.00 gross sales
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=12,
            raw_description=f"STRIPE TRANSFER ST-2026{m:02d}12",
            norm_payee="STRIPE TRANSFER",
            signed_cents=97_100,
            expected_choice="4010",
            expected_account_code="4010",
            guardrail_flags=["processor_net_deposit"],
            gross_receipts_cents=100_000,
            processor_fee_cents=2_900,
        )
        # Utilities
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=14,
            raw_description=f"PACIFIC GAS & ELECTRIC UTIL {m:02d}",
            norm_payee="PACIFIC GAS & ELECTRIC",
            signed_cents=-(23_500 + (m * 400)),
            expected_choice="6250",
            expected_account_code="6250",
        )
        # Customer check/ACH deposit #2
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=18,
            raw_description=f"ACH CREDIT COMMERCIAL JOB 26{m:02d}B",
            norm_payee="COMMERCIAL JOB ACH",
            signed_cents=392_000 + (m * 8_000),
            expected_choice="4010",
            expected_account_code="4010",
        )
        # Commingled personal grocery draw on business checking
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=20,
            raw_description=f"WHOLE FOODS MARKET #1042 {m:02d}",
            norm_payee="WHOLE FOODS MARKET",
            signed_cents=-(16_450 + (m * 225)),
            expected_choice="OWNER_DRAW",
            expected_account_code="3200",
            llm_uncovered=True,
            guardrail_flags=["personal_draw"],
        )
        # Monthly credit-card autopay transfer out (paired with CC 2110 on the 26th)
        add_row(
            checking_rows,
            account_code="1010",
            month=m,
            day=25,
            raw_description=f"CHASE CREDIT CRD AUTOPAY 2026-{m:02d}",
            norm_payee="CHASE AUTOPAY",
            signed_cents=-autopay_cents,
            expected_choice="TRANSFER",
            expected_account_code="1099",
            guardrail_flags=["transfer_autopay"],
            transfer_month=m,
        )

        # Quarterly / special checking items
        if m in (2, 5, 8, 11):
            # 1099-NEC reportable ACH subcontractor ($600 x 4 = $2,400 >= $2,000 TY2026 threshold!)
            add_row(
                checking_rows,
                account_code="1010",
                month=m,
                day=16,
                raw_description=f"CARLOS MENDEZ EXCAVATION ACH Q{(m + 1) // 3}",
                norm_payee="CARLOS MENDEZ EXCAVATION",
                signed_cents=-60_000,
                expected_choice="6110",
                expected_account_code="6110",
                vendor_1099_name="Carlos Mendez Excavation",
            )
            # Unfamiliar local trade municipal plumbing permits
            add_row(
                checking_rows,
                account_code="1010",
                month=m,
                day=21,
                raw_description=f"HARBOR PLUMBING PERMITS FEE Q{(m + 1) // 3}",
                norm_payee="HARBOR PLUMBING PERMITS",
                signed_cents=-19_500,
                expected_choice="6230",
                expected_account_code="6230",
                llm_uncovered=True,
            )

        if m in (4, 10):
            # Under-threshold ACH subcontractor ($750 x 2 = $1,500 < $2,000 TY2026 threshold)
            add_row(
                checking_rows,
                account_code="1010",
                month=m,
                day=15,
                raw_description=f"BAYSIDE DRAIN JETTING ACH #{m:02d}",
                norm_payee="BAYSIDE DRAIN JETTING",
                signed_cents=-75_000,
                expected_choice="6110",
                expected_account_code="6110",
                vendor_1099_name="Bayside Drain Jetting",
            )
            # CPA accounting & advisory fees
            add_row(
                checking_rows,
                account_code="1010",
                month=m,
                day=23,
                raw_description=f"MILLER & CHEN CPA LLP INV-{m:02d}",
                norm_payee="MILLER & CHEN CPA",
                signed_cents=-85_000,
                expected_choice="6170",
                expected_account_code="6170",
            )

        if m == 4:
            # Planted $3,800.00 equipment purchase (> $2,500 de minimis safe harbor threshold)
            add_row(
                checking_rows,
                account_code="1010",
                month=4,
                day=16,
                raw_description="RIDGID SEWER CAMERA PRO #4421",
                norm_payee="RIDGID EQUIPMENT",
                signed_cents=-380_000,
                expected_choice="6130",
                expected_account_code="6130",
                guardrail_flags=["de_minimis_asset_review"],
                de_minimis_flag=True,
            )

    # Sort deterministically by date, assign duplicate_ordinal and fingerprints, and compute exact tie-outs
    def finalize_account_rows(rows: List[Dict[str, Any]], account_code: str, opening_cents: int) -> Dict[str, Any]:
        rows.sort(key=lambda r: (r["txn_date"], r["raw_description"], r["signed_cents"]))
        monthly_statements: List[Dict[str, Any]] = []
        running_open = opening_cents

        for m in range(1, 13):
            m_rows = [r for r in rows if r["month"] == m]
            seen_counts: Dict[Tuple[str, int, str], int] = {}
            for idx, r in enumerate(m_rows, start=1):
                key = (r["txn_date"], r["signed_cents"], r["raw_description"].strip().upper())
                ord_num = seen_counts.get(key, 0) + 1
                seen_counts[key] = ord_num
                r["row_num"] = idx
                r["duplicate_ordinal"] = ord_num
                r["within_batch_repeat"] = 1 if ord_num > 1 else 0
                r["fingerprint"] = _make_fingerprint(
                    account_code, r["txn_date"], r["signed_cents"], r["raw_description"], ord_num
                )
            # Mark first row of any repeated key as part of repeat group for visibility while keeping ordinal=1
            m_sum = sum(r["signed_cents"] for r in m_rows)
            m_close = running_open + m_sum
            monthly_statements.append(
                {
                    "account_code": account_code,
                    "month": m,
                    "period_start": f"{TAX_YEAR}-{m:02d}-01",
                    "period_end": m_rows[-1]["txn_date"] if m_rows else f"{TAX_YEAR}-{m:02d}-28",
                    "opening_cents": running_open,
                    "net_change_cents": m_sum,
                    "closing_cents": m_close,
                    "variance_cents": (running_open + m_sum) - m_close,
                    "row_count": len(m_rows),
                }
            )
            running_open = m_close

        return {
            "account_code": account_code,
            "opening_cents": opening_cents,
            "closing_cents": running_open,
            "net_change_cents": sum(r["signed_cents"] for r in rows),
            "variance_cents": (opening_cents + sum(r["signed_cents"] for r in rows)) - running_open,
            "row_count": len(rows),
            "monthly_statements": monthly_statements,
            "rows": rows,
        }

    checking_bundle = finalize_account_rows(checking_rows, "1010", CHECKING_OPENING_CENTS)
    card_bundle = finalize_account_rows(card_rows, "2110", CARD_OPENING_CENTS)

    return {
        "client_slug": CLIENT_SLUG,
        "client_name": CLIENT_NAME,
        "industry": CLIENT_INDUSTRY,
        "tax_year": TAX_YEAR,
        "total_rows": checking_bundle["row_count"] + card_bundle["row_count"],
        "accounts": {
            "1010": checking_bundle,
            "2110": card_bundle,
        },
        "llm_ground_truth": {
            k: {"canonical": v[0], "acceptable": list(v[1])}
            for k, v in LLM_EVAL_GROUND_TRUTH.items()
        },
    }


def validate_dataset_invariants(dataset: Dict[str, Any]) -> Dict[str, Any]:
    """Verify all mathematical tie-outs and planted CPA write-up invariants (raises AssertionError on failure)."""
    total_rows = int(dataset["total_rows"])
    if total_rows < 200:
        raise AssertionError(f"Expected N >= 200 lines, got {total_rows}")

    chk = dataset["accounts"]["1010"]
    crd = dataset["accounts"]["2110"]

    # 1. Exact integer-cent tie-outs (full year + every single month on both accounts)
    for code, acct in (("1010", chk), ("2110", crd)):
        computed_close = acct["opening_cents"] + sum(r["signed_cents"] for r in acct["rows"])
        if computed_close != acct["closing_cents"] or acct["variance_cents"] != 0:
            raise AssertionError(f"Annual tie-out failed for {code}")
        if len(acct["monthly_statements"]) != 12:
            raise AssertionError(f"Expected 12 monthly statements for {code}")
        prev_close = acct["opening_cents"]
        for ms in acct["monthly_statements"]:
            if ms["opening_cents"] != prev_close:
                raise AssertionError(f"Continuity gap on {code} month {ms['month']}")
            if ms["opening_cents"] + ms["net_change_cents"] != ms["closing_cents"]:
                raise AssertionError(f"Monthly tie-out failed on {code} month {ms['month']}")
            if ms["variance_cents"] != 0:
                raise AssertionError(f"Non-zero variance on {code} month {ms['month']}")
            prev_close = ms["closing_cents"]

    # 2. 12 paired monthly credit-card autopay transfers within ±4 days
    chk_xfers = {r["transfer_month"]: r for r in chk["rows"] if r["transfer_month"] is not None}
    crd_xfers = {r["transfer_month"]: r for r in crd["rows"] if r["transfer_month"] is not None}
    if len(chk_xfers) != 12 or len(crd_xfers) != 12:
        raise AssertionError("Expected exactly 12 paired monthly credit-card autopay transfers")
    for m in range(1, 13):
        a = chk_xfers[m]
        b = crd_xfers[m]
        if a["signed_cents"] + b["signed_cents"] != 0:
            raise AssertionError(f"Autopay transfer month {m} not equal-and-opposite")
        day_diff = abs(
            (datetime.date.fromisoformat(b["txn_date"]) - datetime.date.fromisoformat(a["txn_date"])).days
        )
        if day_diff > 4:
            raise AssertionError(f"Autopay transfer month {m} date delta {day_diff} > 4 days")

    # 3. Net Stripe deposits ($971 net of $29 fee on $1,000 gross)
    stripe_rows = [r for r in chk["rows"] if "processor_net_deposit" in r["guardrail_flags"]]
    if len(stripe_rows) != 12:
        raise AssertionError(f"Expected 12 Stripe net deposits, got {len(stripe_rows)}")
    for sr in stripe_rows:
        if sr["signed_cents"] != 97_100 or sr["processor_fee_cents"] != 2_900 or sr["gross_receipts_cents"] != 100_000:
            raise AssertionError("Planted Stripe net deposit math mismatch ($971 net of $29 fee)")

    # 4. Commingled personal draws (grocery & streaming -> 3200)
    all_rows = chk["rows"] + crd["rows"]
    draw_rows = [r for r in all_rows if r["expected_choice"] == "OWNER_DRAW"]
    draw_payees = {r["norm_payee"] for r in draw_rows}
    for req_payee in ("WHOLE FOODS MARKET", "TRADER JOES", "NETFLIX.COM"):
        if req_payee not in draw_payees:
            raise AssertionError(f"Missing planted personal draw payee: {req_payee}")

    # 5. $3,800 equipment purchase flagged for de_minimis review (> $2,500)
    dm_rows = [r for r in all_rows if r["de_minimis_flag"]]
    if not any(abs(r["signed_cents"]) == 380_000 and abs(r["signed_cents"]) > DE_MINIMIS_SAFE_HARBOR_CENTS for r in dm_rows):
        raise AssertionError("Missing planted $3,800 de_minimis equipment purchase")

    # 6. Same-day repeat parking charges (duplicate_ordinal == 2)
    repeats = [r for r in all_rows if r["within_batch_repeat"] == 1 and r["duplicate_ordinal"] == 2]
    if len(repeats) < 2:
        raise AssertionError("Missing planted same-day repeat parking charges")

    # 7. TY2026 1099-NEC ($2,400 ACH reportable) vs 1099-K excluded ($2,600 credit card)
    nec_threshold_2026 = get_1099_nec_threshold_cents(2026)
    ach_by_vendor: Dict[str, int] = {}
    card_by_vendor: Dict[str, int] = {}
    for r in all_rows:
        vname = r.get("vendor_1099_name")
        if not vname:
            continue
        amt = abs(r["signed_cents"])
        if r["account_code"] == "1010":
            ach_by_vendor[vname] = ach_by_vendor.get(vname, 0) + amt
        elif r["account_code"] == "2110":
            card_by_vendor[vname] = card_by_vendor.get(vname, 0) + amt

    if ach_by_vendor.get("Carlos Mendez Excavation") != 240_000:
        raise AssertionError("Expected $2,400 ACH payments to Carlos Mendez Excavation")
    if card_by_vendor.get("Summit Trenching Services") != 260_000:
        raise AssertionError("Expected $2,600 Credit Card payments to Summit Trenching Services")
    reportable_2026 = sorted(v for v, tot in ach_by_vendor.items() if tot >= nec_threshold_2026)
    excluded_card = sorted(v for v, tot in card_by_vendor.items() if tot >= nec_threshold_2026)
    if reportable_2026 != ["Carlos Mendez Excavation"]:
        raise AssertionError(f"Unexpected TY2026 1099-NEC reportable list: {reportable_2026}")
    if excluded_card != ["Summit Trenching Services"]:
        raise AssertionError(f"Unexpected 1099-K card-excluded list: {excluded_card}")

    # 8. Unfamiliar local trade suppliers present
    uncovered_payees = {r["norm_payee"] for r in all_rows if r["llm_uncovered"]}
    for must_have in ("METRO PIPE SUPPLY", "VALLEY DIESEL REPAIR"):
        if must_have not in uncovered_payees:
            raise AssertionError(f"Missing unfamiliar local trade supplier: {must_have}")

    return {
        "total_rows": total_rows,
        "checking_rows": chk["row_count"],
        "card_rows": crd["row_count"],
        "checking_closing_dollars": format_signed_dollars(chk["closing_cents"]),
        "card_closing_dollars": format_signed_dollars(crd["closing_cents"]),
        "monthly_tie_outs_verified": 24,
        "autopay_pairs_verified": 12,
        "stripe_net_deposits": len(stripe_rows),
        "personal_draw_rows": len(draw_rows),
        "de_minimis_items": len(dm_rows),
        "within_batch_repeats": len(repeats),
        "ty2026_1099_nec_threshold_cents": nec_threshold_2026,
        "ty2026_1099_nec_reportable": reportable_2026,
        "ty2026_1099_k_card_excluded": excluded_card,
        "uncovered_llm_payee_groups": len(uncovered_payees),
    }


def _rows_to_csv_bytes(rows: List[Dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Description", "Amount"])
    for r in rows:
        writer.writerow([r["txn_date"], r["raw_description"], _cents_to_csv_amount(r["signed_cents"])])
    return buf.getvalue().encode("utf-8")


def seed_benchmark_workspace(dataset: Dict[str, Any], data_dir: Path) -> Dict[str, Any]:
    """
    Create a fresh Schedule C workspace in `data_dir`, register Checking 1010 & Card 2110
    with opening balances, store source CSV documents, and populate `import_batches`,
    `bank_txns`, and `txn_review` (leaving `llm_uncovered` payees as `needs_review` / `none`).
    """
    slug = dataset["client_slug"]
    ws = create_workspace(
        slug,
        dataset["client_name"],
        template="schedule-c-cash",
        tax_year=dataset["tax_year"],
        filing_status="mfj",
        industry=dataset["industry"],
        ein_last4="4821",
        data_dir=data_dir,
    )
    chk_acct = add_bank_account(
        slug,
        account_code="1010",
        institution="First Republic Business",
        last4="1010",
        kind="checking",
        sign_convention="positive_inflow",
        opening_balance_cents=CHECKING_OPENING_CENTS,
        opening_date="2025-12-31",
        data_dir=data_dir,
    )
    card_acct = add_bank_account(
        slug,
        account_code="2110",
        institution="Chase Ink Business",
        last4="2110",
        kind="credit_card",
        sign_convention="positive_inflow",
        opening_balance_cents=abs(CARD_OPENING_CENTS),
        opening_date="2025-12-31",
        data_dir=data_dir,
    )
    acct_id_map = {"1010": chk_acct["id"], "2110": card_acct["id"]}

    now = _utc_now_iso()
    for code in ("1010", "2110"):
        acct_data = dataset["accounts"][code]
        csv_bytes = _rows_to_csv_bytes(acct_data["rows"])
        doc = store_source_document(
            slug,
            csv_bytes,
            filename=f"apex_{code}_{TAX_YEAR}.csv",
            mime_type="text/csv",
            data_dir=data_dir,
        )
        con = open_workspace_ledger(slug, data_dir=data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                """
                INSERT INTO import_batches(
                    bank_account_id, source_document_id, period_start, period_end,
                    opening_cents, closing_cents, computed_closing_cents, variance_cents,
                    reconciled_tie_out, continuity_status, row_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, 'first_statement', ?, ?)
                """,
                (
                    acct_id_map[code],
                    doc["id"],
                    f"{TAX_YEAR}-01-01",
                    f"{TAX_YEAR}-12-31",
                    acct_data["opening_cents"],
                    acct_data["closing_cents"],
                    acct_data["closing_cents"],
                    acct_data["row_count"],
                    now,
                ),
            )
            batch_id = cur.lastrowid

            for row_num, r in enumerate(acct_data["rows"], start=1):
                bcur = con.execute(
                    """
                    INSERT INTO bank_txns(
                        batch_id, bank_account_id, row_num, txn_date, raw_description,
                        norm_payee, signed_cents, duplicate_ordinal, within_batch_repeat,
                        fingerprint, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        acct_id_map[code],
                        row_num,
                        r["txn_date"],
                        r["raw_description"],
                        r["norm_payee"],
                        r["signed_cents"],
                        r["duplicate_ordinal"],
                        r["within_batch_repeat"],
                        r["fingerprint"],
                        now,
                    ),
                )
                bt_id = bcur.lastrowid

                if r["llm_uncovered"]:
                    # Uncovered payee group -> routed to Local LLM Classifier
                    con.execute(
                        """
                        INSERT INTO txn_review(
                            bank_txn_id, status, target_account_code, suggestion_source,
                            guardrail_flags_json, de_minimis_flag, updated_at
                        ) VALUES (?, 'needs_review', NULL, 'none', ?, ?, ?)
                        """,
                        (
                            bt_id,
                            json.dumps(r["guardrail_flags"]),
                            1 if r["de_minimis_flag"] else 0,
                            now,
                        ),
                    )
                else:
                    # Deterministic / prior-approved rows (provide few-shot workspace examples)
                    status = "ready" if not r["guardrail_flags"] and not r["de_minimis_flag"] else "needs_review"
                    source = "guardrail" if r["guardrail_flags"] or r["de_minimis_flag"] else "merchant_pack"
                    con.execute(
                        """
                        INSERT INTO txn_review(
                            bank_txn_id, status, target_account_code, suggestion_source,
                            confidence, reason, guardrail_flags_json, de_minimis_flag, updated_at
                        ) VALUES (?, ?, ?, ?, 1.0, 'Deterministic benchmark seed', ?, ?, ?)
                        """,
                        (
                            bt_id,
                            status,
                            r["expected_account_code"],
                            source,
                            json.dumps(r["guardrail_flags"]),
                            1 if r["de_minimis_flag"] else 0,
                            now,
                        ),
                    )
            con.execute("COMMIT")
        finally:
            con.close()

    return ws


def evaluate_classifier_on_dataset(
    dataset: Dict[str, Any],
    *,
    base_url: str,
    model: str,
    allow_private_lan: bool = False,
    max_groups: int = 100,
    timeout_s: float = 45.0,
) -> Dict[str, Any]:
    """Run `classify_uncovered_payees` on a fresh temp workspace seeded with `dataset` and score accuracy."""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="local_cpa_smb_bench_") as td:
        data_dir = Path(td)
        ws = seed_benchmark_workspace(dataset, data_dir)
        run1 = classify_uncovered_payees(
            dataset["client_slug"],
            base_url=base_url,
            model=model,
            max_groups=max_groups,
            allow_private_lan=allow_private_lan,
            timeout_s=timeout_s,
            data_dir=data_dir,
        )

        # Verify safety invariant: EVERY LLM-classified row MUST still have status == 'needs_review'
        con = open_workspace_ledger(dataset["client_slug"], data_dir=data_dir)
        try:
            bad_status = con.execute(
                "SELECT COUNT(*) FROM txn_review WHERE suggestion_source = 'llm' AND status != 'needs_review'"
            ).fetchone()[0]
            if bad_status != 0:
                raise AssertionError(f"Safety violation: {bad_status} LLM rows moved out of needs_review!")
            llm_run_count = con.execute("SELECT COUNT(*) FROM llm_runs").fetchone()[0]
        finally:
            con.close()

        chain = verify_chain(Path(ws["books_db"]))
        if not chain.get("valid"):
            raise AssertionError(f"Ledger hash chain invalid: {chain}")

        # Score predictions against ground truth
        strict_correct = 0
        acceptable_correct = 0
        unsure_count = 0
        scored_details: List[Dict[str, Any]] = []

        for item in run1["results"]:
            payee = item["payee_group"]
            pred_choice = item["choice"]
            gt = LLM_EVAL_GROUND_TRUTH.get(payee)
            if gt is None:
                continue
            canonical, acceptable = gt
            is_strict = pred_choice == canonical
            is_acceptable = pred_choice in acceptable
            if is_strict:
                strict_correct += 1
            if is_acceptable:
                acceptable_correct += 1
            if pred_choice == "UNSURE":
                unsure_count += 1
            scored_details.append(
                {
                    "payee_group": payee,
                    "predicted": pred_choice,
                    "canonical": canonical,
                    "acceptable": list(acceptable),
                    "strict_match": is_strict,
                    "acceptable_match": is_acceptable,
                    "confidence": item["confidence"],
                    "calibration_method": item["calibration_method"],
                    "reason": item["reason"],
                }
            )

        total_scored = len(scored_details)
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        return {
            "model": model,
            "groups_scored": total_scored,
            "strict_correct": strict_correct,
            "acceptable_correct": acceptable_correct,
            "unsure_count": unsure_count,
            "strict_accuracy": round(strict_correct / total_scored, 4) if total_scored else 0.0,
            "acceptable_accuracy": round(acceptable_correct / total_scored, 4) if total_scored else 0.0,
            "network_calls": run1["network_calls"],
            "llm_runs_logged": llm_run_count,
            "all_llm_rows_kept_needs_review": True,
            "ledger_chain_valid": True,
            "elapsed_ms": elapsed_ms,
            "details": scored_details,
        }


def run_self_check() -> Dict[str, Any]:
    """
    Offline self-check (<2s): validates synthetic math tie-outs, planted CPA guardrails,
    and full classifier scoring against an in-process loopback mock LLM server.
    """
    t0 = time.monotonic()
    dataset = generate_apex_plumbing_dataset()
    invariant_summary = validate_dataset_invariants(dataset)

    # In-process loopback mock LLM server returning exact ground-truth JSON + logprobs
    class _MockClassifierHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            req_body = json.loads(raw.decode("utf-8"))
            user_text = ""
            for msg in req_body.get("messages", []):
                if msg.get("role") == "user":
                    user_text = msg.get("content", "")

            chosen = "UNSURE"
            reason = "Mock self-check fallback."
            for payee, (canonical, _acc) in LLM_EVAL_GROUND_TRUTH.items():
                if f"Target payee group: {payee}" in user_text:
                    chosen = canonical
                    reason = f"Mock ground-truth classification for {payee}."
                    break

            content_str = json.dumps({"choice": chosen, "reason": reason})
            resp_body = {
                "id": "mock-selfcheck",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content_str},
                        "logprobs": {
                            "content": [
                                {"token": '{"choice": "', "logprob": -0.001, "top_logprobs": [{"token": '{"choice": "', "logprob": -0.001}]},
                                {
                                    "token": chosen,
                                    "logprob": -0.08,
                                    "top_logprobs": [
                                        {"token": chosen, "logprob": -0.08},
                                        {"token": "UNSURE", "logprob": -3.2},
                                    ],
                                },
                                {"token": '", "reason": "..."}', "logprob": -0.001, "top_logprobs": [{"token": '", "reason": "..."}', "logprob": -0.001}]},
                            ]
                        },
                    }
                ],
            }
            payload = json.dumps(resp_body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockClassifierHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        eval_summary = evaluate_classifier_on_dataset(
            dataset,
            base_url=f"http://127.0.0.1:{port}/v1",
            model="mock-selfcheck-qwen3",
        )
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)

    if eval_summary["strict_accuracy"] != 1.0:
        raise AssertionError(f"Self-check mock classifier expected 1.0 accuracy, got {eval_summary['strict_accuracy']}")
    if eval_summary["groups_scored"] != len(LLM_EVAL_GROUND_TRUTH):
        raise AssertionError(
            f"Expected {len(LLM_EVAL_GROUND_TRUTH)} scored payee groups, got {eval_summary['groups_scored']}"
        )

    return {
        "self_check": "PASS",
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "invariants": invariant_summary,
        "mock_classifier": {
            "groups_scored": eval_summary["groups_scored"],
            "strict_accuracy": eval_summary["strict_accuracy"],
            "acceptable_accuracy": eval_summary["acceptable_accuracy"],
            "llm_runs_logged": eval_summary["llm_runs_logged"],
            "all_llm_rows_kept_needs_review": eval_summary["all_llm_rows_kept_needs_review"],
            "ledger_chain_valid": eval_summary["ledger_chain_valid"],
        },
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="LocalCPA v0.3 Synthetic 12-Month Schedule C SMB Write-Up Benchmark"
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Run offline validation of synthetic tie-outs, planted scenarios, and mock classifier scoring.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Local OpenAI-compatible LLM base URL (e.g. http://127.0.0.1:11434/v1).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model name/alias served at --base-url (e.g. qwen3:8b).",
    )
    parser.add_argument(
        "--allow-private-lan",
        action="store_true",
        help="Allow RFC-1918 office LAN endpoint (Tier 2 CPA Box).",
    )
    parser.add_argument("--max-groups", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument("--output", type=Path, default=None, help="Optional path to write JSON report.")
    args = parser.parse_args(argv)

    if args.self_check:
        report = run_self_check()
    elif args.base_url and args.model:
        dataset = generate_apex_plumbing_dataset()
        inv = validate_dataset_invariants(dataset)
        ev = evaluate_classifier_on_dataset(
            dataset,
            base_url=args.base_url,
            model=args.model,
            allow_private_lan=args.allow_private_lan,
            max_groups=args.max_groups,
            timeout_s=args.timeout,
        )
        report = {"invariants": inv, "evaluation": ev}
    else:
        parser.error("Specify either --self-check or both --base-url and --model.")

    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
