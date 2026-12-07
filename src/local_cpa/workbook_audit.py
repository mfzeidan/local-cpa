"""
LocalCPA Pure-Stdlib Deterministic Workbook Inspection & Tie-Out (`workbook_audit.py`).
- Zero third-party dependencies (`zipfile`, `xml.etree.ElementTree`, `csv`, `decimal.Decimal`, `pathlib`, `re`).
- Exact `Decimal` math only (never `float` for monetary totals or variances).
- Safe file handling:
    * Rejects files larger than 25 MiB (`MAX_FILE_BYTES`).
    * Prevents zip-bomb expansion (bounded member reads, total uncompressed byte cap,
      entry count cap, and XML `<!DOCTYPE` / `<!ENTITY` rejection).
    * Accurately parses `.xlsx` (sharedStrings, inlineStr, formula cached `<v>`, numeric cells,
      sparse cell references such as `A1`, `C1`, `AA1`) and `.csv`.
- Provides three deterministic audit functions:
    1. `inspect_workbook`          — Sheet inventory, headers, numeric columns, exact Decimal column sums, preview rows.
    2. `query_sheet_exact`         — Case-insensitive exact/substring filtering, optional `group_by` subtotals, exact Decimal totals.
    3. `reconcile_workbook_sheets` — Exact Decimal subledger-to-GL / bank-to-book reconciliation across two sheets or two files.
"""
from __future__ import annotations

import csv
import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

