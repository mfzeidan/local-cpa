"""
Wave 1 Accounting Correctness & Integrity Regression Suite (LocalCPA v0.5+).

Covers:
  1. `pair_transfers()` transfer-signal requirement & non-clobbering of ready non-transfer rules.
  2. External vendor `WIRE TRANSFER` preserving `$2,500` de minimis & `1099-NEC` review vs. internal wires.
  3. Multi-entity (`s-corp-1120s`, `partnership-1065`, `schedule-e-rental`) equity codes,
     template-aware classifier prompts, and `SMB_ASK_TOOLS` entity lead-sheet dispatch.
  4. `packet.py` year-scoped readiness blockers, `MANIFEST.json` `readiness_verdict`,
     `transfers_clearing_nonzero`, `unmapped_1099_payees`, and `require_ready=True`.
  5. `classifier.py` `calibration_report()` selective accuracy, `UNSURE` bucketing normalization,
     `wrong_but_confident_count`, and Path A `logprob_unsure` normalization.
"""
from __future__ import annotations

import json
import math
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from local_cpa.classifier import (
    TWO_PASS_DISAGREE_CONFIDENCE,
    _map_choice_to_account_code,
    build_classification_prompts,
    calibration_report,
    classify_payee_group,
)
from local_cpa.guardrails import detect_guardrails, has_transfer_signal, is_auto_approve_blocked
from local_cpa.ledger import _utc_now_iso, post_entry
from local_cpa.packet import build_year_end_packet
from local_cpa.reconcile import finalize_reconciliation
from local_cpa.review import (
    approve_transactions,
    mark_owner_draw,
    post_ready_transactions,
    upsert_rule,
)
from local_cpa.smb_chat_tools import SMB_ASK_TOOLS, dispatch_smb_ask_tool
from local_cpa.smb_intake import import_bank_csv, pair_transfers
from local_cpa.workspaces import add_bank_account, create_workspace, open_workspace_ledger


def _batch_txn_ids(slug: str, batch_id: int, data_dir: Path) -> list[int]:
    con = open_workspace_ledger(slug, data_dir=data_dir)
    try:
        rows = con.execute(
            "SELECT id FROM bank_txns WHERE batch_id = ? ORDER BY id ASC",
            (batch_id,),
        ).fetchall()
        return [int(r["id"]) for r in rows]
    finally:
        con.close()


