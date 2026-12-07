"""
Form 1099-NEC Prep Worksheet, W-9 Chase List, and Ask-Client Exporter for LocalCPA v0.3+.

- Exact integer-cent arithmetic (zero float math on money or thresholds)
- Year-keyed statutory thresholds via `tax_tables.py` ($600 TY2025 vs. $2,000 TY2026 OBBBA)
- Excludes credit-card & TPSO payments (`IRC § 6050W` Form 1099-K rail) while including
  checking/savings ACH, Zelle, wire, check, and cash payments
- Applies entity exemptions (`c_corp`, `s_corp`, `nonprofit_gov`) with statutory
  legal/medical override (`IRC § 6045(f)` / `§ 6041`)
- Formula-injection-safe CSV exports (`_csv_safe_cell`) and clean Markdown client tables
- Strictly read-only ledger access with pre-v0.3 legacy safety (`has_smb_schema`)
"""
from __future__ import annotations

import csv
import io
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from .ledger import _csv_safe_cell, from_cents
from .primitives import fmt_money
from .reports import _open_ro
from .schema_smb import has_smb_schema
from .tax_tables import (
    TAX_AUTHORITIES,
    get_1099_k_threshold,
    get_1099_nec_threshold_cents,
)

_EXPENSE_TYPES = frozenset({"EXPENSE", "EXPENDITURE", "OFU"})
_CORPORATE_CLASSES = frozenset({"c_corp", "s_corp"})
_RENT_WORD_RE = re.compile(r"\bRENTS?\b", re.IGNORECASE)
_MEDICAL_WORD_RE = re.compile(
    r"\b(?:MEDICAL|HEALTH(?:\s*CARE)?|HEALTHCARE|CLINIC|DENTAL|DENTIST|DOCTOR|PHYSICIAN|HOSPITAL|LABS?|LABORATOR(?:Y|IES)|PHARMACY|THERAPY|CHIROPRACT(?:IC|OR)?|OPTOMETR(?:Y|IST)?)\b",
    re.IGNORECASE,
)
_LEGAL_WORD_RE = re.compile(
    r"\b(?:LEGAL|LAW\s+FIRM|LAW\s+OFFICE|ATTORNEY|COUNSEL|ESQ)\b",
    re.IGNORECASE,
)


def _classify_1099_form_and_box(
    accounts: Set[str],
    account_meta: Dict[str, Dict[str, str]],
    *,
    is_legal_or_medical: bool = False,
    tax_classification: str = "",
    vendor_name: str = "",
    vendor_notes: str = "",
) -> Tuple[str, str]:
    """
    Classify a 1099-tracked vendor or unmapped payee into Form 1099-NEC vs. Form 1099-MISC
    and the corresponding IRS box label:
      - Rent accounts (e.g., Schedule C 6201/6202, S-Corp 6110, Partnership 6130) -> 1099-MISC Box 1 (Rents)
      - Medical & health care payments (is_legal_or_medical=1 with medical/health/clinic/doctor/
        dental/hospital/lab/pharmacy keywords in vendor name, notes, or account name) -> 1099-MISC Box 6 (Medical & Health Care)
      - Legal services (is_legal_or_medical=1 without medical keywords) -> 1099-NEC Box 1 (Nonemployee Compensation — Legal Services)
      - Nonemployee compensation -> 1099-NEC Box 1 (Nonemployee Compensation)
    """
    acct_names: List[str] = []
    for acode in accounts:
        ameta = account_meta.get(acode)
        if ameta is not None:
            aname = str(ameta.get("name") or "")
            acct_names.append(aname)
            if _RENT_WORD_RE.search(aname):
                return ("1099-MISC", "Box 1 (Rents)")
        elif acode in {"6201", "6202"}:
            return ("1099-MISC", "Box 1 (Rents)")

    if is_legal_or_medical:
        v_text = f"{vendor_name} {vendor_notes} {' '.join(acct_names)}"
        if _MEDICAL_WORD_RE.search(v_text):
            return ("1099-MISC", "Box 6 (Medical & Health Care)")
        return ("1099-NEC", "Box 1 (Nonemployee Compensation — Legal Services)")

    return ("1099-NEC", "Box 1 (Nonemployee Compensation)")