# Safe resource limits
MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB raw file cap
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_MEMBER_BYTES = 50 * 1024 * 1024  # 50 MiB per XML member
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB cumulative read cap

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_STRICT_NUMBER_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$|^[+-]?\.\d+$")
_SCIENTIFIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")
_XML_ENTITY_DECL_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_SKIP_DEFAULT_SHEET_NAMES = frozenset({
    "license",
    "readme",
    "read me",
    "instructions",
    "about",
    "notes",
    "disclaimer",
    "cover",
})


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _col_letters_to_index(letters: str) -> int:
    """Convert Excel column letters (A -> 0, Z -> 25, AA -> 26, ...) to 0-based index."""
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _index_to_col_letters(idx: int) -> str:
    """Convert 0-based column index to Excel column letters (0 -> A, 25 -> Z, 26 -> AA)."""
    n = idx + 1
    out: List[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _parse_cell_col_index(ref: Optional[str], fallback: int) -> int:
    if not ref:
        return fallback
    m = _CELL_REF_RE.match(ref.strip())
    if not m:
        return fallback
    return _col_letters_to_index(m.group(1))


def _parse_decimal_cell(raw: str) -> Optional[Decimal]:
    """
    Parse a cell string into an exact finite Decimal, or return None if not numeric.
    Supports plain numbers, comma-grouped numbers, optional `$` prefix, accounting
    parentheses `(123.45)`, and scientific notation (from Excel `<v>`).
    Rejects leading-zero identifiers like `'02138'`, NaN, and Infinity.
    """
    s = (raw or "").strip()
    if not s:
        return None

    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()

    has_currency = False
    if s.startswith("-$") or s.startswith("$-"):
        neg = not neg
        s = s[2:].strip()
        has_currency = True
    elif s.startswith("+$") or s.startswith("$+"):
        s = s[2:].strip()
        has_currency = True
    elif s.startswith("$"):
        s = s[1:].strip()
        has_currency = True

    if not s:
        return None

    # Avoid treating leading-zero text identifiers (e.g. ZIP '02138', code '0042') as numeric
    unsigned = s[1:] if s[0] in ("+", "-") else s
    if (
        not has_currency
        and len(unsigned) > 1
        and unsigned[0] == "0"
        and unsigned[1].isdigit()
    ):
        return None

    if _STRICT_NUMBER_RE.fullmatch(s):
        cleaned = s.replace(",", "")
    elif not has_currency and _SCIENTIFIC_RE.fullmatch(s):
        cleaned = s
    else:
        return None

    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    if neg:
        d = -d
    return d


def _fmt_decimal(d: Decimal, *, min_decimals: int = 0) -> str:
    """Format a Decimal as an exact fixed-point string (never scientific notation, never -0)."""
    if d == 0:
        if min_decimals > 0:
            return format(Decimal(0).quantize(Decimal(10) ** -min_decimals), "f")
        exp = d.as_tuple().exponent
        if isinstance(exp, int) and exp < 0:
            return format(Decimal(0).quantize(Decimal(10) ** exp), "f")
        return "0"
    if min_decimals > 0:
        exp = d.as_tuple().exponent
        if isinstance(exp, int) and exp > -min_decimals:
            d = d.quantize(Decimal(10) ** -min_decimals)
    return format(d, "f")


def _validate_file_path(path: Union[str, Path]) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Workbook file not found: {p}")
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError(
            f"Workbook file '{p.name}' is {size:,} bytes, exceeding the 25 MiB ({MAX_FILE_BYTES:,} bytes) safety limit."
        )
    return p


class _SafeZipReader:
    """Zip reader enforcing entry-count, per-member, and cumulative uncompressed byte caps."""

    def __init__(self, zf: zipfile.ZipFile) -> None:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"ZIP archive contains {len(infos)} entries, exceeding safety limit ({MAX_ZIP_ENTRIES}).")
        self._zf = zf
        self._by_name = {info.filename: info for info in infos}
        self._total_read = 0

    def has_member(self, name: str) -> bool:
        return name in self._by_name

    def read_xml_bytes(self, name: str) -> bytes:
        info = self._by_name.get(name)
        if info is None:
            raise ValueError(f"Missing expected workbook member: '{name}'.")
        if info.file_size > MAX_ZIP_MEMBER_BYTES:
            raise ValueError(
                f"Workbook member '{name}' declares uncompressed size {info.file_size:,} bytes, "
                f"exceeding safety limit ({MAX_ZIP_MEMBER_BYTES:,} bytes)."
            )
        remaining = MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES - self._total_read
        cap = min(MAX_ZIP_MEMBER_BYTES, remaining)
        if cap <= 0:
            raise ValueError(
                f"Workbook cumulative uncompressed size exceeds safety limit ({MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:,} bytes)."
            )
        with self._zf.open(info, "r") as fh:
            data = fh.read(cap + 1)
        if len(data) > cap:
            raise ValueError(
                f"Workbook member '{name}' exceeded uncompressed safety cap (possible zip bomb)."
            )
        self._total_read += len(data)
        if _XML_ENTITY_DECL_RE.search(data[:4096]):
            raise ValueError(f"Unsafe XML DOCTYPE/ENTITY declaration detected in '{name}'.")
        return data

    def parse_xml(self, name: str) -> ET.Element:
        raw = self.read_xml_bytes(name)
        try:
            return ET.fromstring(raw)
        except ET.ParseError as exc:
            raise ValueError(f"Malformed XML in workbook member '{name}': {exc}") from exc


def _extract_text_runs(elem: ET.Element) -> str:
    """Extract concatenated text from `<si>` or `<is>` (handling direct `<t>` and `<r><t>`, skipping `<rPh>`)."""
    parts: List[str] = []
    for child in elem:
        lname = _local_name(child.tag)
        if lname == "t":
            if child.text:
                parts.append(child.text)
        elif lname == "r":
            for sub in child:
                if _local_name(sub.tag) == "t" and sub.text:
                    parts.append(sub.text)
    return "".join(parts)


def _read_shared_strings(reader: _SafeZipReader) -> List[str]:
    if not reader.has_member("xl/sharedStrings.xml"):
        return []
    root = reader.parse_xml("xl/sharedStrings.xml")
    strings: List[str] = []
    for child in root:
        if _local_name(child.tag) == "si":
            strings.append(_extract_text_runs(child))
    return strings


