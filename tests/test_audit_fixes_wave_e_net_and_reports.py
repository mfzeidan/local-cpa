"""
Regression tests for Fix Wave E1:
  1. DNS-Rebinding IP-Pinned Opener (`net_guard.py`)
  2. Ledger Medium Fixes (`gasb34_bridge_from_ledger` start_date + `2505` CONTRA_LIABILITY)
  3. Year-Scoped Packet (`06_RECONCILIATIONS.json` scoped to `[start_date, end_date]`)
  4. Reports Medium Fixes (`schedule_c_lead_sheet` NONE_nondeductible + `cash_flow_direct` compound entries)
"""
from __future__ import annotations

import http.server
import json
import socket
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from local_cpa.ledger import (
    add_account,
    gasb34_bridge_from_ledger,
    init_ledger,
    open_ledger_ro,
    post_entry,
)
from local_cpa.net_guard import (
    build_pinned_opener,
    pinned_urlopen,
    resolve_and_validate_ip,
)
from local_cpa.packet import build_year_end_packet
from local_cpa.reconcile import finalize_reconciliation
from local_cpa.reports import balance_sheet, cash_flow_direct, schedule_c_lead_sheet
from local_cpa.review import approve_transactions, post_ready_transactions
from local_cpa.smb_intake import import_bank_csv
from local_cpa.workspaces import add_bank_account, create_workspace, open_workspace_ledger


