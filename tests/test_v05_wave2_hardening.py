"""Tests for LocalCPA v0.5.0 Wave 2 Hardening, Cloud Coexistence & Pre-Busy-Season UX."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET
import zipfile

from local_cpa import cli
from local_cpa.agent_mcp import (
    MAX_MCP_SESSIONS,
    create_mcp_http_server,
    handle_smb_agent_tool_call,
)
from local_cpa.ledger import open_ledger, post_entry
from local_cpa.packet import build_year_end_packet, get_close_readiness
from local_cpa.pdf_intake import _extract_rows_from_table
from local_cpa.reconcile import finalize_reconciliation, save_draft_reconciliation
from local_cpa.reports import entity_lead_sheet, estimate_1040_es_safe_harbor
from local_cpa.review import (
    approve_transactions,
    upsert_rule,
    flag_ask_client,
    get_review_queue,
    import_ask_client_answers,
    list_rules,
    post_ready_transactions,
    reclass_posted_entry,
    signoff_review_transactions,
    split_transaction,
    upsert_vendor,
)
from local_cpa.schema_smb import set_period_lock, set_workspace_policy
from local_cpa.setup_wizard import configure_mcp_client
from local_cpa.smb_chat_tools import seed_demo_workspace
from local_cpa.smb_intake import import_bank_feed_json
from local_cpa.tax_1099 import compute_1099_nec_worksheet, export_ask_client_sheet
from local_cpa.workspaces import (
    add_bank_account,
    add_est_tax_payment,
    create_workspace,
    get_tax_profile,
    resolve_workspace_paths,
    upsert_tax_profile,
)
from local_cpa.xlsx_export import export_workpapers_xlsx
from local_cpa.web import create_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def _start_mcp(
    *,
    data_dir: Path,
    inbox_dir: Path,
    bearer_token: Optional[str] = "wave2-token",
    allow_ledger_writes: bool = False,
) -> Tuple[Any, threading.Thread, str, int]:
    srv = create_mcp_http_server(
        host="127.0.0.1",
        port=0,
        profile="smb-agent",
        bearer_token=bearer_token,
        allow_ledger_writes=allow_ledger_writes,
        data_dir=data_dir,
        inbox_dir=inbox_dir,
    )
    host, port = srv.server_address[0], int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, host, port


def _stop_mcp(srv: Any, t: threading.Thread) -> None:
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


class TestWave2SecurityAndCloudCoexistence(unittest.TestCase):
    """Covers Critical/High security guards and non-hostile cloud client helpers."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.inbox_dir = self.root / "inbox"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_seed_demo_overwrite_refuses_non_demo_client_vault(self) -> None:
        create_workspace(
            "acme-medical-pc",
            display_name="Acme Medical PC",
            template="s-corp-1120s",
            tax_year=2026,
            data_dir=self.data_dir,
        )
        # Direct API refuses destructive overwrite on non-demo slug
        with self.assertRaises(ValueError) as ctx:
            seed_demo_workspace(
                slug="acme-medical-pc",
                overwrite=True,
                data_dir=self.data_dir,
            )
        self.assertIn("refusing", str(ctx.exception).lower())

        # Tier B MCP draft mode also refuses overwrite=True even on demo slug without allow_ledger_writes
        with self.assertRaises(PermissionError):
            handle_smb_agent_tool_call(
                "smb_create_workspace",
                {"seed_demo": True, "overwrite": True},
                data_dir=self.data_dir,
                inbox_dir=self.inbox_dir,
                allow_ledger_writes=False,
            )

        # Canonical demo workspace succeeds and remains re-seedable when writes are allowed
        seeded1 = seed_demo_workspace(data_dir=self.data_dir, overwrite=False)
        self.assertEqual(seeded1["slug"], "apex-plumbing-demo")
        seeded2 = handle_smb_agent_tool_call(
            "smb_create_workspace",
            {"seed_demo": True, "overwrite": True},
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            allow_ledger_writes=True,
        )
        self.assertEqual(seeded2["slug"], "apex-plumbing-demo")

    def test_streamable_http_mcp_dns_rebinding_cross_port_origin_415_411_and_lru(self) -> None:
        srv, t, host, port = _start_mcp(
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            bearer_token="wave2-secret",
        )
        self.addCleanup(_stop_mcp, srv, t)

        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")

        # 1. Host header DNS-rebinding blocked on GET /health AND POST /mcp -> 403
        for method, path in (("GET", "/health"), ("POST", "/mcp")):
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.putrequest(method, path, skip_host=True)
                conn.putheader("Host", "attacker-rebind.invalid:8743")
                if method == "POST":
                    conn.putheader("Authorization", "Bearer wave2-secret")
                    conn.putheader("Content-Type", "application/json")
                    conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body if method == "POST" else None)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 403, f"Expected 403 for spoofed Host on {method} {path}")
            finally:
                conn.close()

        # 2. Cross-port localhost Origin blocked -> 403 (prevents cross-port dev server CSRF)
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/mcp",
                body=body,
                headers={
                    "Authorization": "Bearer wave2-secret",
                    "Origin": "http://127.0.0.1:3000",
                    "Content-Type": "application/json",
                },
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
        finally:
            conn.close()

        # Exact bound Origin succeeds -> 200
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/mcp",
                body=body,
                headers={
                    "Authorization": "Bearer wave2-secret",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                },
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
        finally:
            conn.close()

        # 3. Wrong Content-Type -> 415 Unsupported Media Type
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/mcp",
                body=body,
                headers={
                    "Authorization": "Bearer wave2-secret",
                    "Content-Type": "text/plain",
                },
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 415)
        finally:
            conn.close()

        # 4. Missing Content-Length -> 411 Length Required (never hangs HTTP/1.1 socket)
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.putrequest("POST", "/mcp")
            conn.putheader("Authorization", "Bearer wave2-secret")
            conn.putheader("Content-Type", "application/json")
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 411)
        finally:
            conn.close()

        # 5. Session table is LRU-bounded to MAX_MCP_SESSIONS (256)
        init_payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "lru-test", "version": "1.0"},
                },
            }
        ).encode("utf-8")
        conn = http.client.HTTPConnection(host, port, timeout=5)
        first_sid = ""
        try:
            for idx in range(MAX_MCP_SESSIONS + 5):
                conn.request(
                    "POST",
                    "/mcp",
                    body=init_payload,
                    headers={
                        "Authorization": "Bearer wave2-secret",
                        "Content-Type": "application/json",
                    },
                )
                resp = conn.getresponse()
                sid = resp.getheader("Mcp-Session-Id") or ""
                resp.read()
                self.assertEqual(resp.status, 200)
                if idx == 0:
                    first_sid = sid
            self.assertLessEqual(len(srv.sessions), MAX_MCP_SESSIONS)
            self.assertNotIn(first_sid, srv.sessions)
        finally:
            conn.close()

    def test_cloud_setup_helpers_grok_and_codex_are_available(self) -> None:
        grok_cfg = configure_mcp_client("grok", acknowledge_cloud_egress=True)
        self.assertEqual(grok_cfg["client"], "grok")
        self.assertIn("grok mcp add", grok_cfg["register_command"])
        self.assertIn("Authorization: Bearer", grok_cfg["register_command"])
        self.assertIn("Business owners closing their own books", grok_cfg["privacy_notice"])

        codex_cfg = configure_mcp_client("codex", acknowledge_cloud_egress=True)
        self.assertEqual(codex_cfg["client"], "codex")
        self.assertIn("local-cpa-agent", codex_cfg["snippet"]["mcpServers"])
        self.assertIn("smb-agent", codex_cfg["snippet"]["mcpServers"]["local-cpa-agent"]["args"])

    def test_desktop_launcher_cli_passthrough_and_web_endpoints(self) -> None:
        # 1. Packaged desktop_launcher.py seamlessly delegates CLI/MCP subcommands
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "packaging" / "desktop_launcher.py"), "setup", "--client", "grok", "--acknowledge-cloud-egress"],
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(REPO_ROOT / "src")},
            check=True,
        )
        grok_out = json.loads(proc.stdout)
        self.assertEqual(grok_out["client"], "grok")

        # 2. Live loopback Web server endpoints: seed-demo guard, import-client-answers, and workpapers.xlsx
        create_workspace("real-firm-client", "Real Firm Client", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        srv = create_server(
            host="127.0.0.1",
            port=0,
            ledger_path=self.data_dir / "legacy.sqlite",
            rag_path=self.data_dir / "rag.sqlite",
            data_dir=self.data_dir,
        )
        port = srv.server_address[1]
        token = srv.session_token
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), th.join(timeout=2)))

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"

        def _req(path: str, body: Any = None) -> Tuple[int, bytes, Any]:
            headers = {"X-LocalCPA-Token": token}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(base + path, data=data, headers=headers)
            with opener.open(req, timeout=15) as r:
                return r.status, r.read(), r.headers

        # Refuses destructive overwrite on real client slug over HTTP
        with self.assertRaises(urllib.error.HTTPError) as ctx_err:
            _req("/api/smb/seed-demo", {"slug": "real-firm-client", "overwrite": True})
        self.assertEqual(ctx_err.exception.code, 400)
        ctx_err.exception.close()

        # Seeds canonical demo workspace, imports client Q&A answers, and downloads .xlsx workbook
        st_seed, _, _ = _req("/api/smb/seed-demo", {"overwrite": False})
        self.assertEqual(st_seed, 200)

        st_xlsx, raw_xlsx, hdrs = _req("/api/smb/reports/workpapers.xlsx?slug=apex-plumbing-demo&tax_year=2026")
        self.assertEqual(st_xlsx, 200)
        self.assertIn("spreadsheetml.sheet", hdrs.get("Content-Type", ""))
        with zipfile.ZipFile(io.BytesIO(raw_xlsx), "r") as zf:
            self.assertIn("xl/workbook.xml", zf.namelist())

        # Resolve the demo workspace's open ask_client item via /api/smb/review/import-client-answers
        ask_q = get_review_queue("apex-plumbing-demo", status_filter="ask_client", data_dir=self.data_dir)
        ask_tid = ask_q["groups"][0]["bank_txn_ids"][0]
        st_imp, raw_imp, _ = _req(
            "/api/smb/review/import-client-answers",
            {
                "slug": "apex-plumbing-demo",
                "answers": [{"bank_txn_id": ask_tid, "answer": "Water heater delivery for oak st"}],
            },
        )
        self.assertEqual(st_imp, 200)
        self.assertEqual(json.loads(raw_imp.decode("utf-8"))["resolved_count"], 1)