def _resolve_workbook_sheets(reader: _SafeZipReader) -> List[Tuple[str, str]]:
    """Return ordered list of `(sheet_name, zip_member_path)` from `xl/workbook.xml` + rels."""
    wb_root = reader.parse_xml("xl/workbook.xml")
    rels: Dict[str, str] = {}
    if reader.has_member("xl/_rels/workbook.xml.rels"):
        rels_root = reader.parse_xml("xl/_rels/workbook.xml.rels")
        for rel in rels_root:
            if _local_name(rel.tag) == "Relationship":
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target")
                if rid and target:
                    rels[rid] = target

    sheets: List[Tuple[str, str]] = []
    for elem in wb_root.iter():
        if _local_name(elem.tag) != "sheet":
            continue
        name = elem.attrib.get("name", "").strip()
        rid = None
        for k, v in elem.attrib.items():
            if _local_name(k) == "id":
                rid = v
                break
        if not name or not rid:
            continue
        target = rels.get(rid)
        if not target:
            continue
        if target.startswith("/"):
            member = posixpath.normpath(target.lstrip("/"))
        else:
            member = posixpath.normpath(posixpath.join("xl", target))
        if member.startswith("..") or member.startswith("/"):
            raise ValueError(f"Unsafe sheet relationship target: '{target}'.")
        if reader.has_member(member):
            sheets.append((name, member))

    if not sheets:
        raise ValueError("No readable worksheets found in .xlsx workbook.")
    return sheets


def _parse_worksheet_grid(
    reader: _SafeZipReader,
    member: str,
    shared_strings: List[str],
) -> List[Dict[int, str]]:
    """Parse a worksheet XML member into a list of sparse `{col_idx: str_value}` row dicts."""
    root = reader.parse_xml(member)
    sheet_data = None
    for child in root:
        if _local_name(child.tag) == "sheetData":
            sheet_data = child
            break
    if sheet_data is None:
        return []

    rows: List[Dict[int, str]] = []
    for row_elem in sheet_data:
        if _local_name(row_elem.tag) != "row":
            continue
        row_cells: Dict[int, str] = {}
        next_col = 0
        for cell_elem in row_elem:
            if _local_name(cell_elem.tag) != "c":
                continue
            col_idx = _parse_cell_col_index(cell_elem.attrib.get("r"), next_col)
            next_col = col_idx + 1
            cell_type = cell_elem.attrib.get("t", "")

            val = ""
            if cell_type == "inlineStr":
                for sub in cell_elem:
                    if _local_name(sub.tag) == "is":
                        val = _extract_text_runs(sub)
                        break
            else:
                v_text = None
                for sub in cell_elem:
                    if _local_name(sub.tag) == "v":
                        v_text = sub.text if sub.text is not None else ""
                        break
                if v_text is None:
                    val = ""
                elif cell_type == "s":
                    try:
                        ss_idx = int(v_text.strip())
                        val = shared_strings[ss_idx] if 0 <= ss_idx < len(shared_strings) else ""
                    except ValueError:
                        val = ""
                elif cell_type == "b":
                    val = "TRUE" if v_text.strip() == "1" else "FALSE"
                else:
                    # Numeric ('n' or omitted), formula string ('str'), or error ('e')
                    val = v_text

            if val != "":
                row_cells[col_idx] = val
        rows.append(row_cells)

    # Strip trailing completely empty rows
    while rows and not any(v.strip() for v in rows[-1].values()):
        rows.pop()
    return rows


def _sparse_grid_to_table(grid: List[Dict[int, str]]) -> Tuple[List[str], List[Dict[str, str]]]:
    """
    Convert a sparse worksheet grid into `(headers, rows)` while preserving exact column-index
    alignment for sparse cell references (`A1`, `C1`, `AA1`).
    """
    # Skip leading empty rows to locate header row
    start_idx = 0
    while start_idx < len(grid) and not any(v.strip() for v in grid[start_idx].values()):
        start_idx += 1
    if start_idx >= len(grid):
        return [], []

    header_row = grid[start_idx]
    data_grid = [
        r for r in grid[start_idx + 1 :]
        if any(v.strip() for v in r.values())
    ]

    # Collect all column indices that have a non-empty header OR non-empty data
    active_cols = sorted(
        {
            c
            for c, v in header_row.items()
            if v.strip()
        }
        | {
            c
            for r in data_grid
            for c, v in r.items()
            if v.strip()
        }
    )
    if not active_cols:
        return [], []

    headers: List[str] = []
    seen: Dict[str, int] = {}
    for c in active_cols:
        raw_h = header_row.get(c, "").strip()
        base = raw_h if raw_h else f"col_{_index_to_col_letters(c)}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        headers.append(base if count == 1 else f"{base}_{count}")

    rows: List[Dict[str, str]] = []
    for r in data_grid:
        row_dict = {
            hdr: r.get(c, "")
            for hdr, c in zip(headers, active_cols)
        }
        rows.append(row_dict)

    return headers, rows