def _fmt_cents(cents: int) -> str:
    return fmt_money(Decimal(cents) / Decimal("100"))


def _md_escape(val: Any) -> str:
    s = str(val if val is not None else "")
    return s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "\\|").strip()


def _is_credit_card_account(
    account_code: str,
    bank_kind_by_code: Dict[str, str],
    account_meta: Dict[str, Dict[str, str]],
) -> bool:
    if account_code in bank_kind_by_code:
        return bank_kind_by_code[account_code] == "credit_card"
    meta = account_meta.get(account_code)
    if not meta:
        return False
    if meta["acct_type"] != "LIABILITY":
        return False
    name_low = meta["name"].lower()
    if "credit card" in name_low or "credit_card" in name_low:
        return True
    if account_code.isdigit() and 2110 <= int(account_code) <= 2190:
        return True
    return False


def _evaluate_entity_exemption(
    tax_classification: str,
    is_legal_or_medical: int,
) -> tuple[bool, str]:
    cls = str(tax_classification or "unknown").strip().lower()
    if cls == "tpso_card":
        return True, "TPSO / payment card network (Form 1099-K rail per IRC § 6050W)"
    if cls == "nonprofit_gov":
        return True, "Tax-exempt nonprofit or government entity"
    if cls in _CORPORATE_CLASSES:
        if int(is_legal_or_medical) == 1:
            return (
                False,
                "Corporate exemption overridden: legal/medical payments are reportable (IRC § 6045(f) / § 6041)",
            )
        label = "S-Corp" if cls == "s_corp" else "C-Corp"
        return True, f"{label} exempt (non-legal, non-medical)"
    return False, ""


