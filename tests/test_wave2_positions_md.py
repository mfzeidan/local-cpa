"""Tests for Wave 2A: POSITIONS.md ("Positions Taken") deliverable in year-end CPA packets."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from local_cpa.ledger import post_entry, verify_chain
from local_cpa.packet import build_year_end_packet
from local_cpa.schema_smb import set_period_lock
from local_cpa.workspaces import (
    add_bank_account,
    create_workspace,
    open_workspace_ledger,
    resolve_workspace_paths,
    store_source_document,
)


def _insert_vendor(
    con,
    *,
    name: str,
    tax_classification: str = "individual_sole_prop",
    w9_status: str = "missing",
) -> int:
    cur = con.execute(
        """
        INSERT INTO vendors(
            name, tax_classification, w9_status, tin_last4, is_legal_or_medical,
            default_account_code, notes, created_at
        ) VALUES (?, ?, ?, '', 0, '6110', '', '2026-01-01T00:00:00Z')
        """,
        (name, tax_classification, w9_status),
    )
    return int(cur.lastrowid)


def _insert_batch_and_txn(
    con,
    *,
    bank_account_id: int,
    source_document_id: int,
    period_start: str,
    period_end: str,
    txn_date: str,
    raw_description: str,
    norm_payee: str,
    signed_cents: int,
    fingerprint: str,
    status: str = "ask_client",
    client_question: str = "",
    de_minimis_flag: int = 0,
) -> tuple[int, int]:
    cur_b = con.execute(
        """
        INSERT INTO import_batches(
            bank_account_id, source_document_id, period_start, period_end,
            opening_cents, closing_cents, computed_closing_cents, variance_cents,
            reconciled_tie_out, continuity_status, continuity_note, parser_version,
            row_count, created_at
        ) VALUES (?, ?, ?, ?, 0, ?, ?, 0, 1, 'first_statement', '', 'csv-v1', 1, '2026-01-01T00:00:00Z')
        """,
        (bank_account_id, source_document_id, period_start, period_end, signed_cents, signed_cents),
    )
    batch_id = int(cur_b.lastrowid)
    cur_t = con.execute(
        """
        INSERT INTO bank_txns(
            batch_id, bank_account_id, row_num, txn_date, raw_description,
            norm_payee, signed_cents, duplicate_ordinal, within_batch_repeat,
            fingerprint, created_at
        ) VALUES (?, ?, 1, ?, ?, ?, ?, 1, 0, ?, '2026-01-01T00:00:00Z')
        """,
        (batch_id, bank_account_id, txn_date, raw_description, norm_payee, signed_cents, fingerprint),
    )
    txn_id = int(cur_t.lastrowid)
    con.execute(
        """
        INSERT INTO txn_review(
            bank_txn_id, status, de_minimis_flag, client_question, updated_at
        ) VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z')
        """,
        (txn_id, status, de_minimis_flag, client_question),
    )
    return batch_id, txn_id


class TestWave2PositionsMd(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def _seed_client(self, slug: str, *, tax_year: int = 2026, template: str = "schedule-c-cash") -> Path:
        create_workspace(
            slug,
            "Northstar Design LLC",
            template=template,
            tax_year=tax_year,
            industry="Graphic Design",
            ein_last4="9042",
            data_dir=self.data_dir,
        )
        db = resolve_workspace_paths(slug, data_dir=self.data_dir).books_db
        chk = add_bank_account(
            slug, account_code="1010", institution="Mercury", last4="1122", kind="checking", data_dir=self.data_dir
        )
        cc = add_bank_account(
            slug, account_code="2110", institution="Amex", last4="8899", kind="credit_card", data_dir=self.data_dir
        )
        doc = store_source_document(slug, b"date,desc,amt\n", "stmt.csv", data_dir=self.data_dir)

        post_entry(
            db,
            f"{tax_year}-02-10",
            "MAIN",
            "Design retainer",
            [{"account_code": "1010", "debit": "40000.00"}, {"account_code": "4010", "credit": "40000.00"}],
        )
        # 50% meals disallowance (IRC § 274(n))
        post_entry(
            db,
            f"{tax_year}-03-15",
            "MAIN",
            "Client lunch",
            [{"account_code": "6242", "debit": "600.00"}, {"account_code": "1010", "credit": "600.00"}],
        )
        # Nondeductible penalty (IRC § 162(f))
        post_entry(
            db,
            f"{tax_year}-04-01",
            "MAIN",
            "Parking fine",
            [{"account_code": "6990", "debit": "150.00"}, {"account_code": "1010", "credit": "150.00"}],
        )
        # Owner draw (Balance Sheet 3200)
        post_entry(
            db,
            f"{tax_year}-05-01",
            "MAIN",
            "Owner draw",
            [{"account_code": "3200", "debit": "5000.00"}, {"account_code": "1010", "credit": "5000.00"}],
        )
        # Contractor paid via ACH (reportable 1099-NEC rail)
        e_sub = post_entry(
            db,
            f"{tax_year}-06-10",
            "MAIN",
            "Freelance developer ACH",
            [{"account_code": "6110", "debit": "2500.00"}, {"account_code": "1010", "credit": "2500.00"}],
        )
        # Contractor paid via Credit Card (excluded under IRC § 6050W)
        e_cc = post_entry(
            db,
            f"{tax_year}-07-12",
            "MAIN",
            "Freelance copywriter Amex",
            [{"account_code": "6110", "debit": "1200.00"}, {"account_code": "2110", "credit": "1200.00"}],
        )

        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            vid_ach = _insert_vendor(con, name="Alex Rivera LLC", w9_status="missing")
            vid_cc = _insert_vendor(con, name="Beacon Copy Studio", w9_status="received")
            con.execute(
                "INSERT INTO entry_links(entry_id, vendor_id, link_type, created_at) VALUES (?, ?, 'manual', '2026-06-10T00:00:00Z')",
                (e_sub["entry_id"], vid_ach),
            )
            con.execute(
                "INSERT INTO entry_links(entry_id, vendor_id, link_type, created_at) VALUES (?, ?, 'manual', '2026-07-12T00:00:00Z')",
                (e_cc["entry_id"], vid_cc),
            )
            batch_id, _ = _insert_batch_and_txn(
                con,
                bank_account_id=chk["id"],
                source_document_id=doc["id"],
                period_start=f"{tax_year}-01-01",
                period_end=f"{tax_year}-12-31",
                txn_date=f"{tax_year}-08-20",
                raw_description="WIRE TO EQUIP CO",
                norm_payee="EQUIP CO",
                signed_cents=-3200_00,
                fingerprint=f"pos-ask-{tax_year}",
                status="ask_client",
                client_question="Is this equipment purchase or repairs?",
                de_minimis_flag=1,
            )
            chain_now = verify_chain(db)
            con.execute(
                """
                INSERT INTO recon_statements(
                    bank_account_id, batch_id, period_start, period_end,
                    opening_cents, closing_cents, gl_closing_cents, variance_cents,
                    status, head_hash, reconciled_by, note, reconciled_at
                ) VALUES (?, ?, ?, ?, 0, 3175000, 3175000, 0, 'reconciled', ?, 'cpa', 'Tied out $0.00', '2026-12-31T00:00:00Z')
                """,
                (chk["id"], batch_id, f"{tax_year}-01-01", f"{tax_year}-12-31", chain_now["head_hash"]),
            )
            con.execute("COMMIT")
        finally:
            con.close()

        set_period_lock(db, "hard_lock", f"{tax_year}-12-31", "Year-end CPA sign-off")
        return db

    def test_positions_md_in_zip_and_manifest_with_sha256_and_determinism(self):
        slug = "pos-ty2026"
        db = self._seed_client(slug, tax_year=2026)

        res1 = build_year_end_packet(slug, tax_year=2026, data_dir=self.data_dir)
        zip_path = Path(res1["output_path"])
        self.assertTrue(zip_path.is_file())

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            self.assertIn("POSITIONS.md", names)
            self.assertIn("MANIFEST.json", names)

            pos_bytes = zf.read("POSITIONS.md")
            pos_text = pos_bytes.decode("utf-8")
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))

            pos_entries = [f for f in manifest["files"] if f["filename"] == "POSITIONS.md"]
            self.assertEqual(len(pos_entries), 1)
            self.assertEqual(pos_entries[0]["byte_size"], len(pos_bytes))
            self.assertEqual(pos_entries[0]["sha256"], hashlib.sha256(pos_bytes).hexdigest())

            # Entity metadata, accounting basis, fiscal period
            self.assertIn("Positions Taken — CPA Workpaper Summary", pos_text)
            self.assertIn("Northstar Design LLC", pos_text)
            self.assertIn("`9042`", pos_text)
            self.assertIn("`Cash`", pos_text)
            self.assertIn("`2026-01-01` through `2026-12-31`", pos_text)

            # De minimis safe harbor
            self.assertIn("$2,500.00", pos_text)
            self.assertIn("Treas. Reg. § 1.263(a)-1(f)", pos_text)
            self.assertIn("Transactions Flagged for De Minimis Review in TY2026:** `1`", pos_text)

            # Book-to-Tax M-1 adjustments
            self.assertIn("IRC § 274(n)", pos_text)
            self.assertIn("$300.00", pos_text)  # 50% of $600 meals
            self.assertIn("IRC § 162(f)", pos_text)
            self.assertIn("$150.00", pos_text)  # parking fine
            self.assertIn("$5,000.00", pos_text)  # owner draw

            # 1099-NEC policy for TY2026 ($2,000 OBBBA) + IRC § 6050W + Missing W-9
            self.assertIn("$2,000.00", pos_text)
            self.assertIn("OBBBA", pos_text)
            self.assertIn("IRC § 6050W", pos_text)
            self.assertIn("Alex Rivera LLC", pos_text)
            self.assertIn("$1,200.00", pos_text)  # excluded card rail

            # Statement tie-out summary
            self.assertIn("Mercury (••••1122)", pos_text)
            self.assertIn("RECONCILED ($0.00)", pos_text)

            # Cryptographic integrity, lock, and open review items
            head_hash = verify_chain(db)["head_hash"]
            self.assertIn(head_hash, pos_text)
            self.assertIn("`VERIFIED`", pos_text)
            self.assertIn("`hard_lock`", pos_text)
            self.assertIn("Unresolved Client Questions (`ask_client`) | 1", pos_text)

        # Determinism check
        res2 = build_year_end_packet(slug, tax_year=2026, data_dir=self.data_dir)
        self.assertEqual(res1["packet_sha256"], res2["packet_sha256"])

    def test_positions_md_ty2025_threshold_and_policy_overrides(self):
        slug = "pos-ty2025"
        self._seed_client(slug, tax_year=2025)

        # Configure accrual accounting basis in tax_profile & $5,000 AFS threshold in ext_meta
        con = open_workspace_ledger(slug, data_dir=self.data_dir)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE tax_profile SET accounting_basis = 'accrual' WHERE tax_year = 2025"
            )
            con.execute(
                "INSERT OR REPLACE INTO ext_meta(key, value) VALUES ('de_minimis_threshold_cents', '500000')"
            )
            con.execute("COMMIT")
        finally:
            con.close()

        res = build_year_end_packet(slug, tax_year=2025, data_dir=self.data_dir)
        with zipfile.ZipFile(res["output_path"], "r") as zf:
            pos_text = zf.read("POSITIONS.md").decode("utf-8")

        # TY2025 $600 1099-NEC threshold
        self.assertIn("Active TY2025 Reporting Threshold:** `$600.00`", pos_text)
        self.assertIn("TY2025 `$600.00` statutory threshold", pos_text)
        # Policy overrides reflected
        self.assertIn("`Accrual`", pos_text)
        self.assertIn("`$5,000.00`", pos_text)
        self.assertIn("ext_meta.de_minimis_threshold_cents", pos_text)


if __name__ == "__main__":
    unittest.main()