def _load_csv_tables(path: Path) -> Tuple[str, List[Tuple[str, List[str], List[Dict[str, str]]]]]:
    raw_bytes = path.read_bytes()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")

    reader = csv.reader(io.StringIO(text))
    raw_rows = list(reader)

    # Strip trailing empty rows
    while raw_rows and not any((c or "").strip() for c in raw_rows[-1]):
        raw_rows.pop()

    # Convert to sparse grid so header dedup & empty-row handling match .xlsx
    grid: List[Dict[int, str]] = []
    for r in raw_rows:
        row_map = {idx: val for idx, val in enumerate(r) if val != ""}
        grid.append(row_map)

    headers, rows = _sparse_grid_to_table(grid)
    return "csv", [("CSV", headers, rows)]


def _load_workbook_tables(path: Union[str, Path]) -> Tuple[str, List[Tuple[str, List[str], List[Dict[str, str]]]]]:
    p = _validate_file_path(path)
    ext = p.suffix.lower()
    if ext == ".csv":
        return _load_csv_tables(p)
    if ext == ".xlsx":
        try:
            zf_ctx = zipfile.ZipFile(p, "r")
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid .xlsx archive '{p.name}': {exc}") from exc
        with zf_ctx as zf:
            reader = _SafeZipReader(zf)
            shared_strings = _read_shared_strings(reader)
            sheet_specs = _resolve_workbook_sheets(reader)
            tables: List[Tuple[str, List[str], List[Dict[str, str]]]] = []
            for sheet_name, member in sheet_specs:
                grid = _parse_worksheet_grid(reader, member, shared_strings)
                headers, rows = _sparse_grid_to_table(grid)
                tables.append((sheet_name, headers, rows))
        return "xlsx", tables
    raise ValueError(f"Unsupported workbook format '{ext or '(none)'}'. Supported formats: .xlsx, .csv.")


def _analyze_numeric_columns(
    headers: List[str],
    rows: List[Dict[str, str]],
) -> Tuple[List[str], Dict[str, str]]:
    """Detect numeric columns (all non-blank values parse as Decimal) and compute exact Decimal sums."""
    numeric_cols: List[str] = []
    col_sums: Dict[str, str] = {}
    for col in headers:
        total = Decimal("0")
        seen_numeric = 0
        all_valid = True
        for r in rows:
            raw = (r.get(col) or "").strip()
            if not raw:
                continue
            val = _parse_decimal_cell(raw)
            if val is None:
                all_valid = False
                break
            total += val
            seen_numeric += 1
        if all_valid and seen_numeric > 0:
            numeric_cols.append(col)
            col_sums[col] = _fmt_decimal(total)
    return numeric_cols, col_sums


def _resolve_sheet(
    tables: List[Tuple[str, List[str], List[Dict[str, str]]]],
    sheet: Optional[str],
) -> Tuple[str, List[str], List[Dict[str, str]]]:
    if not tables:
        raise ValueError("Workbook contains no sheets.")
    if sheet is None:
        for t in tables:
            low = t[0].strip().lower()
            if low not in _SKIP_DEFAULT_SHEET_NAMES and not low.startswith("license"):
                return t
        return tables[0]

    target = sheet.strip()
    for t in tables:
        if t[0] == target:
            return t
    low_target = target.lower()
    for t in tables:
        if t[0].strip().lower() == low_target:
            return t
    avail = [t[0] for t in tables]
    raise ValueError(f"Sheet '{sheet}' not found. Available sheets: {avail}")


def _resolve_column(headers: Sequence[str], col_name: str, *, context: str = "") -> str:
    if col_name in headers:
        return col_name
    low = col_name.strip().lower()
    for h in headers:
        if h.strip().lower() == low:
            return h
    prefix = f"{context}: " if context else ""
    raise ValueError(f"{prefix}Column '{col_name}' not found. Available columns: {list(headers)}")