class TestWave1TransferAndWireGuardrails(unittest.TestCase):
    def test_external_vendor_wire_preserves_de_minimis_and_not_1099_clearing(self):
        g = detect_guardrails(
            "DOMESTIC WIRE TRANSFER TO ACME EXCAVATING",
            "DOMESTIC WIRE TRANSFER TO ACME EXCAVATING",
            -3_500_000,  # -$35,000.00
            bank_kind="checking",
        )
        self.assertTrue(g["auto_approve_blocked"])
        self.assertIn("wire_review_required", g["flags"])
        self.assertIn("de_minimis_2500_review", g["flags"])
        self.assertTrue(g["de_minimis_flag"])
        self.assertNotIn("transfer_or_card_payment", g["flags"])
        self.assertIsNone(g["suggested_account_code"])
        self.assertFalse(has_transfer_signal("DOMESTIC WIRE TRANSFER TO ACME EXCAVATING", signed_cents=-3_500_000))

        blocked, reason = is_auto_approve_blocked("DOMESTIC WIRE TRANSFER TO ACME EXCAVATING")
        self.assertTrue(blocked)
        self.assertIn("Wire", reason)

    def test_internal_wire_stays_transfer_and_skips_de_minimis(self):
        g = detect_guardrails(
            "INTERNAL WIRE TRANSFER TO SAVINGS ACCT XXXX1234",
            "INTERNAL WIRE TRANSFER TO SAVINGS",
            -1_000_000,  # -$10,000.00
            bank_kind="checking",
        )
        self.assertTrue(g["auto_approve_blocked"])
        self.assertIn("transfer_or_card_payment", g["flags"])
        self.assertNotIn("de_minimis_2500_review", g["flags"])
        self.assertEqual(g["suggested_account_code"], "1099")
        self.assertTrue(
            has_transfer_signal(
                "INTERNAL WIRE TRANSFER TO SAVINGS ACCT XXXX1234",
                signed_cents=-1_000_000,
            )
        )

    def test_pair_transfers_does_not_false_pair_unrelated_same_amount_txns(self):
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "pair-guard-2026"
            create_workspace(slug, "Pair Guard LLC", tax_year=2026, data_dir=dd)
            chk = add_bank_account(
                slug,
                account_code="1010",
                institution="Chase",
                last4="1111",
                kind="checking",
                opening_balance_cents=100_000,
                opening_date="2026-01-01",
                data_dir=dd,
            )
            card = add_bank_account(
                slug,
                account_code="2110",
                institution="Amex",
                last4="2222",
                kind="credit_card",
                opening_balance_cents=0,
                opening_date="2026-01-01",
                data_dir=dd,
            )

            # Auto-approve client rule for FERGUSON SUPPLIES on card
            upsert_rule(
                slug,
                pattern="FERGUSON",
                match_type="contains",
                target_account_code="6220",
                auto_approve=True,
                scope="client",
                data_dir=dd,
            )

            chk_csv = (
                "Date,Description,Amount\n"
                "2026-02-03,ACME CLIENT INVOICE DEPOSIT,250.00\n"
                "2026-02-10,CHASE CREDIT CRD AUTOPAY,-1200.00\n"
            ).encode("utf-8")
            card_csv = (
                "Date,Description,Amount\n"
                "2026-02-01,FERGUSON PLUMBING SUPPLY,-250.00\n"
                "2026-02-11,AUTOMATIC PAYMENT - THANK YOU,1200.00\n"
            ).encode("utf-8")

            import_bank_csv(
                slug,
                chk["id"],
                chk_csv,
                "chk.csv",
                opening_balance_cents=100_000,
                closing_balance_cents=5_000,
                data_dir=dd,
            )
            res = import_bank_csv(
                slug,
                card["id"],
                card_csv,
                "card.csv",
                opening_balance_cents=0,
                closing_balance_cents=-95_000,
                data_dir=dd,
            )

            # Exactly 1 legitimate transfer pair ($1,200 autopay), NOT the $250 purchase/deposit
            self.assertEqual(res["transfer_pairing"]["paired_count"], 1)
            self.assertEqual(res["transfer_pairing"]["pairs"][0]["amount_cents"], 120_000)

            # Verify FERGUSON remained 'ready' on 6220 and was NOT clobbered
            con = open_workspace_ledger(slug, data_dir=dd)
            try:
                rows = {
                    r["raw_description"]: dict(r)
                    for r in con.execute(
                        """
                        SELECT bt.raw_description, tr.status, tr.target_account_code, tr.paired_bank_txn_id
                        FROM bank_txns bt JOIN txn_review tr ON tr.bank_txn_id = bt.id
                        """
                    ).fetchall()
                }
            finally:
                con.close()

            self.assertEqual(rows["FERGUSON PLUMBING SUPPLY"]["status"], "ready")
            self.assertEqual(rows["FERGUSON PLUMBING SUPPLY"]["target_account_code"], "6220")
            self.assertIsNone(rows["FERGUSON PLUMBING SUPPLY"]["paired_bank_txn_id"])
            self.assertIsNone(rows["ACME CLIENT INVOICE DEPOSIT"]["paired_bank_txn_id"])
            self.assertIsNotNone(rows["CHASE CREDIT CRD AUTOPAY"]["paired_bank_txn_id"])
            self.assertIsNotNone(rows["AUTOMATIC PAYMENT - THANK YOU"]["paired_bank_txn_id"])

            # Re-running pair_transfers explicitly still yields 0 new pairs
            res2 = pair_transfers(slug, window_days=4, data_dir=dd)
            self.assertEqual(res2["paired_count"], 0)


