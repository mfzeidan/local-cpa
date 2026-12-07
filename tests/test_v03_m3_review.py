import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from local_cpa.ledger import (
    _utc_now_iso,
    trial_balance,
    verify_chain,
)
from local_cpa.reconcile import (
    compute_reconciliation,
    finalize_reconciliation,
    list_reconciliations,
    save_draft_reconciliation,
)
from local_cpa.review import (
    approve_transactions,
    exclude_duplicate,
    flag_ask_client,
    get_review_queue,
    is_auto_approve_blocked,
    list_rules,
    list_vendors,
    mark_owner_draw,
    mark_transfer,
    post_ready_transactions,
    reclass_posted_entry,
    resolve_client_answer,
    reverse_and_reopen_txn,
    split_transaction,
    upsert_rule,
    upsert_vendor,
)
from local_cpa.schema_smb import set_period_lock
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    open_workspace_ledger_ro,
    resolve_workspace_paths,
    store_source_document,
)


def _seed_batch_and_txns(
    slug: str,
    bank_account_id: int,
    txns: list[dict],
    *,
    filename: str = "stmt.csv",
    period_start: str = "2026-01-01",
    period_end: str = "2026-01-31",
    opening_cents: int = 0,
    closing_cents: int = 0,
    data_dir: Path,
) -> tuple[int, int, list[int]]:
    """Helper to seed realistic import_batches + bank_txns + txn_review rows without M2."""
    doc = store_source_document(
        slug,
        f"{filename}:{bank_account_id}:{len(txns)}:{period_start}".encode("utf-8"),
        filename,
        mime_type="text/csv",
        data_dir=data_dir,
    )
    now = _utc_now_iso()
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
                bank_account_id,
                doc["id"],
                period_start,
                period_end,
                opening_cents,
                closing_cents,
                closing_cents,
                len(txns),
                now,
            ),
        )
        batch_id = int(cur.lastrowid)
        txn_ids: list[int] = []
        for idx, t in enumerate(txns, start=1):
            txn_date = t["txn_date"]
            raw_desc = t["raw_description"]
            norm_payee = t.get("norm_payee", "")
            signed_cents = int(t["signed_cents"])
            dup_ord = int(t.get("duplicate_ordinal", 1))
            fp_src = f"{bank_account_id}|{txn_date}|{signed_cents}|{raw_desc}|{dup_ord}"
            fp = t.get("fingerprint") or hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:32]
            tcur = con.execute(
                """
                INSERT INTO bank_txns(
                    batch_id, bank_account_id, row_num, txn_date, raw_description,
                    norm_payee, signed_cents, duplicate_ordinal, within_batch_repeat,
                    fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    bank_account_id,
                    idx,
                    txn_date,
                    raw_desc,
                    norm_payee,
                    signed_cents,
                    dup_ord,
                    1 if dup_ord > 1 else 0,
                    fp,
                    now,
                ),
            )
            bt_id = int(tcur.lastrowid)
            txn_ids.append(bt_id)
            con.execute(
                """
                INSERT INTO txn_review(
                    bank_txn_id, status, target_account_code, vendor_id, splits_json,
                    paired_bank_txn_id, suggestion_source, confidence, reason,
                    guardrail_flags_json, de_minimis_flag, updated_at
                ) VALUES (?, ?, ?, ?, '[]', NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bt_id,
                    t.get("status", "needs_review"),
                    t.get("target_account_code"),
                    t.get("vendor_id"),
                    t.get("suggestion_source", "none"),
                    t.get("confidence"),
                    t.get("reason", ""),
                    json.dumps(t.get("guardrail_flags", [])),
                    1 if t.get("de_minimis_flag") else 0,
                    now,
                ),
            )
        con.execute("COMMIT")
        return batch_id, int(doc["id"]), txn_ids
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