class TestWave2MultiEntityTaxAndAccounting(unittest.TestCase):
    """Covers S-Corp/1065/Schedule E firm rules, 1040-ES entity math, 1099-NEC, and close locks."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_firm_rules_template_translation_and_isolation(self) -> None:
        # 1. Create a Schedule C workspace and save a firm rule to 6080 (Insurance)
        create_workspace("sched-c-shop", "Sched C Shop", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        upsert_rule(
            "sched-c-shop",
            pattern="HARTFORD BUSINESS INS",
            target_account_code="6080",
            scope="firm",
            auto_approve=True,
            data_dir=self.data_dir,
        )

        # 2. Create an S-Corp workspace and a Schedule E workspace
        create_workspace("scorp-agency", "SCorp Agency", template="s-corp-1120s", tax_year=2026, data_dir=self.data_dir)
        create_workspace("rental-duplex", "Rental Duplex", template="schedule-e-rental", tax_year=2026, data_dir=self.data_dir)

        # Add a Schedule-E-specific firm rule on 6193 (Cleaning & Maintenance on Sched E, vs Meals on S-Corp!)
        upsert_rule(
            "rental-duplex",
            pattern="SPARKLE TURNOVER CLEANING",
            target_account_code="6193",
            scope="firm",
            auto_approve=True,
            data_dir=self.data_dir,
        )

        # Verify S-Corp translates Schedule C 6080 -> 6160 (Insurance, Other) and does NOT inherit Schedule E 6193!
        scorp_rules = list_rules("scorp-agency", include_firm=True, data_dir=self.data_dir)
        by_pat = {r["pattern"]: r["target_account_code"] for r in scorp_rules}
        self.assertEqual(by_pat.get("HARTFORD BUSINESS INS"), "6160")
        self.assertNotIn("SPARKLE TURNOVER CLEANING", by_pat)

        # Ingest matching feed on S-Corp and verify auto-coding lands on 6160 (not 6080 Interest!)
        ba = add_bank_account(
            "scorp-agency",
            account_code="1010",
            account_name="Checking",
            opening_balance_cents=500000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        import_bank_feed_json(
            "scorp-agency",
            bank_account_id=ba["id"],
            transactions=[
                {"date": "2026-02-10", "description": "HARTFORD BUSINESS INS", "signed_cents": -125000},
            ],
            opening_balance_cents=500000,
            closing_balance_cents=375000,
            period_start="2026-02-01",
            period_end="2026-02-28",
            data_dir=self.data_dir,
        )
        q = get_review_queue("scorp-agency", data_dir=self.data_dir)
        self.assertEqual(len(q["groups"]), 1)
        self.assertEqual(q["groups"][0]["suggested_account_code"], "6160")

    def test_entity_aware_1040_es_scorp_1065_schedule_e_and_nullable_sstb(self) -> None:
        # 1. S-Corp: $300k revenue (4010) - $100k Officer Comp (6070) = $200k K-1 Box 1 ordinary income
        #    Must have $0 Schedule SE tax AND pass $100k W-2 wages into § 199A QBI wage cap!
        create_workspace("scorp-tax", "SCorp Tax", template="s-corp-1120s", tax_year=2026, data_dir=self.data_dir)
        scorp_db = resolve_workspace_paths("scorp-tax", data_dir=self.data_dir).books_db
        post_entry(
            scorp_db,
            "2026-03-15",
            "MAIN",
            "Client revenue & officer payroll",
            [
                {"account_code": "1010", "debit": "200000.00"},
                {"account_code": "6070", "debit": "100000.00"},
                {"account_code": "4010", "credit": "300000.00"},
            ],
        )

        # Set high other W-2 income ($220k) so TI crosses single § 199A threshold -> W-2 wage cap applies,
        # and verify nullable `is_sstb=None` triggers NEEDS_FACTS ($0 QBI) first:
        upsert_tax_profile(
            "scorp-tax",
            tax_year=2026,
            filing_status="single",
            w2_wages_cents=22000000,
            is_sstb=None,
            data_dir=self.data_dir,
        )
        prof = get_tax_profile("scorp-tax", tax_year=2026, data_dir=self.data_dir)
        self.assertIsNone(prof["tax_profile"]["is_sstb"])

        es_needs_facts = estimate_1040_es_safe_harbor("scorp-tax", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(es_needs_facts["entity_type"], "s_corp")
        self.assertEqual(es_needs_facts["se_tax_cents"], 0)
        self.assertEqual(es_needs_facts["qbi_deduction_cents"], 0)
        self.assertTrue(any("NEEDS_FACTS" in a for a in es_needs_facts["advisories"]))

        # Now confirm is_sstb=False -> S-Corp 6050 ($100k officer W-2) enables $40k QBI (min(20%*$200k=$40k, 50%*$100k=$50k))!
        upsert_tax_profile("scorp-tax", tax_year=2026, is_sstb=False, data_dir=self.data_dir)
        add_est_tax_payment(
            "scorp-tax",
            tax_year=2026,
            quarter=1,
            paid_date="2026-04-15",
            amount_cents=1500000,
            data_dir=self.data_dir,
        )
        es_confirmed = estimate_1040_es_safe_harbor("scorp-tax", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(es_confirmed["se_tax_cents"], 0)
        self.assertEqual(es_confirmed["entity_qbi_w2_wages_cents"], 10000000)
        self.assertEqual(es_confirmed["qbi_deduction_cents"], 4000000)
        self.assertEqual(es_confirmed["payments_made_cents"], 1500000)

        # 2. Partnership (1065): $150k gross - $40k Guaranteed Payments (6100) = $110k Ordinary Income
        #    § 199A(c)(4)(B) excludes Guaranteed Payments from QBI ($110k less half SE tax), while SE base includes $150k!
        create_workspace("part-1065", "Part 1065", template="partnership-1065", tax_year=2026, data_dir=self.data_dir)
        p_db = resolve_workspace_paths("part-1065", data_dir=self.data_dir).books_db
        post_entry(
            p_db,
            "2026-05-01",
            "MAIN",
            "Consulting & partner guaranteed payment",
            [
                {"account_code": "1010", "debit": "110000.00"},
                {"account_code": "6100", "debit": "40000.00"},
                {"account_code": "4010", "credit": "150000.00"},
            ],
        )
        es_1065 = estimate_1040_es_safe_harbor("part-1065", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(es_1065["entity_type"], "partnership")
        self.assertEqual(es_1065["projected_guaranteed_payments_cents"], 4000000)
        self.assertEqual(es_1065["qbi_base_cents"], 11000000 - es_1065["deductible_half_se_cents"])
        self.assertGreater(es_1065["se_tax_cents"], 0)

        # 3. Schedule E Rental: passive rental net income has $0 Schedule SE tax (IRC § 1402(a)(1))
        create_workspace("sched-e-prop", "Sched E Prop", template="schedule-e-rental", tax_year=2026, data_dir=self.data_dir)
        e_db = resolve_workspace_paths("sched-e-prop", data_dir=self.data_dir).books_db
        post_entry(
            e_db,
            "2026-06-01",
            "PROP_A",
            "Rental income",
            [
                {"account_code": "1010", "debit": "48000.00"},
                {"account_code": "4010", "credit": "48000.00"},
            ],
        )
        es_rental = estimate_1040_es_safe_harbor("sched-e-prop", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(es_rental["entity_type"], "schedule_e")
        self.assertEqual(es_rental["se_tax_cents"], 0)

    def test_unmapped_contra_revenue_reduces_net_income_on_entity_lead_sheet(self) -> None:
        create_workspace("scorp-contra", "SCorp Contra", template="s-corp-1120s", tax_year=2026, data_dir=self.data_dir)
        db = resolve_workspace_paths("scorp-contra", data_dir=self.data_dir).books_db
        con = open_ledger(db)
        try:
            con.execute(
                "INSERT INTO accounts (code, name, acct_type, normal_side) VALUES ('4095', 'Custom Rebates', 'CONTRA_REVENUE', 'DR')"
            )
            con.commit()
        finally:
            con.close()
        post_entry(
            db,
            "2026-03-01",
            "MAIN",
            "Gross sales with custom rebate",
            [
                {"account_code": "1010", "debit": "9000.00"},
                {"account_code": "4095", "debit": "1000.00"},
                {"account_code": "4010", "credit": "10000.00"},
            ],
        )

        ls = entity_lead_sheet("scorp-contra", tax_year=2026, data_dir=self.data_dir)
        # $10,000 gross - $1,000 contra-revenue = $9,000 net income (NOT $11,000!)
        self.assertEqual(ls["tax_net_income_cents"], 900000)
        self.assertEqual(ls["book_to_tax_bridge"]["book_net_income_cents"], 900000)
        self.assertTrue(ls["book_to_tax_bridge"]["reconciles"])

    def test_1099_nec_reclass_cancellation_and_split_multi_vendor_attribution(self) -> None:
        create_workspace("nec-test", "NEC Test", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        ba = add_bank_account(
            "nec-test",
            account_code="1010",
            account_name="Checking",
            opening_balance_cents=500000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        v_contractor = upsert_vendor(
            "nec-test",
            name="Apex Freelance Dev",
            tax_classification="individual_sole_prop",
            w9_status="received",
            tin_last4="4321",
            data_dir=self.data_dir,
        )
        v_landlord = upsert_vendor(
            "nec-test",
            name="Metro Office Landlord",
            tax_classification="partnership_llc",
            w9_status="received",
            tin_last4="9988",
            data_dir=self.data_dir,
        )

        # Import 2 outflows:
        #   - $800 initially coded to 6110 (Contract Labor, track_1099=1), then reclassed to 6220 (Supplies, track_1099=0)
        #   - $1,500 split: $900 to contractor (6110) + $600 to supplier/landlord (6220)
        import_bank_feed_json(
            "nec-test",
            bank_account_id=ba["id"],
            transactions=[
                {"date": "2026-03-05", "description": "CHECK 1041 MISCODED", "signed_cents": -80000},
                {"date": "2026-03-12", "description": "COMBINED WIRE DISBURSEMENT", "signed_cents": -150000},
            ],
            opening_balance_cents=500000,
            closing_balance_cents=270000,
            period_start="2026-03-01",
            period_end="2026-03-31",
            data_dir=self.data_dir,
        )
        q = get_review_queue("nec-test", data_dir=self.data_dir)
        by_desc = {t["raw_description"]: t["bank_txn_id"] for g in q["groups"] for t in g["transactions"]}

        approve_transactions(
            "nec-test",
            [by_desc["CHECK 1041 MISCODED"]],
            target_account_code="6110",
            vendor_id=v_contractor["id"],
            data_dir=self.data_dir,
        )
        split_transaction(
            "nec-test",
            by_desc["COMBINED WIRE DISBURSEMENT"],
            [
                {"account_code": "6110", "signed_cents": -90000, "vendor_id": v_contractor["id"], "memo": "Dev milestone"},
                {"account_code": "6220", "signed_cents": -60000, "vendor_id": v_landlord["id"], "memo": "Job supplies"},
            ],
            data_dir=self.data_dir,
        )
        posted = post_ready_transactions("nec-test", actor="preparer", data_dir=self.data_dir)
        miscoded_eid = next(
            e["entry_id"]
            for e in posted["entries"]
            if by_desc["CHECK 1041 MISCODED"] in e["bank_txn_ids"]
        )

        # Reclass the $800 transaction from 6110 (1099-NEC) -> 6220 (non-1099-NEC supplies)
        reclass_posted_entry(
            "nec-test",
            miscoded_eid,
            from_account_code="6110",
            to_account_code="6220",
            amount_cents=80000,
            reclass_date="2026-03-31",
            reason="Actually job supplies check",
            vendor_id=v_contractor["id"],
            actor="reviewer",
            data_dir=self.data_dir,
        )

        nec = compute_1099_nec_worksheet("nec-test", tax_year=2026, data_dir=self.data_dir)
        by_vendor = {v["vendor_id"]: v for v in nec["vendors"]}
        # Contractor must have ONLY the $900 split line ($800 reclassed out to 6220 cancelled cleanly!)
        self.assertEqual(by_vendor[v_contractor["id"]]["reportable_rail_cents"], 90000)

    def test_period_hard_lock_not_clobbered_by_soft_lock_and_stale_reconciliation_blocks_close(self) -> None:
        create_workspace("lock-test", "Lock Test", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        ba = add_bank_account(
            "lock-test",
            account_code="1010",
            account_name="Checking",
            opening_balance_cents=100000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        finalize_reconciliation(
            "lock-test",
            ba["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=100000,
            closing_cents=100000,
            reconciled_by="cpa",
            data_dir=self.data_dir,
        )
        db = resolve_workspace_paths("lock-test", data_dir=self.data_dir).books_db
        # Hard lock Jan, then soft lock Feb: Jan MUST remain SQLite trigger-locked!
        set_period_lock(db, "hard_lock", "2026-01-31", "Jan closed", actor="cpa")
        set_period_lock(db, "soft_lock", "2026-02-28", "Feb soft review", actor="cpa")

        with self.assertRaises(sqlite3.IntegrityError):
            post_entry(
                db,
                "2026-01-15",
                "MAIN",
                "Should fail hard_lock trigger",
                [
                    {"account_code": "6140", "debit": "50.00"},
                    {"account_code": "1010", "credit": "50.00"},
                ],
            )

        # Reopen lock and post an entry in Jan AFTER reconciliation was finalized -> reconciliation becomes stale!
        set_period_lock(db, "reopen", "2026-01-31", "Adjustment", actor="cpa")
        post_entry(
            db,
            "2026-01-20",
            "MAIN",
            "Late bank fee",
            [
                {"account_code": "6272", "debit": "25.00"},
                {"account_code": "1010", "credit": "25.00"},
            ],
        )

        readiness = get_close_readiness("lock-test", tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(readiness["verdict"], "EXCEPTIONS_OPEN")
        self.assertFalse(readiness["ready"])
        self.assertEqual(readiness["counts"]["stale_reconciliations_count"], 1)
        self.assertTrue(any("stale_reconciliations" in str(b) for b in readiness["blockers"]))

    def test_self_bank_account_coding_and_two_step_signoff_guards(self) -> None:
        create_workspace("ctrl-test", "Ctrl Test", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        ba = add_bank_account(
            "ctrl-test",
            account_code="1010",
            account_name="Checking",
            opening_balance_cents=200000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        import_bank_feed_json(
            "ctrl-test",
            bank_account_id=ba["id"],
            transactions=[{"date": "2026-01-10", "description": "OFFICE DEPOT", "signed_cents": -5000}],
            opening_balance_cents=200000,
            closing_balance_cents=195000,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        tid = get_review_queue("ctrl-test", data_dir=self.data_dir)["groups"][0]["bank_txn_ids"][0]

        # Self-coding to the bank account's own GL code (1010) must be rejected
        with self.assertRaises(ValueError):
            approve_transactions("ctrl-test", [tid], target_account_code="1010", data_dir=self.data_dir)
        with self.assertRaises(ValueError):
            split_transaction(
                "ctrl-test",
                tid,
                [
                    {"account_code": "1010", "signed_cents": -2500},
                    {"account_code": "6140", "signed_cents": -2500},
                ],
                data_dir=self.data_dir,
            )

        # Two-step sign-off blocks unreviewed reclass AND altered reconciliation draft numbers
        db = resolve_workspace_paths("ctrl-test", data_dir=self.data_dir).books_db
        set_workspace_policy(db, require_two_step_signoff=True, actor="partner_rev")
        approve_transactions(
            "ctrl-test",
            [tid],
            target_account_code="6140",
            actor="staff_prep",
            data_dir=self.data_dir,
        )
        signoff_review_transactions("ctrl-test", [tid], reviewer="partner_rev", data_dir=self.data_dir)
        posted = post_ready_transactions("ctrl-test", actor="partner_rev", data_dir=self.data_dir)
        eid = posted["entry_ids"][0]

        with self.assertRaises(ValueError):
            reclass_posted_entry(
                "ctrl-test",
                eid,
                from_account_code="6140",
                to_account_code="6180",
                amount_cents=5000,
                reclass_date="2026-01-31",
                reason="No second reviewer",
                actor="staff_prep",
                data_dir=self.data_dir,
            )

        save_draft_reconciliation(
            "ctrl-test",
            ba["id"],
            period_start="2026-01-01",
            period_end="2026-01-31",
            opening_cents=200000,
            closing_cents=195000,
            prepared_by="staff_prep",
            data_dir=self.data_dir,
        )
        # Partner tries to finalize with altered closing_cents without matching draft -> rejected
        with self.assertRaises(ValueError):
            finalize_reconciliation(
                "ctrl-test",
                ba["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=200000,
                closing_cents=190000,
                reconciled_by="partner_rev",
                data_dir=self.data_dir,
            )

    def test_pdf_mixed_unsigned_charges_and_negative_payment_card_table(self) -> None:
        table = [
            ["Trans Date", "Description", "Amount"],
            ["03/04/2026", "HOME DEPOT #4102", "245.00"],
            ["03/12/2026", "GITHUB INC", "20.00"],
            ["03/25/2026", "AUTOPAY PAYMENT - THANK YOU", "-265.00"],
        ]
        rows = _extract_rows_from_table(
            table,
            1,
            period_start="2026-03-01",
            period_end="2026-03-31",
            account_kind="credit_card",
            sign_convention="positive_inflow",
            detected_bank="Chase",
        )
        self.assertEqual([r["signed_cents"] for r in rows], [-24500, -2000, 26500])


class TestWave2PreBusySeasonUXFeatures(unittest.TestCase):
    """Covers UX Features 1, 2, and 3: Prior-Month Drift, Round-Trip Ask-Client Import, and Live-Formula .xlsx."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.inbox_dir = self.root / "inbox"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ux1_prior_month_coding_drift_badges_in_queue_and_compact_mcp(self) -> None:
        create_workspace("drift-ws", "Drift WS", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        ba = add_bank_account(
            "drift-ws",
            account_code="1010",
            account_name="Checking",
            opening_balance_cents=500000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        # Month 1: post ACME CLOUD SERVICES to 6180 (Utilities / Software) without creating a rule
        import_bank_feed_json(
            "drift-ws",
            bank_account_id=ba["id"],
            transactions=[{"date": "2026-01-15", "description": "ACME CLOUD SERVICES", "signed_cents": -19900}],
            opening_balance_cents=500000,
            closing_balance_cents=480100,
            period_start="2026-01-01",
            period_end="2026-01-31",
            data_dir=self.data_dir,
        )
        m1_tid = get_review_queue("drift-ws", data_dir=self.data_dir)["groups"][0]["bank_txn_ids"][0]
        approve_transactions(
            "drift-ws",
            [m1_tid],
            target_account_code="6180",
            create_rule=False,
            data_dir=self.data_dir,
        )
        post_ready_transactions("drift-ws", actor="cpa", data_dir=self.data_dir)

        # Now add a rule pointing ACME CLOUD SERVICES to 6080 (Advertising) and import Month 2 -> DRIFT!
        upsert_rule(
            "drift-ws",
            pattern="ACME CLOUD SERVICES",
            target_account_code="6080",
            scope="client",
            auto_approve=False,
            data_dir=self.data_dir,
        )
        import_bank_feed_json(
            "drift-ws",
            bank_account_id=ba["id"],
            transactions=[{"date": "2026-02-15", "description": "ACME CLOUD SERVICES", "signed_cents": -19900}],
            opening_balance_cents=480100,
            closing_balance_cents=460200,
            period_start="2026-02-01",
            period_end="2026-02-28",
            data_dir=self.data_dir,
        )

        q = get_review_queue("drift-ws", data_dir=self.data_dir)
        self.assertEqual(q["drift_group_count"], 1)
        g = q["groups"][0]
        self.assertTrue(g["has_prior_month_drift"])
        self.assertEqual(g["prior_posted_account_code"], "6180")
        self.assertTrue(g["transactions"][0]["prior_month_drift"])

        compact = handle_smb_agent_tool_call(
            "smb_review_queue",
            {"slug": "drift-ws", "compact": True},
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            allow_ledger_writes=False,
        )
        self.assertEqual(compact["drift_group_count"], 1)
        self.assertTrue(compact["groups"][0]["has_prior_month_drift"])
        self.assertEqual(compact["groups"][0]["prior_posted_account_code"], "6180")

    def test_ux2_round_trip_ask_client_sheet_csv_import_and_cli_mcp_parity(self) -> None:
        create_workspace("ask-ws", "Ask WS", template="schedule-c-cash", tax_year=2026, data_dir=self.data_dir)
        ba = add_bank_account(
            "ask-ws",
            account_code="1010",
            account_name="Checking",
            opening_balance_cents=300000,
            opening_date="2026-01-01",
            data_dir=self.data_dir,
        )
        import_bank_feed_json(
            "ask-ws",
            bank_account_id=ba["id"],
            transactions=[
                {"date": "2026-03-02", "description": "MYSTERY CHECK #204", "signed_cents": -45000},
                {"date": "2026-03-09", "description": "VENMO TRANSFER *JANE", "signed_cents": -30000},
            ],
            opening_balance_cents=300000,
            closing_balance_cents=225000,
            period_start="2026-03-01",
            period_end="2026-03-31",
            data_dir=self.data_dir,
        )
        q = get_review_queue("ask-ws", data_dir=self.data_dir)
        tids = [g["bank_txn_ids"][0] for g in q["groups"]]
        flag_ask_client(
            "ask-ws",
            tids,
            "What was this payment for?",
            data_dir=self.data_dir,
        )

        # Export CSV sheet
        exported = export_ask_client_sheet("ask-ws", fmt="csv", data_dir=self.data_dir)
        lines = exported.splitlines()
        self.assertEqual(len(lines), 3)

        # Client fills in answer on row 1 (including leading '+' to test formula-escape stripping) and leaves row 2 blank
        filled_csv = lines[0] + "\n" + lines[1] + '"+Jobsite plumbing valves for Smith remodel"\n' + lines[2] + "\n"
        res = import_ask_client_answers(
            "ask-ws",
            csv_text=filled_csv,
            actor="client_csv_upload",
            data_dir=self.data_dir,
        )
        self.assertEqual(res["resolved_count"], 1)
        self.assertEqual(res["skipped_blank_count"], 1)

        # Fill second answer via Agent MCP `smb_triage_transactions(action="import_client_answers")`
        resolved_ids = [r["bank_txn_id"] for r in res["resolved"]]
        remaining_tid = tids[1] if tids[0] in resolved_ids else tids[0]
        mcp_res = handle_smb_agent_tool_call(
            "smb_triage_transactions",
            {
                "slug": "ask-ws",
                "action": "import_client_answers",
                "answers": [{"bank_txn_id": remaining_tid, "answer": "Personal reimbursement (owner draw)"}],
            },
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            allow_ledger_writes=False,
        )
        self.assertEqual(mcp_res["resolved_count"], 1)

    def test_ux3_pure_stdlib_xlsx_workbook_formulas_determinism_and_packet_bundle(self) -> None:
        seed_demo_workspace(data_dir=self.data_dir, overwrite=False)

        # 1. Byte-for-byte determinism across repeated exports
        e1 = export_workpapers_xlsx("apex-plumbing-demo", tax_year=2026, output_path=self.root / "w1.xlsx", data_dir=self.data_dir)
        e2 = export_workpapers_xlsx("apex-plumbing-demo", tax_year=2026, output_path=self.root / "w2.xlsx", data_dir=self.data_dir)
        b1 = Path(e1["output_path"]).read_bytes()
        b2 = Path(e2["output_path"]).read_bytes()
        self.assertEqual(b1, b2)

        # 2. Valid OpenXML ZIP with 6 CPA tabs and live <f>SUM(...)</f> formulas
        with zipfile.ZipFile(io.BytesIO(b1), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/styles.xml", names)
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            ns = {"ss": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            sheet_names = [el.attrib["name"] for el in wb_root.findall(".//ss:sheet", ns)]
            self.assertEqual(
                sheet_names,
                [
                    "Cover_TieOut",
                    "Tax_Lead_Sheet",
                    "PnL_Book_vs_Tax",
                    "Balance_Sheet",
                    "1099_NEC",
                    "Recon_CashFlow",
                    "General_Ledger",
                ],
            )
            pnl_xml = zf.read("xl/worksheets/sheet3.xml").decode("utf-8")
            bs_xml = zf.read("xl/worksheets/sheet4.xml").decode("utf-8")
            self.assertIn("<f>SUM(", pnl_xml)
            self.assertIn("<f>SUM(", bs_xml)

        # 3. Export via CLI `export-xlsx` and Agent MCP `smb_export_packet(format="xlsx")`
        cli_xlsx = self.root / "cli_out.xlsx"
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            cli.main(
                [
                    "smb",
                    "--data-dir",
                    str(self.data_dir),
                    "export-xlsx",
                    "--slug",
                    "apex-plumbing-demo",
                    "--tax-year",
                    "2026",
                    "--out",
                    str(cli_xlsx),
                ]
            )
        cli_meta = json.loads(out_buf.getvalue())
        self.assertEqual(cli_meta["sheet_count"], 7)
        self.assertTrue(cli_xlsx.is_file())

        mcp_xlsx = handle_smb_agent_tool_call(
            "smb_export_packet",
            {"slug": "apex-plumbing-demo", "tax_year": 2026, "format": "xlsx"},
            data_dir=self.data_dir,
            inbox_dir=self.inbox_dir,
            allow_ledger_writes=False,
        )
        self.assertEqual(mcp_xlsx["format"], "xlsx")
        self.assertTrue(Path(mcp_xlsx["workbook_path"]).is_file())

        # 4. Year-end packet .zip embeds `10_WORKPAPERS.xlsx` and logs it in `MANIFEST.json`
        pkt = build_year_end_packet("apex-plumbing-demo", tax_year=2026, data_dir=self.data_dir)
        with zipfile.ZipFile(pkt["output_path"], "r") as pzf:
            self.assertIn("10_WORKPAPERS.xlsx", pzf.namelist())
            manifest = json.loads(pzf.read("MANIFEST.json").decode("utf-8"))
            manifest_names = [f["filename"] if isinstance(f, dict) else f for f in manifest["files"]]
            self.assertIn("10_WORKPAPERS.xlsx", manifest_names)


if __name__ == "__main__":
    unittest.main()