class TestWave1MultiEntityFixes(unittest.TestCase):
    def test_scorp_mark_owner_draw_maps_contributions_to_3300_not_3100_aaa(self):
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "scorp-eq-2026"
            create_workspace(
                slug,
                "Summit S-Corp Inc",
                tax_year=2026,
                template="s-corp-1120s",
                data_dir=dd,
            )
            chk = add_bank_account(
                slug,
                account_code="1010",
                institution="Chase",
                last4="4444",
                kind="checking",
                opening_balance_cents=0,
                opening_date="2026-01-01",
                data_dir=dd,
            )
            csv_bytes = (
                "Date,Description,Amount\n"
                "2026-01-05,SHAREHOLDER CAPITAL INFUSION,10000.00\n"
                "2026-01-20,SHAREHOLDER DISTRIBUTION,-2500.00\n"
            ).encode("utf-8")
            imp = import_bank_csv(
                slug,
                chk["id"],
                csv_bytes,
                "jan.csv",
                opening_balance_cents=0,
                closing_balance_cents=750_000,
                data_dir=dd,
            )
            ids = _batch_txn_ids(slug, imp["batch_id"], dd)
            res = mark_owner_draw(slug, ids, data_dir=dd)
            self.assertEqual(res["assigned_accounts"][ids[0]], "3300")
            self.assertEqual(res["assigned_accounts"][ids[1]], "3200")

            # Classifier helper matches the same S-Corp equity mapping
            scorp_codes = {"3100", "3200", "3300", "1099", "6080"}
            self.assertEqual(
                _map_choice_to_account_code("OWNER_DRAW", 500_000, scorp_codes, template="s-corp-1120s"),
                "3300",
            )
            self.assertEqual(
                _map_choice_to_account_code("OWNER_DRAW", -500_000, scorp_codes, template="s-corp-1120s"),
                "3200",
            )
            self.assertEqual(
                _map_choice_to_account_code("OWNER_DRAW", 500_000, scorp_codes, template="schedule-c-cash"),
                "3100",
            )

    def test_classifier_prompt_is_template_aware_for_scorp_and_1065(self):
        sys_scorp, _, _ = build_classification_prompts(
            payee_label="METRO LANDLORD LLC",
            sample_rows=[{"txn_date": "2026-01-01", "raw_description": "METRO LANDLORD", "signed_cents": -200000}],
            enum_items=[("6080", "Salaries and Wages"), ("6110", "Rents"), ("6160", "Advertising"), ("UNSURE", "Unsure")],
            template="s-corp-1120s",
        )
        self.assertIn("6110 Rents", sys_scorp)
        self.assertIn("6080 Salaries and Wages", sys_scorp)
        self.assertIn("6160 Advertising", sys_scorp)
        self.assertNotIn("6080 Advertising", sys_scorp)
        self.assertNotIn("6090 Car & Truck", sys_scorp)

        sys_1065, _, _ = build_classification_prompts(
            payee_label="PARTNER DRAW",
            sample_rows=[{"txn_date": "2026-01-01", "raw_description": "GP PMT", "signed_cents": -300000}],
            enum_items=[("6100", "Guaranteed Payments"), ("6130", "Rent"), ("UNSURE", "Unsure")],
            template="partnership-1065",
        )
        self.assertIn("6100 Guaranteed Payments", sys_1065)
        self.assertIn("6130 Rent", sys_1065)
        self.assertNotIn("6202 Office & Property Rent", sys_1065)

    def test_smb_ask_tool_routes_scorp_through_entity_lead_sheet_within_tool_cap(self):
        self.assertLessEqual(len(SMB_ASK_TOOLS), 8)
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "scorp-ask-2026"
            ws = create_workspace(
                slug,
                "Apex S-Corp Inc",
                tax_year=2026,
                template="s-corp-1120s",
                data_dir=dd,
            )
            books_db = Path(ws["books_db"])
            post_entry(
                books_db,
                entry_date="2026-03-01",
                description="Client consulting receipt",
                lines=[
                    {"account_code": "1010", "debit": "50000.00", "credit": "0.00"},
                    {"account_code": "4010", "debit": "0.00", "credit": "50000.00"},
                ],
                fund_code="MAIN",
            )
            post_entry(
                books_db,
                entry_date="2026-03-15",
                description="Officer salary",
                lines=[
                    {"account_code": "6070", "debit": "15000.00", "credit": "0.00"},
                    {"account_code": "1010", "debit": "0.00", "credit": "15000.00"},
                ],
                fund_code="MAIN",
            )
            out = dispatch_smb_ask_tool(
                "smb_schedule_c_lead_sheet",
                {"tax_year": 2026},
                slug=slug,
                data_dir=dd,
            )
            self.assertEqual(out["template"], "s-corp-1120s")
            self.assertEqual(out["line_1a_gross_receipts"], "$50,000.00")
            self.assertEqual(out["line_7_officer_comp"], "$15,000.00")
            self.assertEqual(out["line_21_ordinary_income"], "$35,000.00")
            self.assertIn("shareholder_equity_memo", out)
            self.assertTrue(out["book_to_tax_m1_bridge"]["reconciles"])