def _start_loopback_echo_server():
    captured: list[dict] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            captured.append({"path": self.path, "host": self.headers.get("Host")})
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "https://evil.example/exfil")
                self.end_headers()
                return
            body = json.dumps({"ok": True, "host": self.headers.get("Host")}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt, *_args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, srv.server_address[1], captured


class TestWaveENetGuardAndReports(unittest.TestCase):
    def test_1_net_guard_pinned_opener_no_second_dns_and_rejects_public_ips(self) -> None:
        # Reject public, cloud-metadata, unspecified, multicast, and non-HTTP(S) URLs
        for bad_url in (
            "https://api.openai.com/v1",
            "http://8.8.8.8:8080/v1",
            "http://169.254.169.254/latest/meta-data",
            "http://0.0.0.0:11434/v1",
            "http://224.0.0.1:11434/v1",
            "http://192.168.1.50:11434/v1",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad_url}"):
                resolve_and_validate_ip(bad_url)

        # allow_private_lan=True permits RFC-1918 but still blocks public, metadata, unspecified
        ip_lan, host_lan, port_lan = resolve_and_validate_ip(
            "http://192.168.1.50:11434/v1", allow_private_lan=True
        )
        self.assertEqual((ip_lan, host_lan, port_lan), ("192.168.1.50", "192.168.1.50", 11434))
        for still_bad in (
            "http://8.8.8.8:8080/v1",
            "http://169.254.169.254/latest/meta-data",
            "http://0.0.0.0:11434/v1",
        ):
            with self.assertRaises(ValueError):
                resolve_and_validate_ip(still_bad, allow_private_lan=True)

        # DNS-rebinding TOCTOU proof: resolve once, then sabotage socket.getaddrinfo
        srv, _t, port, captured = _start_loopback_echo_server()
        try:
            url = f"http://localhost:{port}/ping"
            fake_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
            with mock.patch("socket.getaddrinfo", return_value=fake_infos) as m_dns:
                validated_ip, orig_host, resolved_port = resolve_and_validate_ip(url)
                self.assertEqual(validated_ip, "127.0.0.1")
                self.assertEqual(orig_host, "localhost")
                self.assertEqual(resolved_port, port)
                self.assertEqual(m_dns.call_count, 1)

            opener = build_pinned_opener(validated_ip, orig_host, block_redirects=True)

            # Even if DNS now fails or rebinds to a public IP, the pinned opener MUST NOT call getaddrinfo
            with mock.patch(
                "socket.getaddrinfo",
                side_effect=AssertionError("DNS must NOT be re-resolved by pinned opener!"),
            ):
                with opener.open(urllib.request.Request(url, method="GET"), timeout=5.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["host"], f"localhost:{port}")
            self.assertEqual(captured[-1]["host"], f"localhost:{port}")

            # Redirect blocking still enforced
            with self.assertRaises(ValueError):
                pinned_urlopen(f"http://127.0.0.1:{port}/redirect", timeout=5.0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_2_gasb34_bridge_start_date_no_double_subtraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "gasb.sqlite"
            init_ledger(db, template="gasb")

            # FY2025: Defer $50,000 unavailable property tax revenue
            post_entry(db, "2025-12-31", "GF", "FY25 unavailable tax levy", [
                {"account_code": "1110", "side": "DR", "amount": 50000},
                {"account_code": "2600", "side": "CR", "amount": 50000},
            ])

            # FY2026: Collect prior $50,000 unavailable (reverse 2600 -> 4010) and defer $70,000 new unavailable
            post_entry(db, "2026-03-15", "GF", "Collect FY25 unavailable tax", [
                {"account_code": "1010", "side": "DR", "amount": 50000},
                {"account_code": "1110", "side": "CR", "amount": 50000},
            ])
            post_entry(db, "2026-03-15", "GF", "Recognize FY25 tax revenue", [
                {"account_code": "2600", "side": "DR", "amount": 50000},
                {"account_code": "4010", "side": "CR", "amount": 50000},
            ])
            post_entry(db, "2026-12-31", "GF", "FY26 unavailable tax levy", [
                {"account_code": "1110", "side": "DR", "amount": 70000},
                {"account_code": "2600", "side": "CR", "amount": 70000},
            ])

            # Period-scoped call WITH prior_unavail_inflow=50000 must NOT double-subtract $50,000
            scoped = gasb34_bridge_from_ledger(
                db,
                prior_unavail_inflow=50000.0,
                start_date="2026-01-01",
                end_date="2026-12-31",
            )
            self.assertEqual(scoped["plus_unavail_rev_delta"], 20000.0)
            self.assertEqual(scoped["governmental_fund_change"], 50000.0)
            self.assertEqual(scoped["gw_change_in_net_position"], 70000.0)

            # Un-scoped call (no start_date) uses cumulative ending balance ($70k) - prior ($50k) = +$20k
            unscoped = gasb34_bridge_from_ledger(
                db,
                prior_unavail_inflow=50000.0,
                end_date="2026-12-31",
            )
            self.assertEqual(unscoped["plus_unavail_rev_delta"], 20000.0)

    def test_3_bond_discount_2505_is_contra_liability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "comm.sqlite"
            init_ledger(db, template="commercial")

            con = open_ledger_ro(db)
            try:
                row = con.execute(
                    "SELECT code, name, acct_type, normal_side FROM accounts WHERE code = '2505'"
                ).fetchone()
            finally:
                con.close()
            self.assertIsNotNone(row)
            self.assertEqual(row["acct_type"], "CONTRA_LIABILITY")
            self.assertEqual(row["normal_side"], "DR")

            # Issue $100,000 bond at $95,000 ($5,000 discount)
            post_entry(db, "2026-01-01", "MAIN", "Issue bonds at discount", [
                {"account_code": "1000", "side": "DR", "amount": 95000},
                {"account_code": "2505", "side": "DR", "amount": 5000},
                {"account_code": "2500", "side": "CR", "amount": 100000},
            ])
            bs = balance_sheet(db, as_of="2026-12-31")
            self.assertTrue(bs["balanced"])
            self.assertEqual(bs["total_assets_cents"], 9_500_000)
            self.assertEqual(bs["total_liabilities_cents"], 9_500_000)
            disc_rows = [r for r in bs["liabilities"] if r["account_code"] == "2505"]
            self.assertEqual(len(disc_rows), 1)
            self.assertTrue(disc_rows[0]["is_contra"])
            self.assertEqual(disc_rows[0]["balance_cents"], -500_000)

    def test_4_schedule_c_custom_none_nondeductible_reconciles_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            create_workspace(
                "schedc-nonded",
                display_name="Sched C Nonded LLC",
                template="schedule-c-cash",
                tax_year=2026,
                data_dir=dd,
            )
            db = dd / "books" / "schedc-nonded" / "books.sqlite"
            add_account(db, "6995", "Club Dues & Political Contributions", "EXPENSE")

            # Map custom 6995 to NONE_nondeductible while leaving deductibility_bps at default 10000
            con = open_workspace_ledger("schedc-nonded", data_dir=dd)
            try:
                con.execute(
                    """
                    INSERT OR REPLACE INTO account_tax_map (account_code, tax_line, deductibility_bps, report_section)
                    VALUES ('6995', 'NONE_nondeductible', 10000, 'expense')
                    """
                )
                con.commit()
            finally:
                con.close()

            post_entry(db, "2026-04-01", "MAIN", "Client consulting revenue", [
                {"account_code": "1010", "side": "DR", "amount": 10000},
                {"account_code": "4010", "side": "CR", "amount": 10000},
            ])
            post_entry(db, "2026-04-10", "MAIN", "Nondeductible club dues", [
                {"account_code": "6995", "side": "DR", "amount": 1200},
                {"account_code": "1010", "side": "CR", "amount": 1200},
            ])

            lead = schedule_c_lead_sheet("schedc-nonded", tax_year=2026, data_dir=dd)
            bridge = lead["book_to_tax_bridge"]
            self.assertTrue(bridge["reconciles"])
            self.assertEqual(bridge["book_net_income_cents"], 880_000)
            self.assertEqual(bridge["nondeductible_penalties_cents"], 120_000)
            self.assertEqual(lead["line_31_tentative_profit_cents"], 1_000_000)

    def test_5_cash_flow_direct_compound_equipment_cash_and_loan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "cf_compound.sqlite"
            init_ledger(db, template="commercial")

            # Opening cash of $50,000 in 2025
            post_entry(db, "2025-12-31", "MAIN", "Owner capital contribution", [
                {"account_code": "1000", "side": "DR", "amount": 50000},
                {"account_code": "3000", "side": "CR", "amount": 50000},
            ])

            # Compound entry: DR Equipment $100k, CR Cash $20k, CR Bonds/Loan Payable $80k
            post_entry(db, "2026-02-15", "MAIN", "Purchase equipment with down payment & loan", [
                {"account_code": "1500", "side": "DR", "amount": 100000},
                {"account_code": "1000", "side": "CR", "amount": 20000},
                {"account_code": "2500", "side": "CR", "amount": 80000},
            ])

            cf = cash_flow_direct(db, start_date="2026-01-01", end_date="2026-12-31")
            self.assertTrue(cf["reconciles"])
            self.assertEqual(cf["opening_cash_cents"], 5_000_000)
            self.assertEqual(cf["ending_cash_cents"], 3_000_000)
            self.assertEqual(cf["net_cash_operating_cents"], 0)
            self.assertEqual(cf["net_cash_investing_cents"], -2_000_000)
            self.assertEqual(cf["net_cash_financing_cents"], 0)
            self.assertEqual(cf["net_change_in_cash_cents"], -2_000_000)

            supp = cf["non_cash_supplemental"]
            self.assertEqual(len(supp), 1)
            self.assertEqual(supp[0]["amount_cents"], 8_000_000)
            self.assertEqual(supp[0]["standard"], "ASC 230-10-50-3")

    def test_6_packet_reconciliations_scoped_to_tax_year(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dd = Path(td)
            create_workspace(
                "year-scoped-pkt",
                display_name="Year Scoped Packet LLC",
                template="schedule-c-cash",
                tax_year=2026,
                data_dir=dd,
            )
            acct = add_bank_account(
                "year-scoped-pkt",
                account_code="1010",
                institution="Local Bank",
                last4="1111",
                opening_balance_cents=100000,
                opening_date="2025-11-30",
                data_dir=dd,
            )

            # Import & reconcile a 2025 statement
            csv_2025_bytes = b"Date,Description,Amount\n2025-12-10,STRIPE PAYOUT,500.00\n"
            b25 = import_bank_csv(
                "year-scoped-pkt",
                acct["id"],
                csv_2025_bytes,
                filename="dec2025.csv",
                opening_balance_cents=100000,
                closing_balance_cents=150000,
                period_start="2025-12-01",
                period_end="2025-12-31",
                data_dir=dd,
            )
            con = open_workspace_ledger("year-scoped-pkt", data_dir=dd)
            try:
                t25_id = con.execute("SELECT id FROM bank_txns WHERE batch_id = ?", (b25["batch_id"],)).fetchone()[0]
            finally:
                con.close()
            approve_transactions("year-scoped-pkt", [t25_id], target_account_code="4010", data_dir=dd)
            post_ready_transactions("year-scoped-pkt", data_dir=dd)
            finalize_reconciliation(
                "year-scoped-pkt",
                acct["id"],
                period_start="2025-12-01",
                period_end="2025-12-31",
                opening_cents=100000,
                closing_cents=150000,
                batch_id=b25["batch_id"],
                data_dir=dd,
            )

            # Import & reconcile a 2026 statement
            csv_2026_bytes = b"Date,Description,Amount\n2026-01-15,STRIPE PAYOUT,750.00\n"
            b26 = import_bank_csv(
                "year-scoped-pkt",
                acct["id"],
                csv_2026_bytes,
                filename="jan2026.csv",
                opening_balance_cents=150000,
                closing_balance_cents=225000,
                period_start="2026-01-01",
                period_end="2026-01-31",
                data_dir=dd,
            )
            con = open_workspace_ledger("year-scoped-pkt", data_dir=dd)
            try:
                t26_id = con.execute("SELECT id FROM bank_txns WHERE batch_id = ?", (b26["batch_id"],)).fetchone()[0]
            finally:
                con.close()
            approve_transactions("year-scoped-pkt", [t26_id], target_account_code="4010", data_dir=dd)
            post_ready_transactions("year-scoped-pkt", data_dir=dd)
            finalize_reconciliation(
                "year-scoped-pkt",
                acct["id"],
                period_start="2026-01-01",
                period_end="2026-01-31",
                opening_cents=150000,
                closing_cents=225000,
                batch_id=b26["batch_id"],
                data_dir=dd,
            )

            pkt = build_year_end_packet("year-scoped-pkt", tax_year=2026, data_dir=dd)
            with zipfile.ZipFile(pkt["output_path"], "r") as zf:
                recon_json = json.loads(zf.read("06_RECONCILIATIONS.json").decode("utf-8"))

            self.assertEqual(len(recon_json["reconciliations"]), 1)
            self.assertEqual(recon_json["reconciliations"][0]["period_start"], "2026-01-01")
            self.assertEqual(len(recon_json["import_batches"]), 1)
            self.assertEqual(recon_json["import_batches"][0]["period_start"], "2026-01-01")


if __name__ == "__main__":
    unittest.main()