def inspect_workbook(
    path: Union[str, Path],
    *,
    preview_rows: int = 10,
) -> Dict[str, Any]:
    """
    Inspect an `.xlsx` or `.csv` workbook deterministically.
    Returns sheet inventory, headers, detected numeric columns, exact Decimal column sums,
    and up to `preview_rows` preview rows per sheet.
    """
    if isinstance(preview_rows, bool) or not isinstance(preview_rows, int) or preview_rows < 0:
        raise ValueError("preview_rows must be a non-negative integer.")

    fmt, tables = _load_workbook_tables(path)
    sheets_out: List[Dict[str, Any]] = []
    for name, headers, rows in tables:
        numeric_cols, col_sums = _analyze_numeric_columns(headers, rows)
        sheets_out.append({
            "name": name,
            "row_count": len(rows),
            "headers": headers,
            "numeric_columns": numeric_cols,
            "column_sums": col_sums,
            "preview_rows": rows[:preview_rows],
        })

    return {
        "path": str(Path(path).expanduser().resolve()),
        "format": fmt,
        "sheet_count": len(sheets_out),
        "sheet_names": [s["name"] for s in sheets_out],
        "sheets": sheets_out,
    }


def query_sheet_exact(
    path: Union[str, Path],
    *,
    sheet: Optional[str] = None,
    filters: Optional[Dict[str, str]] = None,
    contains: Optional[Dict[str, str]] = None,
    group_by: Optional[List[str]] = None,
    sum_columns: Optional[List[str]] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Filter, group, and sum a sheet from an `.xlsx` or `.csv` workbook using exact `Decimal` math.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be a non-negative integer.")

    _, tables = _load_workbook_tables(path)
    sheet_name, headers, rows = _resolve_sheet(tables, sheet)

    resolved_filters: List[Tuple[str, str]] = []
    if filters:
        for col, expected in filters.items():
            resolved_col = _resolve_column(headers, col, context="filters")
            resolved_filters.append((resolved_col, str(expected).strip().lower()))

    resolved_contains: List[Tuple[str, str]] = []
    if contains:
        for col, needle in contains.items():
            resolved_col = _resolve_column(headers, col, context="contains")
            resolved_contains.append((resolved_col, str(needle).strip().lower()))

    resolved_group_by: List[str] = []
    if group_by:
        for col in group_by:
            resolved_group_by.append(_resolve_column(headers, col, context="group_by"))

    if sum_columns is not None:
        target_sum_cols = [_resolve_column(headers, col, context="sum_columns") for col in sum_columns]
    else:
        target_sum_cols, _ = _analyze_numeric_columns(headers, rows)

    matched: List[Dict[str, str]] = []
    for r in rows:
        ok = True
        for col, exp in resolved_filters:
            if (r.get(col) or "").strip().lower() != exp:
                ok = False
                break
        if not ok:
            continue
        for col, needle in resolved_contains:
            if needle not in (r.get(col) or "").strip().lower():
                ok = False
                break
        if ok:
            matched.append(r)

    totals_dec: Dict[str, Decimal] = {col: Decimal("0") for col in target_sum_cols}
    group_counts: Dict[Tuple[str, ...], int] = defaultdict(int)
    group_sums: Dict[Tuple[str, ...], Dict[str, Decimal]] = defaultdict(
        lambda: {col: Decimal("0") for col in target_sum_cols}
    )

    for idx, r in enumerate(matched, start=1):
        gkey = tuple((r.get(col) or "").strip() for col in resolved_group_by) if resolved_group_by else ()
        if resolved_group_by:
            group_counts[gkey] += 1
        for col in target_sum_cols:
            raw = (r.get(col) or "").strip()
            if not raw:
                continue
            val = _parse_decimal_cell(raw)
            if val is None:
                raise ValueError(
                    f"Non-numeric value {raw!r} in sum column '{col}' on matched row {idx} of sheet '{sheet_name}'."
                )
            totals_dec[col] += val
            if resolved_group_by:
                group_sums[gkey][col] += val

    out: Dict[str, Any] = {
        "sheet": sheet_name,
        "headers": headers,
        "total_row_count": len(rows),
        "matched_row_count": len(matched),
        "totals": {col: _fmt_decimal(totals_dec[col]) for col in target_sum_cols},
        "rows": matched[:limit],
        "truncated": len(matched) > limit,
    }

    if resolved_group_by:
        groups_out: List[Dict[str, Any]] = []
        for gkey in sorted(group_counts.keys()):
            groups_out.append({
                "key": {col: val for col, val in zip(resolved_group_by, gkey)},
                "row_count": group_counts[gkey],
                "totals": {col: _fmt_decimal(group_sums[gkey][col]) for col in target_sum_cols},
            })
        out["groups"] = groups_out

    return out


def reconcile_workbook_sheets(
    path: Union[str, Path],
    *,
    left_sheet: str,
    right_sheet: str,
    left_key: str,
    right_key: str,
    left_amount: str,
    right_amount: str,
    right_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Exact Decimal reconciliation between two sheets (same `.xlsx` or across two files if `right_path` is provided).
    Aggregates exact `Decimal` totals by normalized key on each side and reports `left_only`,
    `right_only`, `amount_mismatches`, and exact `variance = left_total - right_total`.
    """
    _, left_tables = _load_workbook_tables(path)
    l_name, l_headers, l_rows = _resolve_sheet(left_tables, left_sheet)

    if right_path is not None:
        _, right_tables = _load_workbook_tables(right_path)
    else:
        right_tables = left_tables
    r_name, r_headers, r_rows = _resolve_sheet(right_tables, right_sheet)

    l_key_col = _resolve_column(l_headers, left_key, context=f"left_sheet '{l_name}'")
    l_amt_col = _resolve_column(l_headers, left_amount, context=f"left_sheet '{l_name}'")
    r_key_col = _resolve_column(r_headers, right_key, context=f"right_sheet '{r_name}'")
    r_amt_col = _resolve_column(r_headers, right_amount, context=f"right_sheet '{r_name}'")

    def _aggregate(
        rows: List[Dict[str, str]],
        key_col: str,
        amt_col: str,
        side_label: str,
    ) -> Tuple[Dict[str, Decimal], Dict[str, int], Decimal, int]:
        sums: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        counts: Dict[str, int] = defaultdict(int)
        total = Decimal("0")
        used_rows = 0
        for idx, r in enumerate(rows, start=1):
            raw_k = (r.get(key_col) or "").strip()
            raw_a = (r.get(amt_col) or "").strip()
            if not raw_k and not raw_a:
                continue
            if not raw_k:
                raise ValueError(f"{side_label}: Blank key on row {idx} with non-blank amount {raw_a!r}.")
            val = Decimal("0") if not raw_a else _parse_decimal_cell(raw_a)
            if val is None:
                raise ValueError(f"{side_label}: Non-numeric amount {raw_a!r} for key {raw_k!r} on row {idx}.")
            norm_k = raw_k.upper()
            sums[norm_k] += val
            counts[norm_k] += 1
            total += val
            used_rows += 1
        return sums, counts, total, used_rows

    l_sums, l_counts, l_total, l_used = _aggregate(l_rows, l_key_col, l_amt_col, f"left_sheet '{l_name}'")
    r_sums, r_counts, r_total, r_used = _aggregate(r_rows, r_key_col, r_amt_col, f"right_sheet '{r_name}'")

    all_keys = sorted(set(l_sums.keys()) | set(r_sums.keys()))
    matched_keys_count = 0
    left_only: List[Dict[str, Any]] = []
    right_only: List[Dict[str, Any]] = []
    amount_mismatches: List[Dict[str, Any]] = []

    for k in all_keys:
        in_l = k in l_sums
        in_r = k in r_sums
        if in_l and not in_r:
            left_only.append({
                "key": k,
                "amount": _fmt_decimal(l_sums[k], min_decimals=2),
                "row_count": l_counts[k],
            })
        elif in_r and not in_l:
            right_only.append({
                "key": k,
                "amount": _fmt_decimal(r_sums[k], min_decimals=2),
                "row_count": r_counts[k],
            })
        else:
            diff = l_sums[k] - r_sums[k]
            if diff == 0:
                matched_keys_count += 1
            else:
                amount_mismatches.append({
                    "key": k,
                    "left_amount": _fmt_decimal(l_sums[k], min_decimals=2),
                    "right_amount": _fmt_decimal(r_sums[k], min_decimals=2),
                    "variance": _fmt_decimal(diff, min_decimals=2),
                    "left_row_count": l_counts[k],
                    "right_row_count": r_counts[k],
                })

    variance = l_total - r_total
    reconciled = (
        variance == 0
        and len(left_only) == 0
        and len(right_only) == 0
        and len(amount_mismatches) == 0
    )

    return {
        "left_sheet": l_name,
        "right_sheet": r_name,
        "left_row_count": l_used,
        "right_row_count": r_used,
        "left_key_count": len(l_sums),
        "right_key_count": len(r_sums),
        "left_total": _fmt_decimal(l_total, min_decimals=2),
        "right_total": _fmt_decimal(r_total, min_decimals=2),
        "variance": _fmt_decimal(variance, min_decimals=2),
        "reconciled": reconciled,
        "matched_keys_count": matched_keys_count,
        "left_only": left_only,
        "right_only": right_only,
        "amount_mismatches": amount_mismatches,
    }


WORKBOOK_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "workbook_inspect",
        "description": (
            "Inspect a local .xlsx or .csv workbook (strictly confined inside LOCAL_CPA_HOME) "
            "using pure-stdlib exact Decimal math. Returns sheet names, row counts, headers, "
            "detected numeric columns, exact Decimal column sums, and preview rows."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to .xlsx or .csv file strictly inside LOCAL_CPA_HOME.",
                },
                "preview_rows": {
                    "type": "integer",
                    "default": 10,
                    "description": "Maximum number of preview data rows per sheet.",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "workbook_query",
        "description": (
            "Query a sheet in a local .xlsx or .csv workbook with case-insensitive exact filters, "
            "substring contains filters, optional group_by subtotals, and exact Decimal column totals."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to .xlsx or .csv file strictly inside LOCAL_CPA_HOME.",
                },
                "sheet": {
                    "type": "string",
                    "description": "Optional sheet name (defaults to first non-license sheet).",
                },
                "filters": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional map of column -> exact case-insensitive value to match.",
                },
                "contains": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional map of column -> case-insensitive substring to match.",
                },
                "group_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of columns to group matched rows by with exact Decimal subtotals.",
                },
                "sum_columns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of columns to sum (defaults to all detected numeric columns).",
                },
                "limit": {
                    "type": "integer",
                    "default": 100,
                    "description": "Maximum number of matched rows to return.",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "workbook_reconcile",
        "description": (
            "Reconcile two sheets (in one .xlsx or across two .xlsx/.csv files strictly inside LOCAL_CPA_HOME) "
            "using exact Decimal math. Aggregates by normalized key and reports left_total, right_total, "
            "variance, matched_keys_count, left_only, right_only, and amount_mismatches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to left .xlsx or .csv workbook strictly inside LOCAL_CPA_HOME.",
                },
                "right_path": {
                    "type": "string",
                    "description": "Optional path to right .xlsx or .csv workbook strictly inside LOCAL_CPA_HOME.",
                },
                "left_sheet": {"type": "string", "description": "Left sheet name (use 'CSV' for CSV files)."},
                "right_sheet": {"type": "string", "description": "Right sheet name (use 'CSV' for CSV files)."},
                "left_key": {"type": "string", "description": "Key column name on the left sheet."},
                "right_key": {"type": "string", "description": "Key column name on the right sheet."},
                "left_amount": {"type": "string", "description": "Numeric amount column name on the left sheet."},
                "right_amount": {"type": "string", "description": "Numeric amount column name on the right sheet."},
            },
            "required": [
                "path",
                "left_sheet",
                "right_sheet",
                "left_key",
                "right_key",
                "left_amount",
                "right_amount",
            ],
        },
    },
]