class TestM3ReviewQueueRulesAndPosting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.slug = "apex-plumbing"
        create_workspace(
            self.slug,
            "Apex Plumbing & Drain LLC",
            template="schedule-c-cash",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        self.chk = add_bank_account(
            self.slug,
            account_code="1010",
            institution="Chase",
            last4="1234",
            kind="checking",
            opening_balance_cents=5000_00,
            opening_date="2025-12-31",
            data_dir=self.data_dir,
        )
        self.cc = add_bank_account(
            self.slug,
            account_code="2110",
            institution="Amex",
            last4="9876",
            kind="credit_card",
            sign_convention="positive_outflow",
            opening_balance_cents=1000_00,
            opening_date="2025-12-31",
            data_dir=self.data_dir,
        )
        self.books_db = resolve_workspace_paths(self.slug, data_dir=self.data_dir).books_db

    def tearDown(self):
        self.tmp.cleanup()

    def test_payee_grouping_filters_and_de_minimis_aggregation(self):
        _, _, chk_ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-05",
                    "raw_description": "THE HOME DEPOT #0412",
                    "norm_payee": "HOME DEPOT",
                    "signed_cents": -125_50,
                    "target_account_code": "6220",
                    "suggestion_source": "merchant_pack",
                    "confidence": 0.85,
                    "reason": "Hardware supplies",
                },
                {
                    "txn_date": "2026-01-12",
                    "raw_description": "THE HOME DEPOT #0412 PRO",
                    "norm_payee": "HOME DEPOT",
                    "signed_cents": -3200_00,
                    "target_account_code": "6220",
                    "suggestion_source": "merchant_pack",
                    "confidence": 0.85,
                    "reason": "Hardware supplies",
                    "guardrail_flags": ["de_minimis_2500_review"],
                    "de_minimis_flag": True,
                },
                {
                    "txn_date": "2026-01-15",
                    "raw_description": "MYSTERY CHECK #1042",
                    "norm_payee": "",
                    "signed_cents": -400_00,
                    "guardrail_flags": ["ambiguous_payee_review_required"],
                },
            ],
            filename="chk_jan.csv",
            data_dir=self.data_dir,
        )
        _, _, cc_ids = _seed_batch_and_txns(
            self.slug,
            self.cc["id"],
            [
                {
                    "txn_date": "2026-01-10",
                    "raw_description": "ADOBE *CREATIVE CLOUD",
                    "norm_payee": "ADOBE",
                    "signed_cents": -59_99,
                    "status": "ready",
                    "target_account_code": "6271",
                    "suggestion_source": "client_rule",
                    "confidence": 1.0,
                }
            ],
            filename="cc_jan.csv",
            data_dir=self.data_dir,
        )

        q = get_review_queue(self.slug, data_dir=self.data_dir)
        self.assertEqual(q["counts_by_status"]["needs_review"], 3)
        self.assertEqual(q["counts_by_status"]["ready"], 1)
        self.assertEqual(q["total_groups"], 3)

        hd = next(g for g in q["groups"] if g["norm_payee"] == "HOME DEPOT")
        self.assertEqual(hd["txn_count"], 2)
        self.assertEqual(hd["net_cents"], -3325_50)
        self.assertEqual(hd["total_abs_cents"], 3325_50)
        self.assertEqual(hd["bank_txn_ids"], [chk_ids[0], chk_ids[1]])
        self.assertEqual(hd["suggested_account_code"], "6220")
        self.assertEqual(hd["suggestion_source"], "merchant_pack")
        self.assertEqual(hd["confidence"], 0.85)
        self.assertTrue(hd["has_de_minimis_flag"])
        self.assertIn("de_minimis_2500_review", hd["guardrail_flags"])

        # Fallback to raw_description when norm_payee is blank
        chk_group = next(g for g in q["groups"] if g["norm_payee"] == "MYSTERY CHECK #1042")
        self.assertEqual(chk_group["txn_count"], 1)

        # Status & bank_account filters
        q_ready = get_review_queue(self.slug, status_filter="ready", data_dir=self.data_dir)
        self.assertEqual(q_ready["total_groups"], 1)
        self.assertEqual(q_ready["groups"][0]["bank_txn_ids"], cc_ids)
        self.assertEqual(q_ready["counts_by_status"]["needs_review"], 3)

        q_cc = get_review_queue(self.slug, bank_account_id=self.cc["id"], data_dir=self.data_dir)
        self.assertEqual(q_cc["counts_by_status"]["ready"], 1)
        self.assertEqual(q_cc["counts_by_status"]["needs_review"], 0)
        self.assertEqual(q_cc["total_groups"], 1)

    def test_client_and_firm_rules_and_auto_approve_blocklist(self):
        vendor = upsert_vendor(
            self.slug,
            name="Home Depot Pro",
            tax_classification="c_corp",
            w9_status="exempt",
            default_account_code="6220",
            aliases=["HOME DEPOT", "THE HOME DEPOT"],
            data_dir=self.data_dir,
        )
        self.assertEqual(vendor["aliases"], ["HOME DEPOT", "THE HOME DEPOT"])
        vendors = list_vendors(self.slug, data_dir=self.data_dir)
        self.assertEqual(len(vendors), 1)
        self.assertEqual(vendors[0]["name"], "Home Depot Pro")

        _, _, ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-05",
                    "raw_description": "THE HOME DEPOT #0412",
                    "norm_payee": "HOME DEPOT",
                    "signed_cents": -150_00,
                },
                {
                    "txn_date": "2026-01-06",
                    "raw_description": "AMZN MKTP US*AB1234",
                    "norm_payee": "AMAZON",
                    "signed_cents": -89_00,
                },
                {
                    "txn_date": "2026-01-07",
                    "raw_description": "GUSTO PAY 20260107",
                    "norm_payee": "GUSTO",
                    "signed_cents": -3500_00,
                },
                {
                    "txn_date": "2026-01-08",
                    "raw_description": "VERIZON WIRELESS",
                    "norm_payee": "VERIZON",
                    "signed_cents": -95_00,
                },
            ],
            filename="rules.csv",
            data_dir=self.data_dir,
        )

        # Client rule with auto_approve=True on safe merchant succeeds
        res = approve_transactions(
            self.slug,
            [ids[0]],
            target_account_code="6220",
            vendor_id=vendor["id"],
            create_rule=True,
            rule_scope="client",
            auto_approve_rule=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["rule"]["scope"], "client")
        self.assertTrue(res["rule"]["auto_approve"])

        # Firm rule with auto_approve=True on safe merchant saves to firm.sqlite
        res_firm = approve_transactions(
            self.slug,
            [ids[3]],
            target_account_code="6250",
            create_rule=True,
            rule_scope="firm",
            auto_approve_rule=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res_firm["rule"]["scope"], "firm")
        self.assertTrue(res_firm["rule"]["auto_approve"])

        # Blocklist rejects auto_approve_rule=True on AMAZON and GUSTO without mutating txn_review
        with self.assertRaises(ValueError):
            approve_transactions(
                self.slug,
                [ids[1]],
                target_account_code="6180",
                create_rule=True,
                rule_scope="client",
                auto_approve_rule=True,
                data_dir=self.data_dir,
            )
        with self.assertRaises(ValueError):
            approve_transactions(
                self.slug,
                [ids[2]],
                target_account_code="6260",
                create_rule=True,
                rule_scope="firm",
                auto_approve_rule=True,
                data_dir=self.data_dir,
            )

        # Verify AMAZON & GUSTO remained needs_review (transaction rolled back cleanly)
        q = get_review_queue(self.slug, status_filter="needs_review", data_dir=self.data_dir)
        still_unreviewed = {tid for g in q["groups"] for tid in g["bank_txn_ids"]}
        self.assertEqual(still_unreviewed, {ids[1], ids[2]})

        # Direct upsert_rule rejects blocked payees for auto_approve=True
        for blocked_pat in ("AMAZON", "AMZN", "GUSTO", "STRIPE", "ZELLE", "IRS USATAXPYMT", "CHASE AUTOPAY", "SBA LOAN"):
            blocked, reason = is_auto_approve_blocked(blocked_pat)
            self.assertTrue(blocked, f"Expected {blocked_pat} to be blocked")
            self.assertTrue(bool(reason))
            with self.assertRaises(ValueError):
                upsert_rule(
                    self.slug,
                    pattern=blocked_pat,
                    target_account_code="6180",
                    auto_approve=True,
                    data_dir=self.data_dir,
                )

        # Non-auto-approve suggestion rule on AMAZON is allowed, and updates bump version
        r1 = upsert_rule(
            self.slug,
            pattern="AMAZON",
            target_account_code="6180",
            auto_approve=False,
            data_dir=self.data_dir,
        )
        self.assertEqual(r1["version"], 1)
        self.assertFalse(r1["auto_approve"])
        r2 = upsert_rule(
            self.slug,
            pattern="AMAZON",
            target_account_code="6220",
            auto_approve=False,
            data_dir=self.data_dir,
        )
        self.assertEqual(r2["version"], 2)
        self.assertEqual(r2["target_account_code"], "6220")

        all_rules = list_rules(self.slug, include_firm=True, data_dir=self.data_dir)
        client_only = list_rules(self.slug, include_firm=False, data_dir=self.data_dir)
        self.assertEqual(len(client_only), 2)
        self.assertEqual(len(all_rules), 3)
        self.assertEqual({r["scope"] for r in all_rules}, {"client", "firm"})

    def test_owner_draw_and_contribution_posting(self):
        _, _, ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-09",
                    "raw_description": "WHOLE FOODS MARKET",
                    "norm_payee": "WHOLE FOODS",
                    "signed_cents": -142_35,
                },
                {
                    "txn_date": "2026-01-10",
                    "raw_description": "OWNER CAPITAL DEPOSIT",
                    "norm_payee": "OWNER DEPOSIT",
                    "signed_cents": 2000_00,
                },
            ],
            filename="draws.csv",
            data_dir=self.data_dir,
        )

        res = mark_owner_draw(self.slug, ids, data_dir=self.data_dir)
        self.assertEqual(res["assigned_accounts"][ids[0]], "3200")
        self.assertEqual(res["assigned_accounts"][ids[1]], "3100")

        posted = post_ready_transactions(self.slug, data_dir=self.data_dir)
        self.assertEqual(posted["posted_entries"], 2)
        self.assertEqual(posted["posted_txns"], 2)

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            draw_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (posted["entry_ids"][0],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in draw_lines],
                [("3200", 142_35, 0), ("1010", 0, 142_35)],
            )
            contrib_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (posted["entry_ids"][1],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in contrib_lines],
                [("1010", 2000_00, 0), ("3100", 0, 2000_00)],
            )
        finally:
            con.close()

        self.assertTrue(verify_chain(self.books_db)["valid"])

    def test_paired_transfer_single_je_and_unpaired_clearing(self):
        _, doc_chk, chk_ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-20",
                    "raw_description": "AMEX EPAYMENT ACH",
                    "norm_payee": "AMEX EPAYMENT",
                    "signed_cents": -400_00,
                    "fingerprint": "fp_chk_001",
                },
                {
                    "txn_date": "2026-01-25",
                    "raw_description": "ONLINE TRANSFER TO SAVINGS",
                    "norm_payee": "ONLINE TRANSFER",
                    "signed_cents": -300_00,
                    "fingerprint": "fp_chk_002",
                },
            ],
            filename="chk_xfer.csv",
            data_dir=self.data_dir,
        )
        _, doc_cc, cc_ids = _seed_batch_and_txns(
            self.slug,
            self.cc["id"],
            [
                {
                    "txn_date": "2026-01-21",
                    "raw_description": "ONLINE PAYMENT THANK YOU",
                    "norm_payee": "PAYMENT THANK YOU",
                    "signed_cents": 400_00,
                    "fingerprint": "fp_cc_001",
                }
            ],
            filename="cc_xfer.csv",
            data_dir=self.data_dir,
        )

        # Validation: cannot pair same account or mismatched amounts
        with self.assertRaises(ValueError):
            mark_transfer(self.slug, chk_ids[0], paired_bank_txn_id=chk_ids[1], data_dir=self.data_dir)
        with self.assertRaises(ValueError):
            mark_transfer(self.slug, chk_ids[1], paired_bank_txn_id=cc_ids[0], data_dir=self.data_dir)

        # Valid pair + valid unpaired 1099 clearing
        pair_res = mark_transfer(
            self.slug, chk_ids[0], paired_bank_txn_id=cc_ids[0], data_dir=self.data_dir
        )
        self.assertEqual(pair_res["mode"], "paired")
        clr_res = mark_transfer(self.slug, chk_ids[1], paired_bank_txn_id=None, data_dir=self.data_dir)
        self.assertEqual(clr_res["mode"], "clearing")
        self.assertEqual(clr_res["target_account_code"], "1099")

        posted = post_ready_transactions(self.slug, data_dir=self.data_dir)
        self.assertEqual(posted["posted_entries"], 3)  # 2 cross-date XFER clearing JEs + 1 unpaired clearing JE
        self.assertEqual(posted["posted_txns"], 3)
        self.assertEqual(posted["paired_transfers_posted"], 1)

        xfer_entries = [e for e in posted["entries"] if e["link_type"] == "transfer_pair"]
        self.assertEqual(len(xfer_entries), 2)
        out_entry = next(e for e in xfer_entries if e["reference"] == "XFER:fp_cc_001:fp_chk_001:OUT")
        in_entry = next(e for e in xfer_entries if e["reference"] == "XFER:fp_cc_001:fp_chk_001:IN")

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            # Verify 2 balanced JEs routed through 1099 Transfers Clearing on each leg's respective date:
            # OUT (2026-01-20): DR 1099 $400 / CR 1010 $400
            out_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (out_entry["entry_id"],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in out_lines],
                [("1099", 400_00, 0), ("1010", 0, 400_00)],
            )
            # IN (2026-01-21): DR 2110 $400 / CR 1099 $400
            in_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (in_entry["entry_id"],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in in_lines],
                [("2110", 400_00, 0), ("1099", 0, 400_00)],
            )

            # Verify entry_links rows carry each leg's bank_txn_id and source_document_id
            links = con.execute(
                "SELECT entry_id, bank_txn_id, source_document_id, link_type FROM entry_links WHERE entry_id IN (?, ?) ORDER BY bank_txn_id",
                (out_entry["entry_id"], in_entry["entry_id"]),
            ).fetchall()
            self.assertEqual(len(links), 2)
            self.assertEqual(
                [(r["entry_id"], r["bank_txn_id"], r["source_document_id"], r["link_type"]) for r in links],
                [
                    (out_entry["entry_id"], chk_ids[0], doc_chk, "transfer_pair"),
                    (in_entry["entry_id"], cc_ids[0], doc_cc, "transfer_pair"),
                ],
            )

            # Both txn_review rows posted with their respective leg's posted_entry_id
            tr_rows = {
                r["bank_txn_id"]: (r["status"], r["posted_entry_id"])
                for r in con.execute(
                    "SELECT bank_txn_id, status, posted_entry_id FROM txn_review WHERE bank_txn_id IN (?, ?)",
                    (chk_ids[0], cc_ids[0]),
                ).fetchall()
            }
            self.assertEqual(tr_rows[chk_ids[0]], ("posted", out_entry["entry_id"]))
            self.assertEqual(tr_rows[cc_ids[0]], ("posted", in_entry["entry_id"]))
        finally:
            con.close()

        self.assertTrue(verify_chain(self.books_db)["valid"])

    def test_algebraic_mixed_sign_splits_stripe_gross_up_and_loan(self):
        _, _, ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-14",
                    "raw_description": "STRIPE TRANSFER 0114",
                    "norm_payee": "STRIPE",
                    "signed_cents": 971_00,
                },
                {
                    "txn_date": "2026-01-18",
                    "raw_description": "SBA LOAN PAYMENT",
                    "norm_payee": "SBA LOAN",
                    "signed_cents": -1200_00,
                },
            ],
            filename="splits.csv",
            data_dir=self.data_dir,
        )

        # Bad split sum rejected
        with self.assertRaises(ValueError):
            split_transaction(
                self.slug,
                ids[0],
                [
                    {"account_code": "4010", "signed_cents": 1000_00, "memo": "Gross"},
                    {"account_code": "6272", "signed_cents": -30_00, "memo": "Wrong fee"},
                ],
                data_dir=self.data_dir,
            )

        # Stripe gross-up: +$971 = +$1,000 Gross Receipts (4010) + -$29 Stripe Fee (6272)
        split_transaction(
            self.slug,
            ids[0],
            [
                {"account_code": "4010", "signed_cents": 1000_00, "memo": "Gross sales"},
                {"account_code": "6272", "signed_cents": -29_00, "memo": "Stripe processing fee"},
            ],
            data_dir=self.data_dir,
        )

        # Loan split: -$1,200 = -$1,000 Principal (2500) + -$200 Interest (6162)
        split_transaction(
            self.slug,
            ids[1],
            [
                {"account_code": "2500", "signed_cents": -1000_00, "memo": "Principal"},
                {"account_code": "6162", "signed_cents": -200_00, "memo": "Interest"},
            ],
            data_dir=self.data_dir,
        )

        posted = post_ready_transactions(self.slug, data_dir=self.data_dir)
        self.assertEqual(posted["posted_entries"], 2)

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            stripe_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (posted["entry_ids"][0],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in stripe_lines],
                [
                    ("1010", 971_00, 0),
                    ("4010", 0, 1000_00),
                    ("6272", 29_00, 0),
                ],
            )
            loan_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (posted["entry_ids"][1],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in loan_lines],
                [
                    ("1010", 0, 1200_00),
                    ("2500", 1000_00, 0),
                    ("6162", 200_00, 0),
                ],
            )
        finally:
            con.close()

        tb = trial_balance(self.books_db)
        self.assertTrue(tb["balanced"])
        self.assertTrue(verify_chain(self.books_db)["valid"])

    def test_ask_client_roundtrip_and_exclude_duplicate(self):
        _, _, ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-11",
                    "raw_description": "ZELLE TO JANE DOE",
                    "norm_payee": "ZELLE",
                    "signed_cents": -750_00,
                },
                {
                    "txn_date": "2026-01-12",
                    "raw_description": "ZELLE TO BOB SMITH",
                    "norm_payee": "ZELLE",
                    "signed_cents": -500_00,
                },
                {
                    "txn_date": "2026-01-13",
                    "raw_description": "DUPLICATE PENDING LINE",
                    "norm_payee": "DUPLICATE",
                    "signed_cents": -25_00,
                },
            ],
            filename="ask.csv",
            data_dir=self.data_dir,
        )

        flagged = flag_ask_client(
            self.slug, [ids[0], ids[1]], "Business contractor or personal?", data_dir=self.data_dir
        )
        self.assertEqual(flagged["status"], "ask_client")
        self.assertEqual(flagged["updated_count"], 2)

        # Resolve #1 without target account -> returns to needs_review with answer saved
        r_needs = resolve_client_answer(
            self.slug, ids[0], "Subcontractor plumber for Oak St job", data_dir=self.data_dir
        )
        self.assertEqual(r_needs["status"], "needs_review")
        self.assertEqual(r_needs["client_answer"], "Subcontractor plumber for Oak St job")

        # Resolve #2 with target_account_code -> promotes directly to ready
        r_ready = resolve_client_answer(
            self.slug,
            ids[1],
            "Emergency pipe repair contractor",
            target_account_code="6110",
            data_dir=self.data_dir,
        )
        self.assertEqual(r_ready["status"], "ready")
        self.assertEqual(r_ready["target_account_code"], "6110")

        # Exclude duplicate
        ex = exclude_duplicate(
            self.slug, [ids[2]], "Pending auth later settled under different row", data_dir=self.data_dir
        )
        self.assertEqual(ex["status"], "excluded_dup")

        q = get_review_queue(self.slug, data_dir=self.data_dir)
        self.assertEqual(q["counts_by_status"]["ask_client"], 0)
        self.assertEqual(q["counts_by_status"]["needs_review"], 1)
        self.assertEqual(q["counts_by_status"]["ready"], 1)
        self.assertEqual(q["counts_by_status"]["excluded_dup"], 1)

    def test_atomic_batch_rollback_on_hard_period_lock(self):
        _, _, ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-02-05",
                    "raw_description": "ULINE SHIPPING",
                    "norm_payee": "ULINE",
                    "signed_cents": -100_00,
                },
                {
                    "txn_date": "2026-01-15",
                    "raw_description": "HOME DEPOT LOCKED DATE",
                    "norm_payee": "HOME DEPOT",
                    "signed_cents": -200_00,
                },
            ],
            filename="lock_test.csv",
            period_start="2026-01-01",
            period_end="2026-02-28",
            data_dir=self.data_dir,
        )
        approve_transactions(self.slug, ids, target_account_code="6220", data_dir=self.data_dir)
        set_period_lock(self.books_db, "hard_lock", "2026-01-31", "Closed January", actor="cpa")

        # Posting both in one batch must fail atomically and roll back the Feb 5 entry too
        with self.assertRaises(sqlite3.IntegrityError):
            post_ready_transactions(self.slug, data_dir=self.data_dir)

        q = get_review_queue(self.slug, data_dir=self.data_dir)
        self.assertEqual(q["counts_by_status"]["posted"], 0)
        self.assertEqual(q["counts_by_status"]["ready"], 2)
        self.assertTrue(verify_chain(self.books_db)["valid"])

    def test_checking_and_credit_card_reconciliation_and_freeze(self):
        # Checking opening 2025-12-31 = $5,000.00
        # Jan txns: +$1,000 deposit, -$250 supplies, -$400 card payment, -$10 duplicate excluded
        # Expected Jan 31 checking closing = $5,350.00
        chk_batch_id, _, chk_ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-05",
                    "raw_description": "CLIENT INVOICE ACH",
                    "norm_payee": "CLIENT DEPOSIT",
                    "signed_cents": 1000_00,
                },
                {
                    "txn_date": "2026-01-10",
                    "raw_description": "HOME DEPOT",
                    "norm_payee": "HOME DEPOT",
                    "signed_cents": -250_00,
                },
                {
                    "txn_date": "2026-01-20",
                    "raw_description": "AMEX EPAYMENT",
                    "norm_payee": "AMEX EPAYMENT",
                    "signed_cents": -400_00,
                },
                {
                    "txn_date": "2026-01-22",
                    "raw_description": "DUPLICATE ROW",
                    "norm_payee": "DUPLICATE",
                    "signed_cents": -10_00,
                },
            ],
            filename="chk_recon.csv",
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5350_00,
            data_dir=self.data_dir,
        )

        # Credit card opening owed 2025-12-31 = $1,000.00
        # Jan txns: -$300 software charge (increases owed to $1,300), +$400 payment (reduces owed to $900)
        cc_batch_id, _, cc_ids = _seed_batch_and_txns(
            self.slug,
            self.cc["id"],
            [
                {
                    "txn_date": "2026-01-12",
                    "raw_description": "ADOBE CREATIVE",
                    "norm_payee": "ADOBE",
                    "signed_cents": -300_00,
                },
                {
                    "txn_date": "2026-01-21",
                    "raw_description": "PAYMENT THANK YOU",
                    "norm_payee": "PAYMENT THANK YOU",
                    "signed_cents": 400_00,
                },
            ],
            filename="cc_recon.csv",
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=1000_00,
            closing_cents=900_00,
            data_dir=self.data_dir,
        )

        # Before posting: blocked by unposted_txn_count and variance
        pre = compute_reconciliation(
            self.slug,
            self.chk["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5350_00,
            batch_id=chk_batch_id,
            data_dir=self.data_dir,
        )
        self.assertFalse(pre["can_reconcile"])
        self.assertEqual(pre["unposted_txn_count"], 4)
        self.assertEqual(pre["gl_opening_cents"], 5000_00)
        self.assertEqual(pre["gl_closing_cents"], 5000_00)
        self.assertEqual(pre["variance_cents"], 350_00)

        with self.assertRaises(ValueError):
            finalize_reconciliation(
                self.slug,
                self.chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=5000_00,
                closing_cents=5350_00,
                batch_id=chk_batch_id,
                data_dir=self.data_dir,
            )

        # Save draft while unreconciled
        draft = save_draft_reconciliation(
            self.slug,
            self.chk["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5350_00,
            batch_id=chk_batch_id,
            note="Working through Jan review",
            data_dir=self.data_dir,
        )
        self.assertEqual(draft["status"], "draft")

        # Approve, pair transfer, exclude dup, and post
        approve_transactions(self.slug, [chk_ids[0]], target_account_code="4010", data_dir=self.data_dir)
        approve_transactions(self.slug, [chk_ids[1]], target_account_code="6220", data_dir=self.data_dir)
        approve_transactions(self.slug, [cc_ids[0]], target_account_code="6271", data_dir=self.data_dir)
        mark_transfer(self.slug, chk_ids[2], paired_bank_txn_id=cc_ids[1], data_dir=self.data_dir)
        exclude_duplicate(self.slug, [chk_ids[3]], "Duplicate feed line", data_dir=self.data_dir)
        post_ready_transactions(self.slug, data_dir=self.data_dir)

        # Non-zero closing variance still refused (zero plugs!)
        with self.assertRaises(ValueError):
            finalize_reconciliation(
                self.slug,
                self.chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=5000_00,
                closing_cents=5350_01,
                batch_id=chk_batch_id,
                data_dir=self.data_dir,
            )

        # Exact checking reconciliation transitions draft -> reconciled
        chk_final = finalize_reconciliation(
            self.slug,
            self.chk["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=5350_00,
            batch_id=chk_batch_id,
            reconciled_by="alice_cpa",
            note="Tied to Chase Jan statement",
            data_dir=self.data_dir,
        )
        self.assertEqual(chk_final["status"], "reconciled")
        self.assertEqual(chk_final["variance_cents"], 0)
        self.assertEqual(chk_final["unposted_txn_count"], 0)
        self.assertEqual(chk_final["excluded_dup_count"], 1)
        self.assertEqual(chk_final["head_hash"], verify_chain(self.books_db)["head_hash"])

        # Exact credit-card reconciliation (liability CR - DR convention)
        cc_final = finalize_reconciliation(
            self.slug,
            self.cc["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=1000_00,
            closing_cents=900_00,
            batch_id=cc_batch_id,
            reconciled_by="alice_cpa",
            note="Tied to Amex Jan statement",
            data_dir=self.data_dir,
        )
        self.assertEqual(cc_final["status"], "reconciled")
        self.assertEqual(cc_final["gl_opening_cents"], 1000_00)
        self.assertEqual(cc_final["gl_closing_cents"], 900_00)
        self.assertEqual(cc_final["variance_cents"], 0)
        self.assertTrue(cc_final["can_reconcile"])

        # Frozen after reconciliation: both API and direct SQL refuse update/delete
        with self.assertRaises(ValueError):
            save_draft_reconciliation(
                self.slug,
                self.chk["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=5000_00,
                closing_cents=5350_00,
                data_dir=self.data_dir,
            )
        con = open_workspace_ledger(self.slug, data_dir=self.data_dir)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE recon_statements SET note = 'tamper' WHERE id = ?", (chk_final["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("DELETE FROM recon_statements WHERE id = ?", (chk_final["id"],))
        finally:
            con.close()

        recons = list_reconciliations(self.slug, data_dir=self.data_dir)
        self.assertEqual(len(recons), 2)
        self.assertEqual({r["account_code"] for r in recons}, {"1010", "2110"})

    def test_reclass_posted_entry_and_reverse_and_reopen_repost(self):
        _, _, chk_ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-08",
                    "raw_description": "STAPLES #101",
                    "norm_payee": "STAPLES",
                    "signed_cents": -100_00,
                },
                {
                    "txn_date": "2026-01-09",
                    "raw_description": "MISC CLIENT DEPOSIT",
                    "norm_payee": "CLIENT",
                    "signed_cents": 500_00,
                },
                {
                    "txn_date": "2026-01-15",
                    "raw_description": "AMEX PAYMENT",
                    "norm_payee": "AMEX PAYMENT",
                    "signed_cents": -250_00,
                },
            ],
            filename="corr_chk.csv",
            data_dir=self.data_dir,
        )
        _, _, cc_ids = _seed_batch_and_txns(
            self.slug,
            self.cc["id"],
            [
                {
                    "txn_date": "2026-01-16",
                    "raw_description": "AMEX PAYMENT RECEIVED",
                    "norm_payee": "AMEX PAYMENT",
                    "signed_cents": 250_00,
                }
            ],
            filename="corr_cc.csv",
            data_dir=self.data_dir,
        )

        approve_transactions(self.slug, [chk_ids[0]], target_account_code="6220", data_dir=self.data_dir)
        approve_transactions(self.slug, [chk_ids[1]], target_account_code="4090", data_dir=self.data_dir)
        mark_transfer(self.slug, chk_ids[2], paired_bank_txn_id=cc_ids[0], data_dir=self.data_dir)
        posted = post_ready_transactions(self.slug, data_dir=self.data_dir)

        staples_entry_id = posted["entry_ids"][0]
        deposit_entry_id = posted["entry_ids"][1]

        # 1. Debit-side reclass: move $60 of $100 from 6220 Supplies -> 6180 Office Expense
        rc_dr = reclass_posted_entry(
            self.slug,
            staples_entry_id,
            from_account_code="6220",
            to_account_code="6180",
            amount_cents=60_00,
            reclass_date="2026-01-31",
            reason="Printer toner is office expense, not job supplies",
            data_dir=self.data_dir,
        )
        self.assertEqual(rc_dr["side_moved"], "DR")
        self.assertEqual(rc_dr["reference"], f"RECLASS:{staples_entry_id}")

        # Over-reclass rejected
        with self.assertRaises(ValueError):
            reclass_posted_entry(
                self.slug,
                staples_entry_id,
                from_account_code="6220",
                to_account_code="6180",
                amount_cents=150_00,
                reclass_date="2026-01-31",
                reason="Too much",
                data_dir=self.data_dir,
            )

        # 2. Credit-side reclass: move $500 from 4090 Other Income -> 4010 Gross Receipts
        rc_cr = reclass_posted_entry(
            self.slug,
            deposit_entry_id,
            from_account_code="4090",
            to_account_code="4010",
            amount_cents=500_00,
            reclass_date="2026-01-31",
            reason="Operating revenue belongs on Line 1",
            data_dir=self.data_dir,
        )
        self.assertEqual(rc_cr["side_moved"], "CR")

        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            dr_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (rc_dr["reclass_entry_id"],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in dr_lines],
                [("6180", 60_00, 0), ("6220", 0, 60_00)],
            )
            cr_lines = con.execute(
                "SELECT account_code, debit_cents, credit_cents FROM journal_lines WHERE entry_id = ? ORDER BY id",
                (rc_cr["reclass_entry_id"],),
            ).fetchall()
            self.assertEqual(
                [(r["account_code"], r["debit_cents"], r["credit_cents"]) for r in cr_lines],
                [("4090", 500_00, 0), ("4010", 0, 500_00)],
            )
            rc_link = con.execute(
                "SELECT link_type, bank_txn_id FROM entry_links WHERE entry_id = ?",
                (rc_dr["reclass_entry_id"],),
            ).fetchone()
            self.assertEqual(rc_link["link_type"], "reclass")
            self.assertEqual(rc_link["bank_txn_id"], chk_ids[0])
        finally:
            con.close()

        # 3. Reverse & reopen a paired transfer: reopens BOTH txn_review rows!
        rev = reverse_and_reopen_txn(
            self.slug,
            chk_ids[2],
            reversal_date="2026-01-31",
            reason="Re-coding after verifying paired payment",
            data_dir=self.data_dir,
        )
        self.assertEqual(sorted(rev["reopened_bank_txn_ids"]), sorted([chk_ids[2], cc_ids[0]]))

        # Both reopened rows are back in needs_review and can be re-marked and re-posted
        q_reopened = get_review_queue(self.slug, status_filter="needs_review", data_dir=self.data_dir)
        reopened_ids = {tid for g in q_reopened["groups"] for tid in g["bank_txn_ids"]}
        self.assertEqual(reopened_ids, {chk_ids[2], cc_ids[0]})

        mark_transfer(self.slug, chk_ids[2], paired_bank_txn_id=cc_ids[0], data_dir=self.data_dir)
        reposted = post_ready_transactions(self.slug, data_dir=self.data_dir)
        self.assertEqual(reposted["posted_entries"], 2)  # cross-date paired transfer posts 2 JEs via 1099
        self.assertEqual(reposted["paired_transfers_posted"], 1)

        # Verify chain integrity and exact final balances after reclasses + reversal + re-post
        self.assertTrue(verify_chain(self.books_db)["valid"])
        tb = trial_balance(self.books_db)
        self.assertTrue(tb["balanced"])
        by_acct = {a["account_code"]: a for a in tb["accounts"]}
        self.assertAlmostEqual(by_acct["6220"]["debit_balance"], 40.00)
        self.assertAlmostEqual(by_acct["6180"]["debit_balance"], 60.00)
        self.assertNotIn("4090", by_acct)
        self.assertAlmostEqual(by_acct["4010"]["credit_balance"], 500.00)
        self.assertAlmostEqual(by_acct["2110"]["credit_balance"], 750.00)

    def test_edge_cases_audit_events_single_reopen_cross_period_and_guards(self):
        # Seed Jan txn + Feb unposted txn on checking to verify cross-period isolation
        jan_batch, _, jan_ids = _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-01-15",
                    "raw_description": "OFFICE DEPOT #22",
                    "norm_payee": "OFFICE DEPOT",
                    "signed_cents": -75_00,
                }
            ],
            filename="jan_only.csv",
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=4925_00,
            data_dir=self.data_dir,
        )
        _seed_batch_and_txns(
            self.slug,
            self.chk["id"],
            [
                {
                    "txn_date": "2026-02-05",
                    "raw_description": "FEB UNPOSTED EXPENSE",
                    "norm_payee": "FEB VENDOR",
                    "signed_cents": -50_00,
                }
            ],
            filename="feb_only.csv",
            period_start="2026-02-01",
            period_end="2026-02-28",
            opening_cents=4925_00,
            closing_cents=4875_00,
            data_dir=self.data_dir,
        )

        # Approve & post Jan txn
        approve_transactions(self.slug, jan_ids, target_account_code="6220", actor="bob_cpa", data_dir=self.data_dir)
        post1 = post_ready_transactions(self.slug, batch_id=jan_batch, actor="bob_cpa", data_dir=self.data_dir)
        self.assertEqual(post1["posted_entries"], 1)

        # Mutating an already-posted txn is rejected cleanly
        with self.assertRaises(ValueError):
            approve_transactions(self.slug, jan_ids, target_account_code="6180", data_dir=self.data_dir)

        # Reverse & reopen standard txn, re-categorize from 6220 -> 6180, and re-post
        rev = reverse_and_reopen_txn(
            self.slug,
            jan_ids[0],
            reversal_date="2026-01-31",
            reason="Wrong account, recoding to Office Expense",
            actor="bob_cpa",
            data_dir=self.data_dir,
        )
        self.assertEqual(rev["reopened_bank_txn_ids"], jan_ids)
        approve_transactions(self.slug, jan_ids, target_account_code="6180", actor="bob_cpa", data_dir=self.data_dir)
        post2 = post_ready_transactions(self.slug, bank_txn_ids=jan_ids, actor="bob_cpa", data_dir=self.data_dir)
        self.assertEqual(post2["posted_entries"], 1)

        # Verify review_events captured the full lifecycle in order
        con = open_workspace_ledger_ro(self.slug, data_dir=self.data_dir)
        try:
            events = con.execute(
                "SELECT action, actor, before_json, after_json FROM review_events WHERE bank_txn_id = ? ORDER BY id ASC",
                (jan_ids[0],),
            ).fetchall()
            actions = [e["action"] for e in events]
            self.assertEqual(actions, ["approve", "post", "reverse_and_reopen", "approve", "post"])
            for e in events:
                self.assertEqual(e["actor"], "bob_cpa")
                json.loads(e["before_json"])
                json.loads(e["after_json"])
        finally:
            con.close()

        # January reconciliation succeeds even though Feb has an unposted row!
        jan_recon = finalize_reconciliation(
            self.slug,
            self.chk["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=5000_00,
            closing_cents=4925_00,
            batch_id=jan_batch,
            data_dir=self.data_dir,
        )
        self.assertEqual(jan_recon["status"], "reconciled")
        self.assertEqual(jan_recon["gl_closing_cents"], 4925_00)
        self.assertEqual(jan_recon["variance_cents"], 0)
        self.assertEqual(jan_recon["unposted_txn_count"], 0)

        # Float money inputs rejected in splits & reconciliation
        with self.assertRaises(ValueError):
            compute_reconciliation(
                self.slug,
                self.chk["id"],
                period_start="2026-02-01",
                period_end="2026-02-28",
                opening_cents=4925.00,  # type: ignore[arg-type]
                closing_cents=4875_00,
                data_dir=self.data_dir,
            )

        self.assertTrue(verify_chain(self.books_db)["valid"])


if __name__ == "__main__":
    unittest.main()
