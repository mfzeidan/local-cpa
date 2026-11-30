"""Tests for v0.3 M10 agent-onboarding & UX fixes."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from local_cpa.classifier import (
    _format_labeled_enum,
    _parse_classifier_json,
    extract_logprob_confidence,
    resolve_local_llm_target,
)
from local_cpa.cli import main as cli_main
from local_cpa.guardrails import detect_guardrails, normalize_payee
from local_cpa.ledger import SCHEDULE_C_ACCOUNTS
from local_cpa.tax_tables import DEFAULT_SCHEDULE_C_TAX_MAP


def _run_cli_json(argv: list[str]) -> object:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli_main(argv)
    return json.loads(buf.getvalue())


class TestAgentOnboardingUXFixes(unittest.TestCase):
    def test_python_m_local_cpa_entrypoint(self) -> None:
        env = dict(os.environ)
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [sys.executable, "-m", "local_cpa", "--version"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("local-cpa", proc.stdout.lower())

    def test_normalize_payee_strips_reference_tokens_and_preserves_last4(self) -> None:
        self.assertEqual(
            normalize_payee("GUSTO NET 992014 PAYROLL"),
            normalize_payee("GUSTO NET 100442 PAYROLL"),
        )
        self.assertEqual(normalize_payee("GUSTO NET 992014 PAYROLL"), "GUSTO NET PAYROLL")
        self.assertEqual(
            normalize_payee("STRIPE TRANSFER ST-884102"),
            normalize_payee("STRIPE TRANSFER ST-915509"),
        )
        self.assertEqual(normalize_payee("STRIPE TRANSFER ST-884102"), "STRIPE TRANSFER")
        # 4-digit account suffix stays intact
        self.assertIn("4412", normalize_payee("ONLINE TRANSFER TO PERSONAL CHK 4412"))

    def test_sq_star_square_pos_deposit_triggers_1099k_but_outflow_does_not(self) -> None:
        inflow = detect_guardrails(
            "SQ *CEDAR PINE ROASTERS POS",
            normalize_payee("SQ *CEDAR PINE ROASTERS POS"),
            192000,
            bank_kind="checking",
        )
        self.assertIn("net_processor_deposit", inflow["flags"])
        self.assertIn("1099_k_gross_up_check", inflow["flags"])
        self.assertTrue(inflow["auto_approve_blocked"])

        outflow = detect_guardrails(
            "SQ *BLUE BOTTLE COFFEE",
            normalize_payee("SQ *BLUE BOTTLE COFFEE"),
            -550,
            bank_kind="credit_card",
        )
        self.assertNotIn("net_processor_deposit", outflow["flags"])
        self.assertNotIn("1099_k_gross_up_check", outflow["flags"])
        self.assertFalse(outflow["auto_approve_blocked"])

    def test_schedule_c_chart_includes_fixed_assets_1500_and_1510(self) -> None:
        codes = {c: (name, atype) for c, name, atype, _ in SCHEDULE_C_ACCOUNTS}
        self.assertIn("1500", codes)
        self.assertEqual(codes["1500"][1], "ASSET")
        self.assertIn("1510", codes)
        self.assertEqual(codes["1510"][1], "CONTRA_ASSET")
        self.assertIn("1500", DEFAULT_SCHEDULE_C_TAX_MAP)
        self.assertIn("1510", DEFAULT_SCHEDULE_C_TAX_MAP)
        self.assertEqual(DEFAULT_SCHEDULE_C_TAX_MAP["1500"]["cash_flow_section"], "investing")

    def test_classifier_labeled_enum_parsing_and_logprob_margin(self) -> None:
        labeled = _format_labeled_enum([("6202", "Office & Property Rent"), ("OWNER_DRAW", "ignored")])
        self.assertEqual(labeled[0], "6202 - Office & Property Rent")
        self.assertEqual(labeled[1], "OWNER_DRAW - Personal / Owner Draw")

        valid_codes = ["6202", "6230", "OWNER_DRAW", "UNSURE"]
        c1, r1 = _parse_classifier_json(
            json.dumps({"reason": "Commercial rent.", "choice": "6202 - Office & Property Rent"}),
            valid_codes,
        )
        self.assertEqual(c1, "6202")
        self.assertEqual(r1, "Commercial rent.")

        # Bare code remains backward-compatible
        c2, _ = _parse_classifier_json(
            json.dumps({"reason": "Commercial rent.", "choice": "6202"}),
            valid_codes,
        )
        self.assertEqual(c2, "6202")

        # Logprob extraction works on labeled choice prefix
        resp = {
            "choices": [
                {
                    "logprobs": {
                        "content": [
                            {"token": '{"reason": "Rent", "choice": "', "logprob": -0.001, "top_logprobs": [{"token": '{"reason": "Rent", "choice": "', "logprob": -0.001}]},
                            {"token": "6202", "logprob": -0.05, "top_logprobs": [{"token": "6202", "logprob": -0.05}, {"token": "6230", "logprob": -3.2}]},
                            {"token": ' - Office & Property Rent"}', "logprob": -0.0001, "top_logprobs": [{"token": ' - Office & Property Rent"}', "logprob": -0.0001}]},
                        ]
                    }
                }
            ]
        }
        conf = extract_logprob_confidence(resp, "6202")
        self.assertIsNotNone(conf)
        assert conf is not None
        self.assertGreater(conf, 0.85)

    def test_resolve_local_llm_target_autodetects_ollama(self) -> None:
        fake_eps = [
            {
                "name": "Ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "reachable": True,
                "models": ["qwen3:4b", "qwen3:8b"],
            }
        ]
        with mock.patch("local_cpa.setup_wizard.detect_local_llm_endpoints", return_value=fake_eps):
            url, model = resolve_local_llm_target(None, None)
        self.assertEqual(url, "http://127.0.0.1:11434/v1")
        self.assertEqual(model, "qwen3:8b")

    def test_cli_smb_parity_commands_and_add_account_name_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            dd = ["--data-dir", str(data_dir)]

            _run_cli_json(
                ["smb", *dd, "init-client", "--slug", "roaster-2026", "--name", "Cedar & Pine LLC", "--tax-year", "2026"]
            )

            # add-account with explicit --name updates unused GL 1010 display name
            chk = _run_cli_json(
                [
                    "smb", *dd, "add-account",
                    "--slug", "roaster-2026",
                    "--code", "1010",
                    "--name", "Chase Business Checking",
                    "--kind", "checking",
                    "--sign", "positive_inflow",
                    "--opening", "1000.00",
                    "--opening-date", "2026-01-01",
                ]
            )
            assert isinstance(chk, dict)
            self.assertEqual(chk["account_name"], "Chase Business Checking")

            card = _run_cli_json(
                [
                    "smb", *dd, "add-account",
                    "--slug", "roaster-2026",
                    "--code", "2110",
                    "--name", "Amex Blue Business",
                    "--kind", "credit_card",
                    "--sign", "positive_outflow",
                    "--opening", "0",
                    "--opening-date", "2026-01-01",
                ]
            )
            assert isinstance(card, dict)
            self.assertEqual(card["account_name"], "Amex Blue Business")

            # smb accounts lists CoA including 1500 and updated 1010 name
            accts = _run_cli_json(["smb", *dd, "accounts", "--slug", "roaster-2026", "--type", "ASSET"])
            assert isinstance(accts, list)
            by_code = {a["code"]: a for a in accts}
            self.assertEqual(by_code["1010"]["name"], "Chase Business Checking")
            self.assertIn("1500", by_code)

            # smb add-vendor & smb vendors
            v = _run_cli_json(
                [
                    "smb", *dd, "add-vendor",
                    "--slug", "roaster-2026",
                    "--name", "Leo Vance",
                    "--tax-class", "individual_sole_prop",
                    "--w9-status", "requested",
                    "--default-account", "6110",
                    "--aliases", "ZELLE PAYMENT TO LEO VANCE",
                ]
            )
            assert isinstance(v, dict)
            self.assertEqual(v["name"], "Leo Vance")
            vlist = _run_cli_json(["smb", *dd, "vendors", "--slug", "roaster-2026"])
            assert isinstance(vlist, list)
            self.assertEqual(len(vlist), 1)

            # Import minimal CSVs with a Stripe payout + paired card payment
            chk_csv = Path(td) / "chk.csv"
            chk_csv.write_text(
                "Date,Description,Amount\n"
                "2026-01-05,STRIPE TRANSFER ST-884102,971.00\n"
                "2026-01-28,AMEX EPAYMENT ACH PMT,-200.00\n",
                encoding="utf-8",
            )
            card_csv = Path(td) / "card.csv"
            card_csv.write_text(
                "Date,Description,Amount\n"
                "2026-01-10,COMCAST BUSINESS,200.00\n"
                "2026-01-29,AUTOPAY PAYMENT - THANK YOU,-200.00\n",
                encoding="utf-8",
            )
            _run_cli_json(
                [
                    "smb", *dd, "import-csv", "--slug", "roaster-2026",
                    "--account-id", str(chk["id"]), str(chk_csv),
                    "--opening", "1000.00", "--closing", "1771.00",
                ]
            )
            _run_cli_json(
                [
                    "smb", *dd, "import-csv", "--slug", "roaster-2026",
                    "--account-id", str(card["id"]), str(card_csv),
                    "--opening", "0.00", "--closing", "0.00",
                ]
            )

            # smb review-queue --compact omits verbose 'transactions'
            q = _run_cli_json(["smb", *dd, "review-queue", "--slug", "roaster-2026", "--compact"])
            assert isinstance(q, dict)
            self.assertGreater(q["total_groups"], 0)
            for grp in q["groups"]:
                self.assertNotIn("transactions", grp)

            stripe_grp = next(g for g in q["groups"] if g["norm_payee"] == "STRIPE TRANSFER")
            stripe_id = stripe_grp["bank_txn_ids"][0]

            # smb split using dollar "amount" fields
            sp_res = _run_cli_json(
                [
                    "smb", *dd, "split",
                    "--slug", "roaster-2026",
                    "--txn-id", str(stripe_id),
                    "--lines",
                    json.dumps([
                        {"account_code": "4010", "amount": "1000.00", "memo": "Gross sales"},
                        {"account_code": "6272", "amount": "-29.00", "memo": "Stripe fee"},
                    ]),
                ]
            )
            assert isinstance(sp_res, dict)
            self.assertEqual(sp_res["status"], "ready")

            # smb approve-transfer on the paired Amex autopayment
            xfer_grp = next(g for g in q["groups"] if "paired_links" in g)
            txn_a, txn_b = xfer_grp["paired_links"][0]
            xf_res = _run_cli_json(
                [
                    "smb", *dd, "approve-transfer",
                    "--slug", "roaster-2026",
                    "--txn-id", str(txn_a),
                    "--paired-txn-id", str(txn_b),
                ]
            )
            assert isinstance(xf_res, dict)
            self.assertEqual(xf_res["mode"], "paired")

            # smb accounts --compact returns minimal list
            compact_accts = _run_cli_json(["smb", *dd, "accounts", "--slug", "roaster-2026", "--compact"])
            assert isinstance(compact_accts, list)
            self.assertEqual(set(compact_accts[0].keys()), {"code", "type", "name"})

            # smb flag-question marks transaction as ask_client
            comcast_grp = next(g for g in q["groups"] if g["norm_payee"] == "COMCAST BUSINESS")
            fq = _run_cli_json(
                [
                    "smb", *dd, "flag-question",
                    "--slug", "roaster-2026",
                    "--txn-ids", str(comcast_grp["bank_txn_ids"][0]),
                    "--question", "Is Comcast 100% business internet?",
                ]
            )
            assert isinstance(fq, dict)
            self.assertEqual(fq["status"], "ask_client")

            # Retroactive vendor linking + 1099-nec unposted scope_note
            zelle_csv = Path(td) / "zelle.csv"
            zelle_csv.write_text(
                "Date,Description,Amount\n"
                "2026-02-05,ZELLE PAYMENT TO JANE DOE,-2500.00\n",
                encoding="utf-8",
            )
            _run_cli_json(
                [
                    "smb", *dd, "import-csv", "--slug", "roaster-2026",
                    "--account-id", str(chk["id"]), str(zelle_csv),
                    "--opening", "1771.00", "--closing", "-729.00",
                ]
            )
            v2 = _run_cli_json(
                [
                    "smb", *dd, "add-vendor",
                    "--slug", "roaster-2026",
                    "--name", "Jane Doe",
                    "--tax-class", "individual_sole_prop",
                    "--w9-status", "missing",
                    "--default-account", "6110",
                    "--aliases", "ZELLE PAYMENT TO JANE DOE",
                ]
            )
            assert isinstance(v2, dict)
            self.assertEqual(v2["retroactively_linked_txns"], 1)

            w1099 = _run_cli_json(["smb", *dd, "1099-nec", "--slug", "roaster-2026", "--tax-year", "2026"])
            assert isinstance(w1099, dict)
            self.assertGreater(w1099["summary"]["unposted_review_txns_count"], 0)
            self.assertEqual(w1099["summary"]["unposted_vendor_linked_count"], 1)
            self.assertIn("posted ledger entries only", w1099["summary"]["scope_note"])

    def test_personal_transfer_guardrail_hints_owner_draw_3200(self) -> None:
        g_out = detect_guardrails(
            "ONLINE TRANSFER TO PERSONAL CHK 4412",
            normalize_payee("ONLINE TRANSFER TO PERSONAL CHK 4412"),
            -200000,
            bank_kind="checking",
        )
        self.assertIn("personal_transfer_draw_hint", g_out["flags"])
        self.assertEqual(g_out["suggested_account_code"], "3200")

        g_in = detect_guardrails(
            "ONLINE TRANSFER FROM PERSONAL CHK 4412",
            normalize_payee("ONLINE TRANSFER FROM PERSONAL CHK 4412"),
            150000,
            bank_kind="checking",
        )
        self.assertIn("personal_transfer_draw_hint", g_in["flags"])
        self.assertEqual(g_in["suggested_account_code"], "3100")


if __name__ == "__main__":
    unittest.main()
