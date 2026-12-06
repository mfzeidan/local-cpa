"""
Wave 3A tests:
  1. Prior-Month Category Drift Detector (`category_drift`, `drift_prior_account`,
     `drift_prior_account_name`, `drift_prior_months`, `drift_summary`)
  2. Exceptions-First Default Sort (`guardrail_block` -> `category_drift` ->
     `low_confidence` -> `uncategorized` -> `routine_rule_match`) + bucket counts
  3. Side-by-Side Evidence payload (`raw_memo`, `source_citation`, `receipts`)
     in `get_review_queue` and via the local Web API (`/api/smb/review-queue`,
     `/api/smb/receipts/file`, and `/` HTML).
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

from local_cpa.ledger import init_ledger, open_ledger
from local_cpa.receipts import attach_receipt
from local_cpa.review import (
    EXCEPTION_BUCKET_ORDER,
    approve_transactions,
    flag_ask_client,
    get_review_queue,
    post_ready_transactions,
)
from local_cpa.smb_intake import import_bank_csv
from local_cpa.web import create_server
from local_cpa.workspaces import add_bank_account, create_workspace, resolve_workspace_paths

# Minimal valid 1x1 PNG bytes for receipt attachment tests
_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestWave3ExceptionsReview(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.slug = "wave3-review-client"
        create_workspace(
            self.slug,
            display_name="Wave 3 Review Client",
            template="schedule-c-cash",
            data_dir=self.data_dir,
        )
        ba = add_bank_account(
            self.slug,
            account_code="1010",
            institution="First Local Bank",
            kind="checking",
            last4="1234",
            data_dir=self.data_dir,
        )
        self.bank_account_id = int(ba["id"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _import_csv(
        self,
        filename: str,
        csv_text: str,
        *,
        opening_cents: int,
        closing_cents: int,
        period_start: str,
        period_end: str,
    ) -> list[int]:
        res = import_bank_csv(
            self.slug,
            bank_account_id=self.bank_account_id,
            csv_bytes=csv_text.encode("utf-8"),
            filename=filename,
            opening_balance_cents=opening_cents,
            closing_balance_cents=closing_cents,
            period_start=period_start,
            period_end=period_end,
            data_dir=self.data_dir,
        )
        paths = resolve_workspace_paths(self.slug, data_dir=self.data_dir)
        con = open_ledger(paths.books_db)
        try:
            rows = con.execute(
                "SELECT id FROM bank_txns WHERE batch_id = ? ORDER BY row_num ASC",
                (int(res["batch_id"]),),
            ).fetchall()
            return [int(r["id"]) for r in rows]
        finally:
            con.close()

    def _set_review_fields(
        self,
        bank_txn_id: int,
        *,
        target_account_code: str | None = None,
        suggestion_source: str = "none",
        confidence: float | None = None,
        guardrail_flags: list[str] | None = None,
        de_minimis_flag: bool = False,
        status: str | None = None,
    ) -> None:
        paths = resolve_workspace_paths(self.slug, data_dir=self.data_dir)
        con = open_ledger(paths.books_db)
        try:
            con.execute("BEGIN IMMEDIATE")
            updates = [
                "target_account_code = ?",
                "suggestion_source = ?",
                "confidence = ?",
                "guardrail_flags_json = ?",
                "de_minimis_flag = ?",
            ]
            params: list[Any] = [
                target_account_code,
                suggestion_source,
                confidence,
                json.dumps(guardrail_flags or []),
                1 if de_minimis_flag else 0,
            ]
            if status is not None:
                updates.append("status = ?")
                params.append(status)
            params.append(bank_txn_id)
            con.execute(
                f"UPDATE txn_review SET {', '.join(updates)} WHERE bank_txn_id = ?",
                params,
            )
            con.execute("COMMIT")
        finally:
            con.close()

    def test_prior_month_category_drift_across_four_months(self) -> None:
        # Post ACME HARDWARE to 6220 Supplies in 4 distinct prior months (Jan-Apr 2026)
        bal = 1000000
        months = [
            ("2026-01", "2026-01-01", "2026-01-31", "2026-01-12"),
            ("2026-02", "2026-02-01", "2026-02-28", "2026-02-14"),
            ("2026-03", "2026-03-01", "2026-03-31", "2026-03-10"),
            ("2026-04", "2026-04-01", "2026-04-30", "2026-04-18"),
        ]
        for ym, pstart, pend, tdate in months:
            csv_text = f"Date,Description,Amount\n{tdate},ACME HARDWARE STORE #42,-120.00\n"
            tids = self._import_csv(
                f"stmt_{ym}.csv",
                csv_text,
                opening_cents=bal,
                closing_cents=bal - 12000,
                period_start=pstart,
                period_end=pend,
            )
            bal -= 12000
            tid = tids[0]
            approve_transactions(self.slug, [tid], target_account_code="6220", data_dir=self.data_dir)
            post_ready_transactions(self.slug, data_dir=self.data_dir)

        # Stage May 2026: one ACME HARDWARE suggested as 1500 (drift!) and one SAME MONTH posted
        # plus one matching 6220 (no drift).
        may_csv = (
            "Date,Description,Amount\n"
            "2026-05-05,ACME HARDWARE STORE #42,-890.00\n"
            "2026-05-09,BETA UTILITY CO,-75.00\n"
            "2026-05-15,BETA UTILITY CO,-80.00\n"
        )
        acme_may_id, beta_may_1, beta_may_2 = self._import_csv(
            "stmt_2026-05.csv",
            may_csv,
            opening_cents=bal,
            closing_cents=bal - 89000 - 7500 - 8000,
            period_start="2026-05-01",
            period_end="2026-05-31",
        )

        # Suggest 1500 Machinery & Equipment for ACME HARDWARE in May
        self._set_review_fields(
            acme_may_id,
            target_account_code="1500",
            suggestion_source="client_rule",
            confidence=0.95,
        )
        # Post beta_may_1 in May to 6250 Utilities; keep beta_may_2 staged in May with 6180
        # Same-month posting must NOT count as prior-month drift.
        approve_transactions(self.slug, [beta_may_1], target_account_code="6250", data_dir=self.data_dir)
        post_ready_transactions(self.slug, data_dir=self.data_dir)
        self._set_review_fields(
            beta_may_2,
            target_account_code="6180",
            suggestion_source="client_rule",
            confidence=0.95,
        )

        queue = get_review_queue(self.slug, status_filter="needs_review", data_dir=self.data_dir)
        by_payee = {g["norm_payee"]: g for g in queue["groups"]}

        acme_grp = next(g for p, g in by_payee.items() if "ACME HARDWARE" in p)
        self.assertTrue(acme_grp["category_drift"])
        self.assertTrue(acme_grp["has_prior_month_drift"])
        self.assertEqual(acme_grp["drift_prior_account"], "6220")
        self.assertEqual(acme_grp["drift_prior_account_name"], "Supplies")
        self.assertEqual(acme_grp["drift_prior_months"], 4)
        self.assertEqual(
            acme_grp["drift_summary"],
            "Posted to 6220 Supplies in 4 prior months → suggested 1500 Machinery & Equipment",
        )
        self.assertEqual(acme_grp["exception_bucket"], "category_drift")

        # Verify transaction-level drift fields match
        acme_txn = acme_grp["transactions"][0]
        self.assertTrue(acme_txn["category_drift"])
        self.assertEqual(acme_txn["drift_prior_account"], "6220")
        self.assertEqual(acme_txn["drift_prior_account_name"], "Supplies")
        self.assertEqual(acme_txn["drift_prior_months"], 4)
        self.assertEqual(acme_txn["drift_summary"], acme_grp["drift_summary"])

        # Same-month posted payee must NOT trigger prior-month drift
        beta_grp = next(g for p, g in by_payee.items() if "BETA UTILITY" in p)
        self.assertFalse(beta_grp["category_drift"])
        self.assertEqual(beta_grp["drift_prior_months"], 0)
        self.assertEqual(beta_grp["drift_summary"], "")
        self.assertEqual(beta_grp["exception_bucket"], "routine_rule_match")

    def test_exceptions_first_default_sort_and_bucket_counts(self) -> None:
        # Seed prior-month posted history for DRIFT VENDOR (2 prior months to 6220)
        bal = 2000000
        for ym, pstart, pend, tdate in [
            ("2026-01", "2026-01-01", "2026-01-31", "2026-01-08"),
            ("2026-02", "2026-02-01", "2026-02-28", "2026-02-08"),
        ]:
            tids = self._import_csv(
                f"prior_{ym}.csv",
                f"Date,Description,Amount\n{tdate},DRIFT SUPPLY CO,-100.00\n",
                opening_cents=bal,
                closing_cents=bal - 10000,
                period_start=pstart,
                period_end=pend,
            )
            bal -= 10000
            tid = tids[0]
            approve_transactions(self.slug, [tid], target_account_code="6220", data_dir=self.data_dir)
            post_ready_transactions(self.slug, data_dir=self.data_dir)

        # Stage 5 groups in March 2026 with intentionally inverted dollar amounts
        # (routine is largest at $5,000; guardrail is smallest at $15)
        mar_csv = (
            "Date,Description,Amount\n"
            "2026-03-02,ROUTINE CLOUD INC,-5000.00\n"
            "2026-03-03,MYSTERY LOCAL SHOP,-400.00\n"
            "2026-03-04,LOWCONF CONSULTING,-300.00\n"
            "2026-03-05,DRIFT SUPPLY CO,-200.00\n"
            "2026-03-06,GUARDRAIL DRAW PAYEE,-15.00\n"
        )
        id_routine, id_uncat, id_lowconf, id_drift, id_guardrail = self._import_csv(
            "mar_2026.csv",
            mar_csv,
            opening_cents=bal,
            closing_cents=bal - 591500,
            period_start="2026-03-01",
            period_end="2026-03-31",
        )

        # 5. routine_rule_match (high confidence, no flags, no drift)
        self._set_review_fields(
            id_routine,
            target_account_code="6271",
            suggestion_source="client_rule",
            confidence=0.98,
            guardrail_flags=[],
            de_minimis_flag=False,
        )
        # 4. uncategorized (no suggested account)
        self._set_review_fields(
            id_uncat,
            target_account_code=None,
            suggestion_source="none",
            confidence=None,
            guardrail_flags=[],
            de_minimis_flag=False,
        )
        # 3. low_confidence (confidence < 0.80)
        self._set_review_fields(
            id_lowconf,
            target_account_code="6170",
            suggestion_source="llm",
            confidence=0.62,
            guardrail_flags=[],
            de_minimis_flag=False,
        )
        # 2. category_drift (prior 6220 -> suggested 1500)
        self._set_review_fields(
            id_drift,
            target_account_code="1500",
            suggestion_source="client_rule",
            confidence=0.95,
            guardrail_flags=[],
            de_minimis_flag=False,
        )
        # 1. guardrail_block (blocking guardrail flag)
        self._set_review_fields(
            id_guardrail,
            target_account_code="6180",
            suggestion_source="client_rule",
            confidence=0.99,
            guardrail_flags=["personal_transfer_draw_hint"],
            de_minimis_flag=False,
        )

        queue = get_review_queue(self.slug, status_filter="needs_review", data_dir=self.data_dir)
        buckets = [g["exception_bucket"] for g in queue["groups"]]
        self.assertEqual(
            buckets,
            [
                "guardrail_block",
                "category_drift",
                "low_confidence",
                "uncategorized",
                "routine_rule_match",
            ],
        )
        # Verify deterministic priority ordering constant
        self.assertEqual(
            sorted(EXCEPTION_BUCKET_ORDER.keys(), key=lambda k: EXCEPTION_BUCKET_ORDER[k]),
            buckets,
        )
        self.assertEqual(queue["exception_counts"], {
            "guardrail_block": 1,
            "category_drift": 1,
            "low_confidence": 1,
            "uncategorized": 1,
            "routine_rule_match": 1,
        })
        self.assertEqual(queue["routine_count"], 1)
        self.assertEqual(queue["exception_group_count"], 4)

        # Also verify ask_client classifies as guardrail_block and sorts before needs_review routine
        flag_ask_client(self.slug, [id_uncat], question="Was this business or personal?", data_dir=self.data_dir)
        all_queue = get_review_queue(self.slug, status_filter=None, data_dir=self.data_dir)
        active_buckets = [
            g["exception_bucket"]
            for g in all_queue["groups"]
            if g["status"] in ("needs_review", "ask_client")
        ]
        self.assertEqual(active_buckets[:2], ["guardrail_block", "guardrail_block"])
        self.assertEqual(active_buckets[-1], "routine_rule_match")

    def test_evidence_payload_and_web_api(self) -> None:
        csv_text = (
            "Date,Description,Amount\n"
            "2026-04-04,HOME DEPOT #0412 PLUMBING PARTS,-142.50\n"
        )
        tid = self._import_csv(
            "april_checking.csv",
            csv_text,
            opening_cents=500000,
            closing_cents=485750,
            period_start="2026-04-01",
            period_end="2026-04-30",
        )[0]

        # Attach a PNG receipt to the bank_txn
        rc = attach_receipt(
            self.slug,
            file_bytes=_PNG_1X1,
            filename="hd_receipt_0404.png",
            bank_txn_id=tid,
            amount_cents=14250,
            receipt_date="2026-04-04",
            vendor_hint="Home Depot",
            note="Copper fittings for Job #19",
            data_dir=self.data_dir,
        )
        receipt_id = int(rc["receipt_id"])

        queue = get_review_queue(self.slug, status_filter="needs_review", data_dir=self.data_dir)
        self.assertEqual(len(queue["groups"]), 1)
        grp = queue["groups"][0]
        txn = grp["transactions"][0]

        for ev in (txn["evidence"], grp["evidence"]):
            self.assertEqual(ev["raw_memo"], "HOME DEPOT #0412 PLUMBING PARTS")
            self.assertEqual(ev["source_file"], "april_checking.csv")
            self.assertIsNone(ev["source_page"])
            self.assertEqual(ev["source_row_index"], 2)
            self.assertEqual(ev["source_citation"], "april_checking.csv#r2")
            self.assertEqual(len(ev["receipts"]), 1)
            r0 = ev["receipts"][0]
            self.assertEqual(r0["receipt_id"], receipt_id)
            self.assertEqual(r0["filename"], "hd_receipt_0404.png")
            self.assertEqual(r0["mime_type"], "image/png")
            self.assertEqual(r0["vendor_hint"], "Home Depot")
            self.assertEqual(r0["note"], "Copper fittings for Job #19")
            self.assertEqual(r0["amount_cents"], 14250)

        # Verify via live local HTTP server (127.0.0.1:0)
        ledger_db = self.root / "legacy_ledger.sqlite"
        rag_db = self.root / "legacy_rag.sqlite"
        init_ledger(ledger_db, template="schedule-c-cash")
        server = create_server(
            host="127.0.0.1",
            port=0,
            ledger_path=ledger_db,
            rag_path=rag_db,
            data_dir=self.data_dir,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        token = server.session_token
        try:
            def _get(path: str, with_token: bool = True) -> Tuple[int, str, bytes]:
                req = urllib.request.Request(base + path, method="GET")
                if with_token:
                    req.add_header("X-LocalCPA-Token", token)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.headers.get("Content-Type", ""), resp.read()

            # 1. HTML includes Side-by-Side Evidence pane
            st, _ct, html_bytes = _get("/", with_token=False)
            self.assertEqual(st, 200)
            self.assertIn(b'id="review-evidence-pane"', html_bytes)

            # 2. Review queue API returns exception_counts + evidence + receipts
            st, _ct, q_bytes = _get(f"/api/smb/review-queue?slug={self.slug}&status=needs_review")
            self.assertEqual(st, 200)
            payload = json.loads(q_bytes.decode("utf-8"))
            self.assertIn("exception_counts", payload)
            self.assertIn("routine_count", payload)
            self.assertEqual(payload["groups"][0]["evidence"]["source_citation"], "april_checking.csv#r2")
            self.assertEqual(payload["groups"][0]["evidence"]["receipts"][0]["filename"], "hd_receipt_0404.png")

            # 3. Receipt file preview endpoint returns PNG bytes with token and 403 without token
            st, ct, png_bytes = _get(f"/api/smb/receipts/file?slug={self.slug}&receipt_id={receipt_id}")
            self.assertEqual(st, 200)
            self.assertEqual(ct, "image/png")
            self.assertEqual(png_bytes, _PNG_1X1)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                _get(f"/api/smb/receipts/file?slug={self.slug}&receipt_id={receipt_id}", with_token=False)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