def compute_1099_nec_worksheet(
    slug: Union[str, Path],
    *,
    tax_year: int = 2026,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Compute the Form 1099-NEC Prep Worksheet & W-9 Chase List for `tax_year`.

    Scans non-reversed posted `journal_entries` in `tax_year` hitting expense accounts
    where `account_tax_map.track_1099 = 1` (or linked directly to a vendor), splits
    payments into reportable rails (checking/savings/ACH/Zelle/check/cash) vs.
    excluded card/TPSO rails (`IRC § 6050W`), applies entity exemptions + legal/medical
    override, and surfaces unmapped payees + missing W-9 chase items.
    """
    threshold_cents = get_1099_nec_threshold_cents(tax_year)
    approaching_threshold_cents = threshold_cents // 2
    k_threshold_cents, k_txn_count = get_1099_k_threshold(tax_year)
    authority = TAX_AUTHORITIES.get(f"1099_nec_{tax_year}", TAX_AUTHORITIES["1099_nec_2026"])

    start_date = f"{tax_year}-01-01"
    end_date = f"{tax_year}-12-31"

    con, db_path, resolved_slug = _open_ro(slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        if not smb:
            return {
                "notice": "1099-NEC Prep Worksheet & W-9 Chase List — Not an IRS e-Filing",
                "slug": resolved_slug,
                "db_path": str(db_path),
                "tax_year": tax_year,
                "has_smb_schema": False,
                "threshold_cents": threshold_cents,
                "threshold_amount": from_cents(threshold_cents),
                "threshold_formatted": _fmt_cents(threshold_cents),
                "approaching_threshold_cents": approaching_threshold_cents,
                "approaching_threshold_formatted": _fmt_cents(approaching_threshold_cents),
                "k_1099_threshold_cents": k_threshold_cents,
                "k_1099_txn_threshold": k_txn_count,
                "authority": authority,
                "k_1099_authority": TAX_AUTHORITIES["1099_k"],
                "vendors": [],
                "reportable_vendors": [],
                "w9_chase_list": [],
                "unmapped_payees": [],
                "summary": {
                    "total_vendors_paid": 0,
                    "requires_1099_nec_count": 0,
                    "w9_chase_count": 0,
                    "unmapped_payees_count": 0,
                    "total_reportable_rail_cents": 0,
                    "total_reportable_rail_formatted": "$0.00",
                    "total_excluded_card_or_tpso_cents": 0,
                    "total_excluded_card_or_tpso_formatted": "$0.00",
                },
            }

        account_meta: Dict[str, Dict[str, str]] = {
            r["code"]: {"name": r["name"], "acct_type": r["acct_type"]}
            for r in con.execute("SELECT code, name, acct_type FROM accounts").fetchall()
        }
        bank_kind_by_code: Dict[str, str] = {
            r["account_code"]: r["kind"]
            for r in con.execute("SELECT account_code, kind FROM bank_accounts").fetchall()
        }
        track_1099_accounts: Set[str] = {
            r["account_code"]
            for r in con.execute(
                "SELECT account_code FROM account_tax_map WHERE track_1099 = 1"
            ).fetchall()
        }
        vendors_by_id: Dict[int, Dict[str, Any]] = {
            int(r["id"]): dict(r)
            for r in con.execute(
                """
                SELECT id, name, tax_classification, w9_status, w9_document_id,
                       tin_last4, is_legal_or_medical, default_account_code, notes
                FROM vendors
                """
            ).fetchall()
        }
        alias_to_vendor: Dict[str, int] = {
            str(r["norm_payee"]).strip().upper(): int(r["vendor_id"])
            for r in con.execute("SELECT norm_payee, vendor_id FROM payee_aliases").fetchall()
        }

        # Non-reversed posted JEs within tax_year
        entries = con.execute(
            """
            SELECT je.id, je.entry_date, je.description, je.reference
            FROM journal_entries je
            WHERE je.entry_date >= ? AND je.entry_date <= ?
              AND je.reverses_entry_id IS NULL
              AND je.id NOT IN (
                  SELECT reverses_entry_id FROM journal_entries
                  WHERE reverses_entry_id IS NOT NULL
              )
            ORDER BY je.entry_date ASC, je.id ASC
            """,
            (start_date, end_date),
        ).fetchall()

        entry_ids = [int(e["id"]) for e in entries]
        lines_by_entry: Dict[int, List[Dict[str, Any]]] = {}
        links_by_entry: Dict[int, List[Dict[str, Any]]] = {}

        for i in range(0, len(entry_ids), 500):
            chunk = entry_ids[i : i + 500]
            ph = ",".join("?" for _ in chunk)

            for lr in con.execute(
                f"""
                SELECT entry_id, account_code, debit_cents, credit_cents, memo
                FROM journal_lines
                WHERE entry_id IN ({ph})
                ORDER BY id ASC
                """,
                chunk,
            ).fetchall():
                lines_by_entry.setdefault(int(lr["entry_id"]), []).append(dict(lr))

            for elr in con.execute(
                f"""
                SELECT el.entry_id, el.bank_txn_id, el.vendor_id, el.link_type,
                       bt.norm_payee, bt.raw_description, bt.bank_account_id,
                       ba.kind AS bank_kind, ba.account_code AS bank_account_code,
                       tr.vendor_id AS review_vendor_id, tr.splits_json
                FROM entry_links el
                LEFT JOIN bank_txns bt ON bt.id = el.bank_txn_id
                LEFT JOIN bank_accounts ba ON ba.id = bt.bank_account_id
                LEFT JOIN txn_review tr ON tr.bank_txn_id = el.bank_txn_id
                WHERE el.entry_id IN ({ph})
                ORDER BY el.id ASC
                """,
                chunk,
            ).fetchall():
                links_by_entry.setdefault(int(elr["entry_id"]), []).append(dict(elr))

        unposted_stats = con.execute(
            """
            SELECT
                COUNT(*) AS total_unposted,
                SUM(CASE WHEN tr.vendor_id IS NOT NULL THEN 1 ELSE 0 END) AS vendor_linked_unposted
            FROM txn_review tr
            JOIN bank_txns bt ON bt.id = tr.bank_txn_id
            WHERE tr.status IN ('needs_review', 'ready', 'ask_client')
              AND bt.txn_date >= ? AND bt.txn_date <= ?
            """,
            (start_date, end_date),
        ).fetchone()
        unposted_review_count = int(unposted_stats["total_unposted"] or 0) if unposted_stats else 0
        unposted_vendor_count = int(unposted_stats["vendor_linked_unposted"] or 0) if unposted_stats else 0
    finally:
        con.close()

    # Aggregate payments by vendor_id and by unmapped payee
    vendor_aggs: Dict[int, Dict[str, Any]] = {}
    unmapped_aggs: Dict[str, Dict[str, Any]] = {}

    for e in entries:
        eid = int(e["id"])
        jlines = lines_by_entry.get(eid, [])
        elinks = links_by_entry.get(eid, [])
        if not jlines:
            continue

        # Resolve vendor_id from entry_links -> txn_review -> payee_aliases
        vendor_id: Optional[int] = None
        norm_payee = ""
        raw_desc = ""
        linked_bank_kinds: Set[str] = set()
        is_reclass_entry = any(str(lk.get("link_type") or "") == "reclass" for lk in elinks) or str(
            e["reference"] or ""
        ).startswith("RECLASS:")
        is_split_entry = any(str(lk.get("link_type") or "") == "bank_split" for lk in elinks)
        raw_splits_json = ""

        for lk in elinks:
            if vendor_id is None and lk["vendor_id"] is not None:
                vendor_id = int(lk["vendor_id"])
            if vendor_id is None and lk["review_vendor_id"] is not None:
                vendor_id = int(lk["review_vendor_id"])
            if not norm_payee and lk["norm_payee"]:
                norm_payee = str(lk["norm_payee"]).strip()
            if not raw_desc and lk["raw_description"]:
                raw_desc = str(lk["raw_description"]).strip()
            if lk["bank_kind"]:
                linked_bank_kinds.add(str(lk["bank_kind"]))
            if not raw_splits_json and lk.get("splits_json"):
                raw_splits_json = str(lk["splits_json"])

        def _resolve_canonical_vendor(vid: Optional[int], fallback_payee: str = "") -> Optional[int]:
            """Roll up aliased payees and merged vendor records to their canonical vendor_id via `payee_aliases`."""
            if vid is not None and vid in vendors_by_id:
                vname_u = str(vendors_by_id[vid]["name"] or "").strip().upper()
                if vname_u in alias_to_vendor:
                    mapped_vid = alias_to_vendor[vname_u]
                    if mapped_vid in vendors_by_id:
                        return mapped_vid
                return vid
            if fallback_payee:
                fp_u = fallback_payee.strip().upper()
                if fp_u in alias_to_vendor and alias_to_vendor[fp_u] in vendors_by_id:
                    return alias_to_vendor[fp_u]
            return vid

        if vendor_id is None:
            for candidate in (norm_payee, raw_desc, str(e["description"] or "").strip()):
                resolved_vid = _resolve_canonical_vendor(None, candidate)
                if resolved_vid is not None:
                    vendor_id = resolved_vid
                    break
        else:
            vendor_id = _resolve_canonical_vendor(vendor_id, norm_payee)

        # Determine payment rail once per entry: credit card / TPSO vs. reportable checking/savings/cash
        card_credit_cents = 0
        non_card_credit_cents = 0
        if not is_reclass_entry:
            for ln in jlines:
                cc = int(ln["credit_cents"])
                if cc <= 0:
                    continue
                acode = ln["account_code"]
                if _is_credit_card_account(acode, bank_kind_by_code, account_meta):
                    card_credit_cents += cc
                else:
                    non_card_credit_cents += cc

        def _allocate_rail(exp_cents: int, target_vid: Optional[int]) -> Tuple[int, int]:
            v_is_tpso = (
                target_vid is not None
                and target_vid in vendors_by_id
                and str(vendors_by_id[target_vid]["tax_classification"]).lower() == "tpso_card"
            )
            if v_is_tpso:
                return exp_cents, 0
            if "credit_card" in linked_bank_kinds and not (linked_bank_kinds - {"credit_card"}):
                return exp_cents, 0
            if card_credit_cents > 0 and non_card_credit_cents == 0:
                return exp_cents, 0
            if card_credit_cents > 0 and non_card_credit_cents > 0:
                sign = 1 if exp_cents >= 0 else -1
                abs_exp = abs(exp_cents)
                card_share = min(abs_exp, card_credit_cents)
                return sign * card_share, sign * (abs_exp - card_share)
            return 0, exp_cents

        def _record_bucket(target_vid: Optional[int], exp_cents: int, accts: Set[str]) -> None:
            if exp_cents == 0:
                return
            c_cents, r_cents = _allocate_rail(exp_cents, target_vid)
            if target_vid is not None and target_vid in vendors_by_id:
                agg = vendor_aggs.setdefault(
                    target_vid,
                    {
                        "reportable_rail_cents": 0,
                        "excluded_card_or_tpso_cents": 0,
                        "entry_ids": set(),
                        "accounts": set(),
                    },
                )
                agg["reportable_rail_cents"] += r_cents
                agg["excluded_card_or_tpso_cents"] += c_cents
                agg["entry_ids"].add(eid)
                agg["accounts"].update(accts)
            else:
                payee_label = norm_payee or raw_desc or str(e["description"]).strip() or f"Entry #{eid}"
                payee_key = payee_label.upper()
                uagg = unmapped_aggs.setdefault(
                    payee_key,
                    {
                        "payee": payee_label,
                        "reportable_rail_cents": 0,
                        "excluded_card_or_tpso_cents": 0,
                        "entry_ids": set(),
                        "accounts": set(),
                    },
                )
                uagg["reportable_rail_cents"] += r_cents
                uagg["excluded_card_or_tpso_cents"] += c_cents
                uagg["entry_ids"].add(eid)
                uagg["accounts"].update(accts)

        # Multi-line split entries with structured `splits_json`: attribute each split line to its own vendor/account
        if is_split_entry and raw_splits_json and raw_splits_json != "[]":
            try:
                parsed_splits = json.loads(raw_splits_json)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed_splits = None
            if isinstance(parsed_splits, list) and parsed_splits:
                any_line_vendor = any(sp.get("vendor_id") is not None for sp in parsed_splits if isinstance(sp, dict))
                for sp in parsed_splits:
                    if not isinstance(sp, dict):
                        continue
                    sp_acct = str(sp.get("account_code") or "")
                    ameta = account_meta.get(sp_acct)
                    if not ameta or ameta["acct_type"] not in _EXPENSE_TYPES:
                        continue
                    sp_vid = int(sp["vendor_id"]) if sp.get("vendor_id") is not None else (None if any_line_vendor else vendor_id)
                    sp_vid = _resolve_canonical_vendor(sp_vid)
                    is_tracked = sp_acct in track_1099_accounts
                    if not is_tracked and sp_vid is None:
                        continue
                    # In splits_json, signed_cents < 0 is a bank outflow (positive expense debit)
                    sp_exp_cents = -int(sp.get("signed_cents") or 0)
                    if sp_exp_cents != 0:
                        _record_bucket(sp_vid, sp_exp_cents, {sp_acct})
                continue

        # Select qualifying expense lines:
        #   - On reclass entries (`DR to_acct / CR from_acct`), ONLY `track_1099 = 1` lines qualify
        #     so reclassing between tracked (6110) and untracked (6220) accounts never cancels to $0!
        #   - On normal payment entries, any `track_1099 = 1` line OR any expense line explicitly linked to a vendor.
        qualifying_expense_cents = 0
        qualifying_accounts: Set[str] = set()
        for ln in jlines:
            acode = ln["account_code"]
            ameta = account_meta.get(acode)
            if not ameta or ameta["acct_type"] not in _EXPENSE_TYPES:
                continue
            is_tracked = acode in track_1099_accounts
            if is_reclass_entry:
                if not is_tracked:
                    continue
            elif not is_tracked and vendor_id is None:
                continue
            net_exp = int(ln["debit_cents"]) - int(ln["credit_cents"])
            if net_exp != 0:
                qualifying_expense_cents += net_exp
                qualifying_accounts.add(acode)

        if qualifying_expense_cents == 0:
            continue

        _record_bucket(vendor_id, qualifying_expense_cents, qualifying_accounts)

    vendor_rows: List[Dict[str, Any]] = []
    w9_chase_list: List[Dict[str, Any]] = []

    for vid, agg in vendor_aggs.items():
        v = vendors_by_id[vid]
        rep_cents = int(agg["reportable_rail_cents"])
        excl_cents = int(agg["excluded_card_or_tpso_cents"])
        tot_cents = rep_cents + excl_cents
        is_exempt, exempt_reason = _evaluate_entity_exemption(
            v["tax_classification"], int(v["is_legal_or_medical"])
        )

        requires_1099 = (not is_exempt) and (rep_cents >= threshold_cents)
        approaching = (not is_exempt) and (not requires_1099) and (rep_cents >= approaching_threshold_cents)
        w9_status = str(v["w9_status"]).strip().lower()
        w9_action_needed = (
            (not is_exempt)
            and (w9_status != "received")
            and (rep_cents >= approaching_threshold_cents)
        )
        form_type, form_box = _classify_1099_form_and_box(
            agg["accounts"],
            account_meta,
            is_legal_or_medical=bool(int(v["is_legal_or_medical"])),
            tax_classification=str(v["tax_classification"] or ""),
            vendor_name=str(v["name"] or ""),
            vendor_notes=str(v.get("notes") or ""),
        )

        row_dict = {
            "vendor_id": vid,
            "vendor_name": v["name"],
            "tax_classification": v["tax_classification"],
            "is_legal_or_medical": bool(int(v["is_legal_or_medical"])),
            "form_type": form_type,
            "form_box": form_box,
            "w9_status": w9_status,
            "tin_last4": v["tin_last4"],
            "is_exempt": is_exempt,
            "exempt_reason": exempt_reason,
            "reportable_rail_cents": rep_cents,
            "reportable_rail_amount": from_cents(rep_cents),
            "reportable_rail_formatted": _fmt_cents(rep_cents),
            "excluded_card_or_tpso_cents": excl_cents,
            "excluded_card_or_tpso_amount": from_cents(excl_cents),
            "excluded_card_or_tpso_formatted": _fmt_cents(excl_cents),
            "total_paid_cents": tot_cents,
            "total_paid_amount": from_cents(tot_cents),
            "total_paid_formatted": _fmt_cents(tot_cents),
            "requires_1099_nec": requires_1099,
            "approaching_threshold": approaching,
            "w9_action_needed": w9_action_needed,
            "entry_count": len(agg["entry_ids"]),
            "accounts": sorted(agg["accounts"]),
        }
        vendor_rows.append(row_dict)

        if w9_action_needed:
            w9_chase_list.append(
                {
                    "vendor_id": vid,
                    "vendor_name": v["name"],
                    "tax_classification": v["tax_classification"],
                    "is_legal_or_medical": bool(int(v["is_legal_or_medical"])),
                    "form_type": form_type,
                    "form_box": form_box,
                    "w9_status": w9_status,
                    "tin_last4": v["tin_last4"],
                    "reportable_rail_cents": rep_cents,
                    "reportable_rail_amount": from_cents(rep_cents),
                    "reportable_rail_formatted": _fmt_cents(rep_cents),
                    "exceeds_threshold": requires_1099,
                    "priority": "HIGH" if requires_1099 else "MEDIUM",
                    "reason": (
                        f"Reportable payments ({_fmt_cents(rep_cents)}) meet/exceed TY{tax_year} "
                        f"1099-NEC threshold ({_fmt_cents(threshold_cents)}); W-9 status is '{w9_status}'."
                        if requires_1099
                        else f"Reportable payments ({_fmt_cents(rep_cents)}) are >= 50% of TY{tax_year} "
                        f"1099-NEC threshold ({_fmt_cents(threshold_cents)}); collect W-9 proactively (status: '{w9_status}')."
                    ),
                }
            )

    vendor_rows.sort(
        key=lambda r: (
            not r["requires_1099_nec"],
            -r["reportable_rail_cents"],
            r["vendor_name"].lower(),
        )
    )
    w9_chase_list.sort(
        key=lambda r: (
            0 if r["priority"] == "HIGH" else 1,
            -r["reportable_rail_cents"],
            r["vendor_name"].lower(),
        )
    )

    unmapped_rows: List[Dict[str, Any]] = []
    for uagg in unmapped_aggs.values():
        rep_cents = int(uagg["reportable_rail_cents"])
        excl_cents = int(uagg["excluded_card_or_tpso_cents"])
        tot_cents = rep_cents + excl_cents
        u_form_type, u_form_box = _classify_1099_form_and_box(
            uagg["accounts"],
            account_meta,
            vendor_name=str(uagg["payee"] or ""),
        )
        unmapped_rows.append(
            {
                "payee": uagg["payee"],
                "form_type": u_form_type,
                "form_box": u_form_box,
                "reportable_rail_cents": rep_cents,
                "reportable_rail_amount": from_cents(rep_cents),
                "reportable_rail_formatted": _fmt_cents(rep_cents),
                "excluded_card_or_tpso_cents": excl_cents,
                "excluded_card_or_tpso_amount": from_cents(excl_cents),
                "excluded_card_or_tpso_formatted": _fmt_cents(excl_cents),
                "total_paid_cents": tot_cents,
                "total_paid_amount": from_cents(tot_cents),
                "total_paid_formatted": _fmt_cents(tot_cents),
                "exceeds_threshold": rep_cents >= threshold_cents,
                "approaching_threshold": approaching_threshold_cents <= rep_cents < threshold_cents,
                "entry_count": len(uagg["entry_ids"]),
                "accounts": sorted(uagg["accounts"]),
                "note": "Unmapped payee on 1099-tracked expense account; link to a vendor and collect Form W-9.",
            }
        )
    unmapped_rows.sort(key=lambda r: (-r["reportable_rail_cents"], r["payee"].lower()))

    reportable_vendors = [r for r in vendor_rows if r["requires_1099_nec"]]
    tot_rep = sum(r["reportable_rail_cents"] for r in vendor_rows) + sum(
        r["reportable_rail_cents"] for r in unmapped_rows
    )
    tot_excl = sum(r["excluded_card_or_tpso_cents"] for r in vendor_rows) + sum(
        r["excluded_card_or_tpso_cents"] for r in unmapped_rows
    )

    return {
        "notice": "1099-NEC Prep Worksheet & W-9 Chase List — Not an IRS e-Filing",
        "slug": resolved_slug,
        "db_path": str(db_path),
        "tax_year": tax_year,
        "has_smb_schema": True,
        "threshold_cents": threshold_cents,
        "threshold_amount": from_cents(threshold_cents),
        "threshold_formatted": _fmt_cents(threshold_cents),
        "approaching_threshold_cents": approaching_threshold_cents,
        "approaching_threshold_formatted": _fmt_cents(approaching_threshold_cents),
        "k_1099_threshold_cents": k_threshold_cents,
        "k_1099_txn_threshold": k_txn_count,
        "authority": authority,
        "k_1099_authority": TAX_AUTHORITIES["1099_k"],
        "vendors": vendor_rows,
        "reportable_vendors": reportable_vendors,
        "w9_chase_list": w9_chase_list,
        "unmapped_payees": unmapped_rows,
        "summary": {
            "total_vendors_paid": len(vendor_rows),
            "requires_1099_nec_count": len(reportable_vendors),
            "w9_chase_count": len(w9_chase_list),
            "unmapped_payees_count": len(unmapped_rows),
            "total_reportable_rail_cents": tot_rep,
            "total_reportable_rail_amount": from_cents(tot_rep),
            "total_reportable_rail_formatted": _fmt_cents(tot_rep),
            "total_excluded_card_or_tpso_cents": tot_excl,
            "total_excluded_card_or_tpso_amount": from_cents(tot_excl),
            "total_excluded_card_or_tpso_formatted": _fmt_cents(tot_excl),
            "unposted_review_txns_count": unposted_review_count,
            "unposted_vendor_linked_count": unposted_vendor_count,
            "scope_note": (
                f"1099-NEC worksheet reflects posted ledger entries only; {unposted_review_count} unposted "
                f"transaction(s) ({unposted_vendor_count} linked to vendors) remain in review for TY{tax_year}."
                if unposted_review_count > 0
                else ""
            ),
        },
    }


def export_ask_client_sheet(
    slug: Union[str, Path],
    *,
    fmt: str = "markdown",
    data_dir: Optional[Path] = None,
) -> str:
    """
    Export all `txn_review.status == 'ask_client'` items as either:
      - `fmt="markdown"` (or `"md"`): clean client-facing Markdown table
      - `fmt="csv"`: formula-injection-safe CSV using `_csv_safe_cell`
    """
    fmt_clean = str(fmt).strip().lower()
    if fmt_clean not in {"markdown", "md", "csv"}:
        raise ValueError(f"Unsupported format {fmt!r}. Choose 'markdown' or 'csv'.")

    con, _db_path, resolved_slug = _open_ro(slug, data_dir=data_dir)
    try:
        smb = has_smb_schema(con)
        rows = []
        display_name = resolved_slug or "Client"
        if smb:
            meta_row = con.execute(
                "SELECT value FROM ext_meta WHERE key = 'display_name'"
            ).fetchone()
            if meta_row and meta_row["value"]:
                display_name = str(meta_row["value"])

            rows = con.execute(
                """
                SELECT bt.id AS bank_txn_id,
                       bt.txn_date,
                       ba.account_code,
                       ba.institution,
                       ba.last4,
                       a.name AS account_name,
                       bt.raw_description,
                       bt.norm_payee,
                       bt.signed_cents,
                       tr.target_account_code,
                       tr.client_question,
                       tr.client_answer
                FROM txn_review tr
                JOIN bank_txns bt ON bt.id = tr.bank_txn_id
                JOIN bank_accounts ba ON ba.id = bt.bank_account_id
                JOIN accounts a ON a.code = ba.account_code
                WHERE tr.status = 'ask_client'
                ORDER BY bt.txn_date ASC, bt.id ASC
                """
            ).fetchall()
    finally:
        con.close()

    def _acct_label(r: Any) -> str:
        inst = str(r["institution"] or "").strip()
        last4 = str(r["last4"] or "").strip()
        if inst and last4:
            return f"{r['account_code']} {inst} (..{last4})"
        if inst:
            return f"{r['account_code']} {inst}"
        return f"{r['account_code']} {r['account_name']}"

    def _payee_label(r: Any) -> str:
        np = str(r["norm_payee"] or "").strip()
        rd = str(r["raw_description"] or "").strip()
        if np and rd and np.lower() != rd.lower():
            return f"{np} ({rd})"
        return rd or np

    if fmt_clean == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "bank_txn_id",
                "staged_id",
                "date",
                "account",
                "payee_key",
                "payee_or_description",
                "raw_description",
                "amount",
                "cpa_question",
                "suggested_account_hint",
                "client_answer",
                "your_answer",
            ]
        )
        for r in rows:
            ans_cell = _csv_safe_cell(r["client_answer"])
            writer.writerow(
                [
                    int(r["bank_txn_id"]),
                    int(r["bank_txn_id"]),
                    r["txn_date"],
                    _csv_safe_cell(_acct_label(r)),
                    _csv_safe_cell(r["norm_payee"]),
                    _csv_safe_cell(_payee_label(r)),
                    _csv_safe_cell(r["raw_description"]),
                    f"{from_cents(int(r['signed_cents'])):.2f}",
                    _csv_safe_cell(r["client_question"]),
                    _csv_safe_cell(r["target_account_code"] or ""),
                    ans_cell,
                    ans_cell,
                ]
            )
        return buf.getvalue()

    # Markdown client-facing table
    md_lines = [
        f"# Open Client Questions — {_md_escape(display_name)}",
        "",
    ]
    if not rows:
        md_lines.append("No open client questions (`ask_client` items = 0).")
        return "\n".join(md_lines) + "\n"

    md_lines.extend(
        [
            f"Please review the **{len(rows)}** item(s) below and fill in the **Your Answer** column so we can finalize your books and tax return.",
            "",
            "| Date | Account | Payee / Bank Description | Amount | CPA Question | Your Answer |",
            "|---|---|---|---:|---|---|",
        ]
    )
    for r in rows:
        md_lines.append(
            f"| {_md_escape(r['txn_date'])} "
            f"| {_md_escape(_acct_label(r))} "
            f"| {_md_escape(_payee_label(r))} "
            f"| {_fmt_cents(int(r['signed_cents']))} "
            f"| {_md_escape(r['client_question'])} "
            f"| {_md_escape(r['client_answer'])} |"
        )
    return "\n".join(md_lines) + "\n"
