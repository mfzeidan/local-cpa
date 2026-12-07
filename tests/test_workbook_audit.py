"""
Pure-stdlib unit tests for `local_cpa.workbook_audit` and its MCP server wiring.
"""
from __future__ import annotations

import os
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import mock
from xml.sax.saxutils import escape as _xml_escape

from local_cpa import workbook_audit
from local_cpa.mcp_server import MCP_TOOLS, handle_tool_call
from local_cpa.workbook_audit import (
    inspect_workbook,
    query_sheet_exact,
    reconcile_workbook_sheets,
)


def _build_xlsx(
    dest: Path,
    sheets: List[Tuple[str, List[Dict[str, Tuple[str, str]]]]],
    shared_strings: List[str],
) -> Path:
    """
    Build a standards-compliant `.xlsx` archive using pure Python stdlib.
    Each sheet is `(name, rows)`, where each row is `{cell_ref: (cell_type, value)}`:
      - cell_type == "s": shared string index (int as str)
      - cell_type == "inlineStr": inline string text
      - cell_type == "n": numeric value
    """
    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
    ]
    for idx in range(1, len(sheets) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    wb_sheets_xml = []
    wb_rels_xml = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for idx, (name, _) in enumerate(sheets, start=1):
        wb_sheets_xml.append(
            f'<sheet name="{_xml_escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        )
        wb_rels_xml.append(
            f'<Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
    wb_rels_xml.append(
        f'<Relationship Id="rId{len(sheets) + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
    )
    wb_rels_xml.append("</Relationships>")

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(wb_sheets_xml)}</sheets>'
        "</workbook>"
    )

    ss_items = "".join(f"<si><t>{_xml_escape(s)}</t></si>" for s in shared_strings)
    shared_strings_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        f"{ss_items}</sst>"
    )

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", "".join(wb_rels_xml))
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml)

        for idx, (_, rows) in enumerate(sheets, start=1):
            row_xml_parts = []
            for r_num, cell_map in enumerate(rows, start=1):
                cells_xml = []
                for ref, (ctype, val) in cell_map.items():
                    if ctype == "s":
                        cells_xml.append(f'<c r="{ref}" t="s"><v>{val}</v></c>')
                    elif ctype == "inlineStr":
                        cells_xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{_xml_escape(val)}</t></is></c>')
                    else:
                        cells_xml.append(f'<c r="{ref}" t="n"><v>{val}</v></c>')
                row_xml_parts.append(f'<row r="{r_num}">{"".join(cells_xml)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
                "</worksheet>"
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)
    return dest


class TestWorkbookAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        # Shared strings table
        self.ss = [
            "Ref",          # 0
            "Dept",         # 1
            "Amount",       # 2
            "Tag",          # 3
            "INV-1001",     # 4
            "INV-1002",     # 5
            "INV-1003",     # 6
            "INV-1004",     # 7
            "INV-1005",     # 8
            "Ops",          # 9
            "Sales",        # 10
            "Cloud Hosting",# 11
            "Software",     # 12
            "Audit Fee",    # 13
            "Credit Memo",  # 14
        ]

        # Sheet 1: License (should be skipped as default sheet by query_sheet_exact)
        license_rows = [
            {"A1": ("inlineStr", "Notice")},
            {"A2": ("inlineStr", "Internal audit workpaper")},
        ]

        # Sheet 2: GL with sparse column refs (A1, C1, D1, AA1 — column B intentionally blank/sparse!)
        # and trailing empty rows.
        # Entries:
        #   INV-1001: 2000.00 (Ops)
        #   INV-1002: 1250.00 (Ops)     <- planted $250.00 mismatch vs Subledger (1000.00)
        #   INV-1003: 5800.00 (Sales)   <- planted $5,800.00 left_only (missing in Subledger)
        #   INV-1004: -450.25 (Ops)     <- negative adjustment, exact match
        #   GL Total = 2000.00 + 1250.00 + 5800.00 - 450.25 = 8599.75
        gl_rows = [
            {"A1": ("s", "0"), "C1": ("s", "1"), "D1": ("s", "2"), "AA1": ("s", "3")},
            {"A2": ("s", "4"), "C2": ("s", "9"), "D2": ("n", "2000.00"), "AA2": ("s", "11")},
            {"A3": ("s", "5"), "C3": ("s", "9"), "D3": ("n", "1250.00"), "AA3": ("s", "12")},
            {"A4": ("s", "6"), "C4": ("s", "10"), "D4": ("n", "5800.00"), "AA4": ("s", "13")},
            {"A5": ("s", "7"), "C5": ("s", "9"), "D5": ("n", "-450.25"), "AA5": ("s", "14")},
            {},  # trailing empty row 1
            {},  # trailing empty row 2
        ]

        # Sheet 3: Subledger
        #   INV-1001: 2000.00 (exact match)
        #   INV-1002: 1000.00 (mismatch: GL 1250.00 - Sub 1000.00 = +250.00)
        #   INV-1004: -450.25 (exact match)
        #   Subledger Total = 2000.00 + 1000.00 - 450.25 = 2549.75
        #   Variance = 8599.75 - 2549.75 = 6050.00 (5800.00 + 250.00)
        sub_rows = [
            {"A1": ("inlineStr", "InvoiceRef"), "B1": ("inlineStr", "SubAmount")},
            {"A2": ("inlineStr", "inv-1001"), "B2": ("n", "2000.00")},
            {"A3": ("inlineStr", "INV-1002"), "B3": ("n", "1000.00")},
            {"A4": ("inlineStr", "INV-1004"), "B4": ("n", "-450.25")},
        ]

        self.xlsx_path = _build_xlsx(
            self.root / "tieout.xlsx",
            [("License", license_rows), ("GL", gl_rows), ("Subledger", sub_rows)],
            self.ss,
        )

        # CSV fixture with currency formatting and accounting parentheses
        self.csv_path = self.root / "subledger.csv"
        self.csv_path.write_text(
            "InvoiceRef,Dept,SubAmount\n"
            "INV-1001,Ops,\"$2,000.00\"\n"
            "INV-1002,Ops,$1250.00\n"
            "INV-1003,Sales,\"$5,800.00\"\n"
            "INV-1004,Ops,(450.25)\n"
            ",,\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_inspect_workbook_xlsx_sparse_refs_and_exact_sums(self) -> None:
        res = inspect_workbook(self.xlsx_path, preview_rows=2)
        self.assertEqual(res["format"], "xlsx")
        self.assertEqual(res["sheet_count"], 3)
        self.assertEqual(res["sheet_names"], ["License", "GL", "Subledger"])

        gl = res["sheets"][1]
        self.assertEqual(gl["name"], "GL")
        self.assertEqual(gl["row_count"], 4)  # trailing empty rows stripped
        self.assertEqual(gl["headers"], ["Ref", "Dept", "Amount", "Tag"])
        self.assertEqual(gl["numeric_columns"], ["Amount"])
        self.assertEqual(Decimal(gl["column_sums"]["Amount"]), Decimal("8599.75"))
        self.assertEqual(len(gl["preview_rows"]), 2)
        # Verify sparse AA1 column mapped accurately to Tag
        self.assertEqual(gl["preview_rows"][0]["Tag"], "Cloud Hosting")
        self.assertEqual(gl["preview_rows"][0]["Dept"], "Ops")

        sub = res["sheets"][2]
        self.assertEqual(sub["row_count"], 3)
        self.assertEqual(Decimal(sub["column_sums"]["SubAmount"]), Decimal("2549.75"))

    def test_query_sheet_exact_filters_contains_group_by_and_default_sheet(self) -> None:
        # Default sheet skips "License" -> selects "GL"
        q_default = query_sheet_exact(self.xlsx_path, group_by=["Dept"])
        self.assertEqual(q_default["sheet"], "GL")
        self.assertEqual(q_default["matched_row_count"], 4)
        self.assertEqual(Decimal(q_default["totals"]["Amount"]), Decimal("8599.75"))

        groups = {g["key"]["Dept"]: g for g in q_default["groups"]}
        self.assertEqual(groups["Ops"]["row_count"], 3)
        self.assertEqual(Decimal(groups["Ops"]["totals"]["Amount"]), Decimal("2799.75"))
        self.assertEqual(groups["Sales"]["row_count"], 1)
        self.assertEqual(Decimal(groups["Sales"]["totals"]["Amount"]), Decimal("5800.00"))

        # Case-insensitive exact filter + substring contains
        q_filtered = query_sheet_exact(
            self.xlsx_path,
            sheet="gl",
            filters={"dept": "ops"},
            contains={"tag": "cloud"},
        )
        self.assertEqual(q_filtered["matched_row_count"], 1)
        self.assertEqual(q_filtered["rows"][0]["Ref"], "INV-1001")
        self.assertEqual(Decimal(q_filtered["totals"]["Amount"]), Decimal("2000.00"))

        # Limit & truncated flag
        q_lim = query_sheet_exact(self.xlsx_path, sheet="GL", limit=2)
        self.assertEqual(len(q_lim["rows"]), 2)
        self.assertTrue(q_lim["truncated"])

    def test_reconcile_workbook_sheets_detects_missing_entry_and_mismatch(self) -> None:
        rec = reconcile_workbook_sheets(
            self.xlsx_path,
            left_sheet="GL",
            right_sheet="Subledger",
            left_key="Ref",
            right_key="InvoiceRef",
            left_amount="Amount",
            right_amount="SubAmount",
        )
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["left_total"], "8599.75")
        self.assertEqual(rec["right_total"], "2549.75")
        self.assertEqual(rec["variance"], "6050.00")
        self.assertEqual(rec["matched_keys_count"], 2)  # INV-1001 and INV-1004

        self.assertEqual(len(rec["left_only"]), 1)
        self.assertEqual(rec["left_only"][0]["key"], "INV-1003")
        self.assertEqual(rec["left_only"][0]["amount"], "5800.00")

        self.assertEqual(rec["right_only"], [])

        self.assertEqual(len(rec["amount_mismatches"]), 1)
        mm = rec["amount_mismatches"][0]
        self.assertEqual(mm["key"], "INV-1002")
        self.assertEqual(mm["left_amount"], "1250.00")
        self.assertEqual(mm["right_amount"], "1000.00")
        self.assertEqual(mm["variance"], "250.00")

    def test_csv_support_and_cross_file_reconciliation_zero_variance(self) -> None:
        info = inspect_workbook(self.csv_path)
        self.assertEqual(info["format"], "csv")
        self.assertEqual(info["sheet_names"], ["CSV"])
        self.assertEqual(info["sheets"][0]["row_count"], 4)
        self.assertEqual(Decimal(info["sheets"][0]["column_sums"]["SubAmount"]), Decimal("8599.75"))

        # Reconcile GL (.xlsx) against subledger.csv (exact $0.00 tie-out!)
        rec = reconcile_workbook_sheets(
            self.xlsx_path,
            right_path=self.csv_path,
            left_sheet="GL",
            right_sheet="CSV",
            left_key="Ref",
            right_key="InvoiceRef",
            left_amount="Amount",
            right_amount="SubAmount",
        )
        self.assertTrue(rec["reconciled"])
        self.assertEqual(rec["variance"], "0.00")
        self.assertEqual(rec["matched_keys_count"], 4)
        self.assertEqual(rec["left_only"], [])
        self.assertEqual(rec["right_only"], [])
        self.assertEqual(rec["amount_mismatches"], [])

    def test_safety_limits_file_size_zip_bomb_and_xxe(self) -> None:
        # 1. File size > MAX_FILE_BYTES rejected
        with mock.patch.object(workbook_audit, "MAX_FILE_BYTES", 10):
            with self.assertRaisesRegex(ValueError, "exceeding the 25 MiB"):
                inspect_workbook(self.csv_path)

        # 2. Zip-bomb uncompressed member cap rejected
        with mock.patch.object(workbook_audit, "MAX_ZIP_MEMBER_BYTES", 50):
            with self.assertRaisesRegex(ValueError, "safety limit|safety cap"):
                inspect_workbook(self.xlsx_path)

        # 3. DOCTYPE / ENTITY XML rejected
        xxe_xlsx = self.root / "xxe.xlsx"
        with zipfile.ZipFile(xxe_xlsx, "w") as zf:
            zf.writestr("xl/workbook.xml", '<!DOCTYPE foo [<!ENTITY xxe "boom">]><workbook/>')
        with self.assertRaisesRegex(ValueError, "DOCTYPE/ENTITY"):
            inspect_workbook(xxe_xlsx)

    def test_mcp_tool_registration_dispatch_and_path_confinement(self) -> None:
        tool_names = {t["name"] for t in MCP_TOOLS}
        self.assertIn("workbook_inspect", tool_names)
        self.assertIn("workbook_query", tool_names)
        self.assertIn("workbook_reconcile", tool_names)

        with mock.patch.dict(os.environ, {"LOCAL_CPA_HOME": str(self.root)}):
            # Inside LOCAL_CPA_HOME succeeds (relative and absolute)
            res_ins = handle_tool_call("workbook_inspect", {"path": "tieout.xlsx", "preview_rows": 2})
            self.assertNotIn("error", res_ins)
            self.assertEqual(res_ins["sheet_count"], 3)

            res_q = handle_tool_call(
                "workbook_query",
                {"path": str(self.xlsx_path), "filters": {"Dept": "Sales"}},
            )
            self.assertNotIn("error", res_q)
            self.assertEqual(res_q["matched_row_count"], 1)
            self.assertEqual(Decimal(res_q["totals"]["Amount"]), Decimal("5800.00"))

            res_rec = handle_tool_call(
                "workbook_reconcile",
                {
                    "path": "tieout.xlsx",
                    "left_sheet": "GL",
                    "right_sheet": "Subledger",
                    "left_key": "Ref",
                    "right_key": "InvoiceRef",
                    "left_amount": "Amount",
                    "right_amount": "SubAmount",
                },
            )
            self.assertNotIn("error", res_rec)
            self.assertFalse(res_rec["reconciled"])
            self.assertEqual(res_rec["variance"], "6050.00")

            # Path traversal outside LOCAL_CPA_HOME is blocked
            res_escape = handle_tool_call("workbook_inspect", {"path": "../etc/passwd"})
            self.assertIn("error", res_escape)
            self.assertIn("Access denied", res_escape["error"])

            # right_path traversal is also blocked
            res_escape_r = handle_tool_call(
                "workbook_reconcile",
                {
                    "path": "tieout.xlsx",
                    "right_path": "/etc/passwd",
                    "left_sheet": "GL",
                    "right_sheet": "CSV",
                    "left_key": "Ref",
                    "right_key": "InvoiceRef",
                    "left_amount": "Amount",
                    "right_amount": "SubAmount",
                },
            )
            self.assertIn("error", res_escape_r)
            self.assertIn("Access denied", res_escape_r["error"])


if __name__ == "__main__":
    unittest.main()