class TestWave1PacketReadinessGate(unittest.TestCase):
    def test_packet_year_scoped_readiness_verdict_and_require_ready(self):
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "pkt-ready-2026"
            ws = create_workspace(slug, "Clean Books LLC", tax_year=2026, data_dir=dd)
            chk = add_bank_account(
                slug,
                account_code="1010",
                institution="Chase",
                last4="7777",
                kind="checking",
                opening_balance_cents=100_000,
                opening_date="2026-01-01",
                data_dir=dd,
            )
            csv_2026 = (
                "Date,Description,Amount\n"
                "2026-06-10,CLIENT REVENUE,5000.00\n"
                "2026-06-15,OFFICE DEPOT,-200.00\n"
            ).encode("utf-8")
            imp = import_bank_csv(
                slug,
                chk["id"],
                csv_2026,
                "jun2026.csv",
                opening_balance_cents=100_000,
                closing_balance_cents=580_000,
                data_dir=dd,
            )
            batch_ids = _batch_txn_ids(slug, imp["batch_id"], dd)
            t_rev, t_exp = batch_ids[0], batch_ids[1]
            approve_transactions(slug, [t_rev], target_account_code="4010", data_dir=dd)
            approve_transactions(slug, [t_exp], target_account_code="6180", data_dir=dd)
            post_ready_transactions(slug, data_dir=dd)
            finalize_reconciliation(
                slug,
                chk["id"],
                period_start="2026-06-10",
                period_end="2026-06-15",
                opening_cents=100_000,
                closing_cents=580_000,
                data_dir=dd,
            )

            # Import an unreviewed 2027 statement -> MUST NOT taint TY2026 readiness!
            csv_2027 = (
                "Date,Description,Amount\n"
                "2027-01-05,MYSTERY VENDOR 2027,-99.00\n"
            ).encode("utf-8")
            import_bank_csv(
                slug,
                chk["id"],
                csv_2027,
                "jan2027.csv",
                opening_balance_cents=580_000,
                closing_balance_cents=570_100,
                data_dir=dd,
            )

            pkt_ok = build_year_end_packet(
                slug,
                tax_year=2026,
                require_ready=True,
                data_dir=dd,
            )
            self.assertEqual(pkt_ok["readiness_verdict"], "READY")
            self.assertEqual(pkt_ok["readiness_reasons"], [])
            self.assertEqual(pkt_ok["blockers"]["needs_review_count"], 0)
            self.assertEqual(pkt_ok["blockers"]["unreconciled_batches_count"], 0)
            self.assertEqual(pkt_ok["manifest"]["readiness_verdict"], "READY")

            with zipfile.ZipFile(pkt_ok["output_path"], "r") as zf:
                manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
                cover = zf.read("00_COVER_AND_INTEGRITY.md").decode("utf-8")
            self.assertEqual(manifest["readiness_verdict"], "READY")
            self.assertIn("READY FOR TAX PREP", cover)

            # Now introduce a non-zero 1099 Transfers Clearing balance in TY2026 -> EXCEPTIONS_OPEN
            books_db = Path(ws["books_db"])
            post_entry(
                books_db,
                entry_date="2026-12-20",
                description="Unpaired transfer left in clearing",
                lines=[
                    {"account_code": "1099", "debit": "500.00", "credit": "0.00"},
                    {"account_code": "1010", "debit": "0.00", "credit": "500.00"},
                ],
                fund_code="MAIN",
            )
            out_fail = dd / "should_not_exist.zip"
            with self.assertRaises(ValueError) as ctx:
                build_year_end_packet(
                    slug,
                    tax_year=2026,
                    output_path=out_fail,
                    require_ready=True,
                    data_dir=dd,
                )
            self.assertIn("transfers_clearing_nonzero", str(ctx.exception))
            self.assertFalse(out_fail.exists())

            # Default require_ready=False still emits draft .zip with EXCEPTIONS_OPEN verdict
            pkt_draft = build_year_end_packet(slug, tax_year=2026, data_dir=dd)
            self.assertEqual(pkt_draft["readiness_verdict"], "EXCEPTIONS_OPEN")
            self.assertEqual(pkt_draft["blockers"]["transfers_clearing_balance_cents"], 50_000)
            self.assertTrue(
                any(r.startswith("transfers_clearing_nonzero:") for r in pkt_draft["readiness_reasons"])
            )


class TestWave1CalibrationMetrics(unittest.TestCase):
    def test_calibration_report_selective_accuracy_and_wrong_but_confident(self):
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            slug = "cal-w1-2026"
            create_workspace(slug, "Cal W1 LLC", tax_year=2026, data_dir=dd)
            chk = add_bank_account(
                slug,
                account_code="1010",
                institution="Chase",
                last4="8888",
                kind="checking",
                opening_balance_cents=100_000,
                opening_date="2026-01-01",
                data_dir=dd,
            )
            csv_bytes = (
                "Date,Description,Amount\n"
                "2026-03-01,VENDOR A,-10.00\n"
                "2026-03-02,VENDOR B,-20.00\n"
                "2026-03-03,VENDOR C,-30.00\n"
                "2026-03-04,VENDOR D,-40.00\n"
                "2026-03-05,VENDOR E,-50.00\n"
            ).encode("utf-8")
            imp = import_bank_csv(
                slug,
                chk["id"],
                csv_bytes,
                "mar.csv",
                opening_balance_cents=100_000,
                closing_balance_cents=85_000,
                data_dir=dd,
            )
            ids = _batch_txn_ids(slug, imp["batch_id"], dd)
            approve_transactions(slug, [ids[0]], target_account_code="5020", data_dir=dd)
            approve_transactions(slug, [ids[1]], target_account_code="6220", data_dir=dd)
            approve_transactions(slug, [ids[2]], target_account_code="6090", data_dir=dd)
            approve_transactions(slug, [ids[3]], target_account_code="6210", data_dir=dd)
            approve_transactions(slug, [ids[4]], target_account_code="6180", data_dir=dd)

            now = _utc_now_iso()
            con = open_workspace_ledger(slug, data_dir=dd)
            try:
                con.execute("BEGIN IMMEDIATE")
                events = [
                    # >=0.75: accepted
                    (ids[0], {"suggestion_source": "llm", "target_account_code": "5020", "confidence": 0.91}),
                    # >=0.75: WRONG BUT CONFIDENT (suggested 6180, human picked 6220)
                    (ids[1], {"suggestion_source": "llm", "target_account_code": "6180", "confidence": 0.88}),
                    # Legacy high-conf UNSURE abstention -> MUST normalize into <0.5, NOT >=0.75
                    (ids[2], {"suggestion_source": "llm", "target_account_code": None, "confidence": 0.94}),
                    # 0.5-0.75: accepted
                    (ids[3], {"suggestion_source": "llm", "target_account_code": "6210", "confidence": 0.65}),
                    # <0.5: abstained
                    (ids[4], {"suggestion_source": "llm", "target_account_code": None, "confidence": 0.25}),
                ]
                for bid, after in events:
                    con.execute(
                        "INSERT INTO review_events(bank_txn_id, actor, action, before_json, after_json, created_at) "
                        "VALUES (?, 'llm:qwen3', 'llm_suggest', '{}', ?, ?)",
                        (bid, json.dumps(after), now),
                    )
                con.execute("COMMIT")
            finally:
                con.close()

            rep = calibration_report(slug, min_decisions=1, data_dir=dd)
            self.assertEqual(rep["total_decisions"], 5)
            self.assertEqual(rep["committed"], 3)
            self.assertEqual(rep["accepted"], 2)
            self.assertEqual(rep["overridden"], 1)
            self.assertEqual(rep["abstained"], 2)
            self.assertEqual(rep["selective_accuracy"], 0.6667)
            self.assertEqual(rep["abstention_rate"], 0.4)
            self.assertEqual(rep["wrong_but_confident_count"], 1)
            self.assertEqual(rep["high_conf_override_rate"], 0.5)

            # High-conf bucket must NOT contain the legacy 0.94 UNSURE abstention
            self.assertEqual(rep["buckets"][">=0.75"]["abstained"], 0)
            self.assertEqual(rep["buckets"][">=0.75"]["committed"], 2)
            self.assertEqual(rep["buckets"][">=0.75"]["selective_accuracy"], 0.5)
            # Both UNSURE abstentions normalized into <0.5 with None selective_accuracy
            self.assertEqual(rep["buckets"]["<0.5"]["abstained"], 2)
            self.assertEqual(rep["buckets"]["<0.5"]["committed"], 0)
            self.assertIsNone(rep["buckets"]["<0.5"]["selective_accuracy"])

    def test_path_a_logprob_unsure_normalizes_confidence_to_low_band(self):
        class _UnsureLogprobHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                lp1 = math.log(0.96)
                lp2 = math.log(0.02)
                payload = {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"reason": "Opaque memo.", "choice": "UNSURE - Ambiguous / Manual CPA Review"}
                                )
                            },
                            "logprobs": {
                                "content": [
                                    {"token": '{"reason": "Opaque memo.", "choice": "', "logprob": -0.001, "top_logprobs": [{"token": '{"reason": "Opaque memo.", "choice": "', "logprob": -0.001}]},
                                    {
                                        "token": "UNSURE",
                                        "logprob": lp1,
                                        "top_logprobs": [
                                            {"token": "UNSURE", "logprob": lp1},
                                            {"token": "6220", "logprob": lp2},
                                        ],
                                    },
                                ]
                            },
                        }
                    ]
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _UnsureLogprobHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            res = classify_payee_group(
                base_url=f"http://127.0.0.1:{port}/v1",
                model="qwen3:8b",
                payee_label="CHECK 1061",
                sample_rows=[{"txn_date": "2026-04-01", "raw_description": "CHECK 1061", "signed_cents": -50000}],
                enum_items=[("6220", "Supplies"), ("UNSURE", "Ambiguous / Manual CPA Review")],
            )
            self.assertEqual(res["choice"], "UNSURE")
            self.assertEqual(res["confidence"], TWO_PASS_DISAGREE_CONFIDENCE)
            self.assertEqual(res["calibration_method"], "logprob_unsure")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
