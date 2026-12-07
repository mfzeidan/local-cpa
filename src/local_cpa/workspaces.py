"""
Multi-client CPA workspace management and firm-wide shared rule store for LocalCPA v0.3+.

Layout under LOCAL_CPA_HOME (default ~/.local-cpa/):
  firm/
    firm.sqlite           # Cross-client rules, workspace registry, firm metadata (0600)
  books/
    <slug>/
      books.sqlite        # Core Schema v2 ledger + SMB v1 sidecar tables (0600)
      documents/          # Content-addressed source CSVs, PDFs, receipts, W-9s (0600)
      exports/            # Immutable year-end packets & client question exports

All workspace slugs are strictly validated against `^[a-z0-9][a-z0-9_-]{0,62}$`
and verified with `Path.relative_to()` confinement under `books/`.
"""
from __future__ import annotations

import calendar
import datetime
import hashlib
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import get_books_dir, get_firm_db_path
from .ledger import (
    ACCOUNT_TYPES,
    _insert_entry_tx,
    _safe_rollback,
    _utc_now_iso,
    init_ledger,
    open_ledger,
    open_ledger_ro,
    validate_iso_date,
)
from .schema_smb import ensure_smb_schema, has_smb_schema
from .tax_tables import canonical_template_name, get_entity_type_for_template

FIRM_SCHEMA_VERSION = "1"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
RESERVED_SLUGS = frozenset(
    {
        "firm",
        "all",
        "default",
        "system",
        "admin",
        "new",
        "api",
        "static",
        "con",
        "prn",
        "aux",
        "nul",
    }
)
VALID_FILING_STATUSES = frozenset({"single", "mfj", "mfs", "hoh"})
VALID_BANK_KINDS = frozenset({"checking", "savings", "credit_card"})
VALID_SIGN_CONVENTIONS = frozenset({"positive_inflow", "positive_outflow", "split_dr_cr"})

FIRM_DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS firm_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workspaces_registry (
        slug TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        template TEXT NOT NULL,
        tax_year INTEGER NOT NULL,
        filing_status TEXT NOT NULL DEFAULT 'single',
        industry TEXT NOT NULL DEFAULT '',
        ein_last4 TEXT NOT NULL DEFAULT '',
        fiscal_year_start TEXT,
        fiscal_year_end TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS firm_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pattern TEXT NOT NULL,
        match_type TEXT NOT NULL DEFAULT 'contains'
            CHECK (match_type IN ('exact', 'startswith', 'contains', 'regex')),
        target_account_code TEXT NOT NULL,
        template TEXT NOT NULL DEFAULT 'schedule-c-cash',
        vendor_name TEXT NOT NULL DEFAULT '',
        auto_approve INTEGER NOT NULL DEFAULT 0 CHECK (auto_approve IN (0, 1)),
        priority INTEGER NOT NULL DEFAULT 100,
        active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
        hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
        version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_firm_rules_active_priority
    ON firm_rules(active, priority)
    """,
)


@dataclass(frozen=True)
class WorkspacePaths:
    slug: str
    root_dir: Path
    books_db: Path
    documents_dir: Path
    exports_dir: Path


def _chmod_0600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _chmod_0700(path: Path) -> None:
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _chmod_sqlite_files(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            _chmod_0600(candidate)


def _books_root_for(data_dir: Optional[Path]) -> Path:
    if data_dir is not None:
        return (Path(data_dir).expanduser() / "books").resolve()
    return get_books_dir().resolve()


def _firm_db_for(data_dir: Optional[Path]) -> Path:
    if data_dir is not None:
        return (Path(data_dir).expanduser() / "firm" / "firm.sqlite").resolve()
    return get_firm_db_path().resolve()


def validate_workspace_slug(slug: str) -> str:
    """
    Validate a client workspace slug strictly against `^[a-z0-9][a-z0-9_-]{0,62}$`.
    Rejects path traversal, uppercase letters, whitespace, empty strings, and reserved names.
    """
    if not isinstance(slug, str):
        raise ValueError(f"Workspace slug must be a string, got {type(slug).__name__}")
    if not slug or not SLUG_RE.fullmatch(slug):
        raise ValueError(
            f"Invalid workspace slug {slug!r}. Must match ^[a-z0-9][a-z0-9_-]{{0,62}}$ "
            "(lowercase alphanumeric start, 1-63 chars, no path separators or spaces)."
        )
    if slug in RESERVED_SLUGS:
        raise ValueError(f"Workspace slug {slug!r} is reserved.")
    return slug


def resolve_workspace_paths(slug: str, data_dir: Optional[Path] = None) -> WorkspacePaths:
    """Resolve and verify path confinement for a client workspace under `books/<slug>/`."""
    clean_slug = validate_workspace_slug(slug)
    books_root = _books_root_for(data_dir)
    root_dir = (books_root / clean_slug).resolve()
    try:
        rel = root_dir.relative_to(books_root)
    except ValueError as exc:
        raise ValueError(f"Workspace path for {clean_slug!r} escapes books root.") from exc
    if len(rel.parts) != 1 or rel.parts[0] != clean_slug:
        raise ValueError(f"Workspace path for {clean_slug!r} failed confinement check.")
    return WorkspacePaths(
        slug=clean_slug,
        root_dir=root_dir,
        books_db=root_dir / "books.sqlite",
        documents_dir=root_dir / "documents",
        exports_dir=root_dir / "exports",
    )


def open_firm_db(firm_db_path: Optional[Path] = None) -> sqlite3.Connection:
    """
    Open (creating if absent) the firm-wide SQLite database with `0o600` permissions,
    initializing `firm_meta`, `workspaces_registry`, and `firm_rules`.
    """
    path = Path(firm_db_path).expanduser() if firm_db_path is not None else get_firm_db_path()
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        _chmod_0700(path.parent)
    is_new = not path.exists()

    con = sqlite3.connect(path, timeout=15.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 10000")
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA recursive_triggers = ON")
    con.execute("PRAGMA journal_mode = WAL")

    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        for stmt in FIRM_DDL_STATEMENTS:
            con.execute(stmt)
        fcols = {r[1] for r in con.execute("PRAGMA table_info(firm_rules)").fetchall()}
        if "template" not in fcols:
            con.execute(
                "ALTER TABLE firm_rules ADD COLUMN template TEXT NOT NULL DEFAULT 'schedule-c-cash'"
            )
        wcols = {r[1] for r in con.execute("PRAGMA table_info(workspaces_registry)").fetchall()}
        if "fiscal_year_start" not in wcols:
            con.execute("ALTER TABLE workspaces_registry ADD COLUMN fiscal_year_start TEXT")
        if "fiscal_year_end" not in wcols:
            con.execute("ALTER TABLE workspaces_registry ADD COLUMN fiscal_year_end TEXT")
        con.execute(
            "INSERT OR IGNORE INTO firm_meta(key, value) VALUES ('firm_schema_version', ?)",
            (FIRM_SCHEMA_VERSION,),
        )
        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        con.close()
        raise

    _chmod_sqlite_files(path)
    return con


def _shift_iso_date_years(
    iso_date: str,
    years: int,
    *,
    preserve_month_end: bool = False,
) -> str:
    """
    Shift a validated YYYY-MM-DD date by `years`, clamping Feb 29 to Feb 28 on non-leap years.
    When `preserve_month_end=True` and `iso_date` is the last day of its month (e.g. Feb 28
    in a non-leap year or Feb 29 in a leap year), preserve month-end in the target year
    (e.g. `2026-02-28` + 2 years -> `2028-02-29`).
    """
    d = datetime.date.fromisoformat(iso_date)
    target_year = d.year + years
    last_day_src = calendar.monthrange(d.year, d.month)[1]
    last_day_tgt = calendar.monthrange(target_year, d.month)[1]
    if preserve_month_end and d.day == last_day_src:
        return datetime.date(target_year, d.month, last_day_tgt).isoformat()
    return datetime.date(target_year, d.month, min(d.day, last_day_tgt)).isoformat()


def get_workspace_fiscal_period(
    ws: Dict[str, Any],
    tax_year: Optional[int] = None,
) -> Tuple[str, str]:
    """
    Return `(start_date, end_date)` for a workspace, respecting custom non-calendar
    fiscal years (e.g. `2025-05-01` .. `2026-04-30`) and defaulting cleanly to calendar
    year `{ty}-01-01` .. `{ty}-12-31` when omitted.

    If `tax_year` is explicitly provided and differs from `ws['tax_year']`, custom
    fiscal-year bounds are shifted by `(tax_year - ws['tax_year'])` years.
    """
    raw_ws_ty = ws.get("tax_year") if isinstance(ws, dict) else None
    ws_ty: Optional[int] = None
    if isinstance(raw_ws_ty, int) and not isinstance(raw_ws_ty, bool):
        ws_ty = raw_ws_ty
    elif isinstance(raw_ws_ty, str) and raw_ws_ty.strip().isdigit():
        ws_ty = int(raw_ws_ty.strip())

    if tax_year is not None:
        if isinstance(tax_year, bool) or not isinstance(tax_year, int) or not (2000 <= tax_year <= 2100):
            raise ValueError(f"Invalid tax_year: {tax_year!r}")
        eff_ty = tax_year
    else:
        eff_ty = ws_ty if ws_ty is not None else 2026

    raw_start = str(ws.get("fiscal_year_start") or "").strip() if isinstance(ws, dict) else ""
    raw_end = str(ws.get("fiscal_year_end") or "").strip() if isinstance(ws, dict) else ""

    if raw_start and raw_end:
        sdate = validate_iso_date(raw_start, "fiscal_year_start")
        edate = validate_iso_date(raw_end, "fiscal_year_end")
        if sdate >= edate:
            raise ValueError(f"fiscal_year_start ({sdate}) must be strictly before fiscal_year_end ({edate}).")
        if tax_year is not None and ws_ty is not None and tax_year != ws_ty:
            delta = tax_year - ws_ty
            return (
                _shift_iso_date_years(sdate, delta),
                _shift_iso_date_years(edate, delta, preserve_month_end=True),
            )
        return sdate, edate

    return f"{eff_ty}-01-01", f"{eff_ty}-12-31"


def create_workspace(
    slug: str,
    display_name: str,
    *,
    template: str = "schedule-c-cash",
    tax_year: int = 2026,
    filing_status: str = "single",
    industry: str = "",
    ein_last4: str = "",
    fiscal_year_start: Optional[str] = None,
    fiscal_year_end: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Create a new isolated client workspace under `books/<slug>/`, initialize `books.sqlite`
    with the requested template + SMB sidecar schema + `tax_profile`, and register it in `firm.sqlite`.
    """
    clean_slug = validate_workspace_slug(slug)
    name_clean = str(display_name).strip()
    if not name_clean:
        raise ValueError("display_name is required.")
    if isinstance(tax_year, bool) or not isinstance(tax_year, int) or not (2000 <= tax_year <= 2100):
        raise ValueError(f"Invalid tax_year: {tax_year!r}")
    status_clean = str(filing_status).strip().lower()
    if status_clean not in VALID_FILING_STATUSES:
        raise ValueError(
            f"Invalid filing_status {filing_status!r}. Choose from: {sorted(VALID_FILING_STATUSES)}"
        )
    ein_clean = str(ein_last4).strip()
    if ein_clean and not re.fullmatch(r"\d{4}", ein_clean):
        raise ValueError("ein_last4 must be empty or exactly 4 digits (never store full EIN/SSN).")
    industry_clean = str(industry).strip()

    fy_start_raw = str(fiscal_year_start).strip() if fiscal_year_start is not None else ""
    fy_end_raw = str(fiscal_year_end).strip() if fiscal_year_end is not None else ""
    if bool(fy_start_raw) != bool(fy_end_raw):
        raise ValueError(
            "Both fiscal_year_start and fiscal_year_end must be provided together (or omit both for calendar year)."
        )
    if fy_start_raw and fy_end_raw:
        fy_start = validate_iso_date(fy_start_raw, "fiscal_year_start")
        fy_end = validate_iso_date(fy_end_raw, "fiscal_year_end")
        if fy_start >= fy_end:
            raise ValueError(
                f"fiscal_year_start ({fy_start}) must be strictly before fiscal_year_end ({fy_end})."
            )
    else:
        fy_start = f"{tax_year}-01-01"
        fy_end = f"{tax_year}-12-31"

    canon_tpl = canonical_template_name(template)
    entity_type = get_entity_type_for_template(canon_tpl)
    is_cash_smb = canon_tpl in {
        "schedule-c-cash",
        "s-corp-1120s",
        "partnership-1065",
        "schedule-e-rental",
    }

    paths = resolve_workspace_paths(clean_slug, data_dir=data_dir)
    if paths.books_db.exists():
        raise ValueError(f"Workspace '{clean_slug}' already exists at {paths.books_db}")

    paths.root_dir.mkdir(parents=True, exist_ok=True)
    paths.documents_dir.mkdir(parents=True, exist_ok=True)
    paths.exports_dir.mkdir(parents=True, exist_ok=True)
    _chmod_0700(paths.root_dir)
    _chmod_0700(paths.documents_dir)
    _chmod_0700(paths.exports_dir)

    init_info = init_ledger(paths.books_db, template=canon_tpl)
    now = _utc_now_iso()

    con = open_ledger(paths.books_db)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con, seed_template=canon_tpl)
        meta_pairs = [
            ("client_slug", clean_slug),
            ("display_name", name_clean),
            ("template", canon_tpl),
            ("tax_year", str(tax_year)),
            ("fiscal_year_start", fy_start),
            ("fiscal_year_end", fy_end),
            ("industry", industry_clean),
            ("ein_last4", ein_clean),
            ("created_at", now),
        ]
        for k, v in meta_pairs:
            con.execute(
                "INSERT OR REPLACE INTO ext_meta(key, value) VALUES (?, ?)",
                (k, v),
            )
        con.execute(
            """
            INSERT OR REPLACE INTO tax_profile(
                tax_year, entity_type, filing_status, accounting_basis,
                prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents,
                is_sstb, updated_at
            ) VALUES (?, ?, ?, ?, 0, 0, 0, 0, ?)
            """,
            (
                tax_year,
                entity_type,
                status_clean,
                "cash" if is_cash_smb else "full_accrual",
                now,
            ),
        )
        con.execute("COMMIT")
        in_tx = False
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()

    fcon = open_firm_db(_firm_db_for(data_dir))
    fin_tx = False
    try:
        fcon.execute("BEGIN IMMEDIATE")
        fin_tx = True
        fcon.execute(
            """
            INSERT OR REPLACE INTO workspaces_registry(
                slug, display_name, template, tax_year, filing_status,
                industry, ein_last4, fiscal_year_start, fiscal_year_end,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_slug,
                name_clean,
                canon_tpl,
                tax_year,
                status_clean,
                industry_clean,
                ein_clean,
                fy_start,
                fy_end,
                now,
                now,
            ),
        )
        fcon.execute("COMMIT")
        fin_tx = False
    except Exception:
        _safe_rollback(fcon, fin_tx)
        raise
    finally:
        fcon.close()

    return {
        "slug": clean_slug,
        "display_name": name_clean,
        "template": canon_tpl,
        "entity_type": entity_type,
        "tax_year": tax_year,
        "fiscal_year_start": fy_start,
        "fiscal_year_end": fy_end,
        "filing_status": status_clean,
        "industry": industry_clean,
        "ein_last4": ein_clean,
        "books_db": str(paths.books_db),
        "documents_dir": str(paths.documents_dir),
        "exports_dir": str(paths.exports_dir),
        "funds": init_info["funds"],
        "accounts": init_info["accounts"],
        "schema_version": init_info["schema_version"],
        "created_at": now,
    }


def list_workspaces(data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List all registered client workspaces from `firm.sqlite`, ordered by slug."""
    fcon = open_firm_db(_firm_db_for(data_dir))
    try:
        rows = fcon.execute(
            """
            SELECT slug, display_name, template, tax_year, filing_status,
                   industry, ein_last4, fiscal_year_start, fiscal_year_end,
                   created_at, updated_at
            FROM workspaces_registry
            ORDER BY slug ASC
            """
        ).fetchall()
    finally:
        fcon.close()

    out: List[Dict[str, Any]] = []
    for r in rows:
        paths = resolve_workspace_paths(r["slug"], data_dir=data_dir)
        fy_start, fy_end = get_workspace_fiscal_period(
            {
                "tax_year": r["tax_year"],
                "fiscal_year_start": r["fiscal_year_start"],
                "fiscal_year_end": r["fiscal_year_end"],
            }
        )
        out.append(
            {
                "slug": r["slug"],
                "display_name": r["display_name"],
                "template": r["template"],
                "tax_year": r["tax_year"],
                "fiscal_year_start": fy_start,
                "fiscal_year_end": fy_end,
                "filing_status": r["filing_status"],
                "industry": r["industry"],
                "ein_last4": r["ein_last4"],
                "books_db": str(paths.books_db),
                "exists": paths.books_db.is_file(),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )
    return out


def get_workspace(slug: str, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Return full workspace metadata for `slug`, raising FileNotFoundError if absent."""
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    fcon = open_firm_db(_firm_db_for(data_dir))
    try:
        reg = fcon.execute(
            """
            SELECT slug, display_name, template, tax_year, filing_status,
                   industry, ein_last4, fiscal_year_start, fiscal_year_end,
                   created_at, updated_at
            FROM workspaces_registry
            WHERE slug = ?
            """,
            (paths.slug,),
        ).fetchone()
    finally:
        fcon.close()

    if reg is None and not paths.books_db.is_file():
        raise FileNotFoundError(f"Workspace '{paths.slug}' not found.")

    ext_meta: Dict[str, str] = {}
    if paths.books_db.is_file():
        con = open_ledger_ro(paths.books_db)
        try:
            if has_smb_schema(con):
                ext_meta = {
                    r["key"]: r["value"]
                    for r in con.execute("SELECT key, value FROM ext_meta").fetchall()
                }
        finally:
            con.close()

    ty = reg["tax_year"] if reg else (int(ext_meta["tax_year"]) if ext_meta.get("tax_year", "").isdigit() else None)
    raw_fy_start = (reg["fiscal_year_start"] if reg and reg["fiscal_year_start"] else None) or ext_meta.get("fiscal_year_start")
    raw_fy_end = (reg["fiscal_year_end"] if reg and reg["fiscal_year_end"] else None) or ext_meta.get("fiscal_year_end")
    fy_start, fy_end = get_workspace_fiscal_period(
        {
            "tax_year": ty,
            "fiscal_year_start": raw_fy_start,
            "fiscal_year_end": raw_fy_end,
        }
    )

    return {
        "slug": paths.slug,
        "display_name": reg["display_name"] if reg else ext_meta.get("display_name", paths.slug),
        "template": reg["template"] if reg else ext_meta.get("template", ""),
        "tax_year": ty,
        "fiscal_year_start": fy_start,
        "fiscal_year_end": fy_end,
        "filing_status": reg["filing_status"] if reg else "single",
        "industry": reg["industry"] if reg else ext_meta.get("industry", ""),
        "ein_last4": reg["ein_last4"] if reg else ext_meta.get("ein_last4", ""),
        "books_db": str(paths.books_db),
        "documents_dir": str(paths.documents_dir),
        "exports_dir": str(paths.exports_dir),
        "exists": paths.books_db.is_file(),
        "created_at": reg["created_at"] if reg else ext_meta.get("created_at", ""),
        "updated_at": reg["updated_at"] if reg else "",
    }


def open_workspace_ledger(slug: str, data_dir: Optional[Path] = None) -> sqlite3.Connection:
    """Open a writable SQLite connection to a validated client workspace's `books.sqlite`."""
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    if not paths.books_db.is_file():
        raise FileNotFoundError(f"Workspace '{paths.slug}' ledger not found: {paths.books_db}")
    return open_ledger(paths.books_db)


def open_workspace_ledger_ro(slug: str, data_dir: Optional[Path] = None) -> sqlite3.Connection:
    """Open a strictly read-only (`mode=ro`) SQLite connection to a client workspace's `books.sqlite`."""
    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    if not paths.books_db.is_file():
        raise FileNotFoundError(f"Workspace '{paths.slug}' ledger not found: {paths.books_db}")
    return open_ledger_ro(paths.books_db)


def add_bank_account(
    slug: str,
    *,
    account_code: str,
    account_name: Optional[str] = None,
    institution: str = "",
    last4: str = "",
    kind: str = "checking",
    sign_convention: str = "positive_inflow",
    opening_balance_cents: int = 0,
    opening_date: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Register a bank or credit-card account in the client workspace, creating its GL
    account if not yet present. If `opening_balance_cents != 0`, atomically posts an
    opening-balance journal entry against `3000 Opening Balance Equity` in the same
    `BEGIN IMMEDIATE` transaction, respecting asset (DR) vs. credit-card liability (CR)
    normal sides.
    """
    code = str(account_code).strip()
    if not code:
        raise ValueError("account_code is required.")
    kind_clean = str(kind).strip().lower()
    if kind_clean not in VALID_BANK_KINDS:
        raise ValueError(f"Invalid kind {kind!r}. Choose from: {sorted(VALID_BANK_KINDS)}")
    sign_clean = str(sign_convention).strip().lower()
    if sign_clean not in VALID_SIGN_CONVENTIONS:
        raise ValueError(
            f"Invalid sign_convention {sign_convention!r}. Choose from: {sorted(VALID_SIGN_CONVENTIONS)}"
        )
    if isinstance(opening_balance_cents, bool) or not isinstance(opening_balance_cents, int):
        raise ValueError("opening_balance_cents must be an integer (exact cents).")
    last4_clean = str(last4).strip()
    if last4_clean and not re.fullmatch(r"\d{4}", last4_clean):
        raise ValueError("last4 must be empty or exactly 4 digits.")
    inst_clean = str(institution).strip()

    odate: Optional[str] = None
    if opening_balance_cents != 0:
        if not opening_date:
            raise ValueError("opening_date is required when opening_balance_cents != 0.")
        odate = validate_iso_date(opening_date, "opening_date")
    elif opening_date is not None:
        odate = validate_iso_date(opening_date, "opening_date")

    expected_acct_type = "LIABILITY" if kind_clean == "credit_card" else "ASSET"
    default_name = (
        f"{inst_clean} {kind_clean.replace('_', ' ').title()} {last4_clean}".strip()
        if (inst_clean or last4_clean)
        else f"{kind_clean.replace('_', ' ').title()} {code}"
    )

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        existing_bank = con.execute(
            "SELECT id FROM bank_accounts WHERE account_code = ?",
            (code,),
        ).fetchone()
        if existing_bank is not None:
            raise ValueError(f"Bank account already registered for GL account_code '{code}'.")

        acct_row = con.execute(
            "SELECT code, name, acct_type FROM accounts WHERE code = ?",
            (code,),
        ).fetchone()
        if acct_row is None:
            resolved_name = (account_name.strip() if account_name else "") or default_name
            con.execute(
                "INSERT INTO accounts(code, name, acct_type, normal_side, gasb34_class) VALUES (?, ?, ?, ?, 'operating')",
                (code, resolved_name, expected_acct_type, ACCOUNT_TYPES[expected_acct_type]),
            )
            con.execute(
                """
                INSERT OR IGNORE INTO account_tax_map(
                    account_code, tax_form, tax_line, report_section,
                    cash_flow_section, deductibility_bps, track_1099
                ) VALUES (?, 'sched_c', 'NONE_balance_sheet', ?, ?, 0, 0)
                """,
                (
                    code,
                    "liability" if kind_clean == "credit_card" else "asset",
                    "operating" if kind_clean == "credit_card" else "cash",
                ),
            )
        else:
            if acct_row["acct_type"] != expected_acct_type:
                raise ValueError(
                    f"GL account '{code}' has acct_type={acct_row['acct_type']}, "
                    f"incompatible with bank kind={kind_clean!r} (requires {expected_acct_type})."
                )
            requested_name = account_name.strip() if account_name else ""
            if requested_name and requested_name != acct_row["name"]:
                used = con.execute(
                    "SELECT 1 FROM journal_lines WHERE account_code = ? LIMIT 1",
                    (code,),
                ).fetchone()
                if used is None:
                    con.execute(
                        "UPDATE accounts SET name = ? WHERE code = ?",
                        (requested_name, code),
                    )
                    resolved_name = requested_name
                else:
                    resolved_name = acct_row["name"]
            else:
                resolved_name = acct_row["name"]

        now = _utc_now_iso()
        cur = con.execute(
            """
            INSERT INTO bank_accounts(
                account_code, institution, last4, kind, sign_convention, column_map_json, created_at
            ) VALUES (?, ?, ?, ?, ?, '{}', ?)
            """,
            (code, inst_clean, last4_clean, kind_clean, sign_clean, now),
        )
        bank_account_id = cur.lastrowid

        opening_entry: Optional[Dict[str, Any]] = None
        if opening_balance_cents != 0:
            eq_row = con.execute("SELECT code FROM accounts WHERE code = '3000'").fetchone()
            if eq_row is None:
                raise ValueError(
                    "GL equity account '3000' (Opening Balance Equity) is required to post opening balance."
                )
            fund_row = con.execute(
                "SELECT code FROM funds ORDER BY CASE WHEN code = 'MAIN' THEN 0 ELSE 1 END, code ASC LIMIT 1"
            ).fetchone()
            if fund_row is None:
                raise ValueError("No fund configured in workspace ledger.")
            fund_code = fund_row["code"]

            abs_cents = abs(opening_balance_cents)
            if kind_clean == "credit_card":
                # Liability (CR normal): positive balance owed -> DR 3000 Equity / CR Credit Card
                # Negative balance (overpayment/credit) -> DR Credit Card / CR 3000 Equity
                if opening_balance_cents > 0:
                    norm_lines = [
                        {"account_code": "3000", "debit_cents": abs_cents, "credit_cents": 0, "memo": f"Opening balance {code}"},
                        {"account_code": code, "debit_cents": 0, "credit_cents": abs_cents, "memo": f"Opening balance {resolved_name}"},
                    ]
                else:
                    norm_lines = [
                        {"account_code": code, "debit_cents": abs_cents, "credit_cents": 0, "memo": f"Opening credit balance {resolved_name}"},
                        {"account_code": "3000", "debit_cents": 0, "credit_cents": abs_cents, "memo": f"Opening credit balance {code}"},
                    ]
            else:
                # Checking / Savings Asset (DR normal): positive balance -> DR Bank / CR 3000 Equity
                # Negative balance (overdraft) -> DR 3000 Equity / CR Bank
                if opening_balance_cents > 0:
                    norm_lines = [
                        {"account_code": code, "debit_cents": abs_cents, "credit_cents": 0, "memo": f"Opening balance {resolved_name}"},
                        {"account_code": "3000", "debit_cents": 0, "credit_cents": abs_cents, "memo": f"Opening balance {code}"},
                    ]
                else:
                    norm_lines = [
                        {"account_code": "3000", "debit_cents": abs_cents, "credit_cents": 0, "memo": f"Opening overdraft {code}"},
                        {"account_code": code, "debit_cents": 0, "credit_cents": abs_cents, "memo": f"Opening overdraft {resolved_name}"},
                    ]

            assert odate is not None
            opening_entry = _insert_entry_tx(
                con,
                entry_date=odate,
                fund_code=fund_code,
                description=f"Opening Balance: {resolved_name}",
                norm_lines=norm_lines,
                dr_sum=abs_cents,
                reference=f"OPENING:{code}",
            )

        con.execute("COMMIT")
        in_tx = False
        return {
            "id": bank_account_id,
            "account_code": code,
            "account_name": resolved_name,
            "institution": inst_clean,
            "last4": last4_clean,
            "kind": kind_clean,
            "sign_convention": sign_clean,
            "opening_balance_cents": opening_balance_cents,
            "opening_entry": opening_entry,
            "created_at": now,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def list_bank_accounts(slug: str, data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List all configured bank/card accounts in a client workspace (read-only)."""
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return []
        rows = con.execute(
            """
            SELECT b.id, b.account_code, a.name AS account_name, a.acct_type, a.normal_side,
                   b.institution, b.last4, b.kind, b.sign_convention, b.column_map_json, b.created_at
            FROM bank_accounts b
            JOIN accounts a ON a.code = b.account_code
            ORDER BY b.account_code ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _sanitize_filename(filename: str) -> str:
    base = Path(str(filename)).name
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    if not safe:
        safe = "document.bin"
    return safe[:100]


def store_source_document(
    slug: str,
    content: bytes,
    filename: str,
    mime_type: str = "text/csv",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Store a content-addressed source document under
    `books/<slug>/documents/<sha[:2]>/<sha>_<safe_filename>` with `0o600` permissions
    and record an immutable `source_documents` row. Identical SHA-256 uploads deduplicate
    cleanly and return the existing record with `deduplicated=True`.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes or bytearray")
    raw_bytes = bytes(content)
    sha = hashlib.sha256(raw_bytes).hexdigest()
    safe_name = _sanitize_filename(filename)
    orig_name = Path(str(filename)).name or safe_name
    mime_clean = str(mime_type).strip() or "application/octet-stream"

    paths = resolve_workspace_paths(slug, data_dir=data_dir)
    rel_path = f"{sha[:2]}/{sha}_{safe_name}"
    shard_dir = paths.documents_dir / sha[:2]
    abs_path = (paths.documents_dir / rel_path).resolve()

    # Defense-in-depth confinement under workspace documents_dir
    paths.documents_dir.mkdir(parents=True, exist_ok=True)
    abs_path.relative_to(paths.documents_dir.resolve())

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    wrote_file = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)

        existing = con.execute(
            "SELECT id, sha256, filename, mime_type, byte_size, rel_path, uploaded_at "
            "FROM source_documents WHERE sha256 = ?",
            (sha,),
        ).fetchone()
        if existing is not None:
            con.execute("COMMIT")
            in_tx = False
            existing_abs = (paths.documents_dir / existing["rel_path"]).resolve()
            existing_abs.relative_to(paths.documents_dir.resolve())
            return {
                "id": existing["id"],
                "sha256": existing["sha256"],
                "filename": existing["filename"],
                "mime_type": existing["mime_type"],
                "byte_size": existing["byte_size"],
                "rel_path": existing["rel_path"],
                "abs_path": str(existing_abs),
                "uploaded_at": existing["uploaded_at"],
                "deduplicated": True,
            }

        shard_dir.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(dir=shard_dir, delete=False) as tf:
                tmp_path = Path(tf.name)
                tf.write(raw_bytes)
                tf.flush()
            _chmod_0600(tmp_path)
            os.replace(tmp_path, abs_path)
            _chmod_0600(abs_path)
            wrote_file = True
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

        uploaded_at = _utc_now_iso()
        cur = con.execute(
            """
            INSERT INTO source_documents(sha256, filename, mime_type, byte_size, rel_path, uploaded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sha, orig_name, mime_clean, len(raw_bytes), rel_path, uploaded_at),
        )
        doc_id = cur.lastrowid
        con.execute("COMMIT")
        in_tx = False
        return {
            "id": doc_id,
            "sha256": sha,
            "filename": orig_name,
            "mime_type": mime_clean,
            "byte_size": len(raw_bytes),
            "rel_path": rel_path,
            "abs_path": str(abs_path),
            "uploaded_at": uploaded_at,
            "deduplicated": False,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        if wrote_file and abs_path.exists():
            try:
                abs_path.unlink()
            except OSError:
                pass
        raise
    finally:
        con.close()


def list_workspace_accounts(
    slug: str,
    *,
    acct_type: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """List the client workspace's Chart of Accounts with Schedule C tax-line metadata."""
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        has_tax_map = (
            con.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'account_tax_map'"
            ).fetchone()
            is not None
        )
        where_sql = ""
        params: List[Any] = []
        if acct_type:
            where_sql = "WHERE UPPER(a.acct_type) = ?"
            params.append(acct_type.strip().upper())

        if has_tax_map:
            rows = con.execute(
                f"""
                SELECT a.code, a.name, a.acct_type, a.normal_side,
                       COALESCE(tm.tax_line, '') AS tax_line,
                       COALESCE(tm.report_section, '') AS report_section,
                       COALESCE(tm.deductibility_bps, 0) AS deductibility_bps,
                       COALESCE(tm.track_1099, 0) AS track_1099
                FROM accounts a
                LEFT JOIN account_tax_map tm ON tm.account_code = a.code
                {where_sql}
                ORDER BY a.code ASC
                """,
                params,
            ).fetchall()
            return [
                {
                    "code": r["code"],
                    "name": r["name"],
                    "acct_type": r["acct_type"],
                    "normal_side": r["normal_side"],
                    "tax_line": r["tax_line"],
                    "report_section": r["report_section"],
                    "deductibility_bps": int(r["deductibility_bps"]),
                    "track_1099": bool(r["track_1099"]),
                }
                for r in rows
            ]

        rows = con.execute(
            f"""
            SELECT a.code, a.name, a.acct_type, a.normal_side
            FROM accounts a
            {where_sql}
            ORDER BY a.code ASC
            """,
            params,
        ).fetchall()
        return [
            {
                "code": r["code"],
                "name": r["name"],
                "acct_type": r["acct_type"],
                "normal_side": r["normal_side"],
            }
            for r in rows
        ]
    finally:
        con.close()


def get_tax_profile(
    slug: str,
    *,
    tax_year: Optional[int] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read `tax_profile` and federal `est_tax_payments` for a workspace (strictly read-only)."""
    con = open_workspace_ledger_ro(slug, data_dir=data_dir)
    try:
        if not has_smb_schema(con):
            return {"configured": False, "tax_profile": None, "est_tax_payments": []}
        if tax_year is not None:
            yr = int(tax_year)
            prow = con.execute("SELECT * FROM tax_profile WHERE tax_year = ?", (yr,)).fetchone()
        else:
            prow = con.execute("SELECT * FROM tax_profile ORDER BY tax_year DESC LIMIT 1").fetchone()
            yr = int(prow["tax_year"]) if prow is not None else 2026
        payments = [
            dict(r)
            for r in con.execute(
                """
                SELECT id, tax_year, quarter, paid_date, amount_cents, jurisdiction, reference, created_at
                FROM est_tax_payments
                WHERE tax_year = ?
                ORDER BY quarter ASC, paid_date ASC, id ASC
                """,
                (yr,),
            ).fetchall()
        ]
        if prow is None:
            return {"configured": False, "tax_year": yr, "tax_profile": None, "est_tax_payments": payments}
        pdict = dict(prow)
        pdict["is_sstb"] = None if pdict.get("is_sstb") is None else bool(pdict["is_sstb"])
        return {"configured": True, "tax_year": yr, "tax_profile": pdict, "est_tax_payments": payments}
    finally:
        con.close()


_UNSET = object()


def upsert_tax_profile(
    slug: str,
    *,
    tax_year: int = 2026,
    filing_status: Optional[str] = None,
    prior_year_tax_cents: Optional[int] = None,
    prior_year_agi_cents: Optional[int] = None,
    w2_wages_cents: Optional[int] = None,
    is_sstb: Any = _UNSET,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create or update a client's `tax_profile` row (supports `is_sstb=None` for unknown SSTB)."""
    if isinstance(tax_year, bool) or not isinstance(tax_year, int) or not (2000 <= tax_year <= 2100):
        raise ValueError(f"Invalid tax_year: {tax_year!r}")

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        tpl_row = con.execute("SELECT value FROM ext_meta WHERE key = 'template'").fetchone()
        canon_tpl = canonical_template_name(tpl_row[0] if tpl_row and tpl_row[0] else "schedule-c-cash")
        default_entity = get_entity_type_for_template(canon_tpl)
        existing = con.execute("SELECT * FROM tax_profile WHERE tax_year = ?", (tax_year,)).fetchone()
        cur_dict = dict(existing) if existing is not None else {}

        eff_status = (
            str(filing_status).strip().lower()
            if filing_status is not None
            else str(cur_dict.get("filing_status") or "single").strip().lower()
        )
        if eff_status not in VALID_FILING_STATUSES:
            raise ValueError(
                f"Invalid filing_status {filing_status!r}. Choose from: {sorted(VALID_FILING_STATUSES)}"
            )

        def _chk_nonneg_int(val: Optional[int], default_val: int, fname: str) -> int:
            if val is None:
                return int(default_val)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{fname} must be a non-negative integer (cents).")
            return val

        eff_py_tax = _chk_nonneg_int(
            prior_year_tax_cents, int(cur_dict.get("prior_year_tax_cents") or 0), "prior_year_tax_cents"
        )
        eff_py_agi = _chk_nonneg_int(
            prior_year_agi_cents, int(cur_dict.get("prior_year_agi_cents") or 0), "prior_year_agi_cents"
        )
        eff_w2 = _chk_nonneg_int(
            w2_wages_cents, int(cur_dict.get("w2_wages_cents") or 0), "w2_wages_cents"
        )

        if is_sstb is _UNSET:
            eff_sstb_db: Optional[int] = cur_dict.get("is_sstb", 0) if existing is not None else 0
        elif is_sstb is None:
            eff_sstb_db = None
        elif isinstance(is_sstb, bool):
            eff_sstb_db = 1 if is_sstb else 0
        else:
            raise ValueError("is_sstb must be True, False, or None.")

        eff_entity = str(cur_dict.get("entity_type") or default_entity)
        eff_basis = str(cur_dict.get("accounting_basis") or "cash")
        now = _utc_now_iso()

        con.execute(
            """
            INSERT OR REPLACE INTO tax_profile(
                tax_year, entity_type, filing_status, accounting_basis,
                prior_year_tax_cents, prior_year_agi_cents, w2_wages_cents,
                is_sstb, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tax_year,
                eff_entity,
                eff_status,
                eff_basis,
                eff_py_tax,
                eff_py_agi,
                eff_w2,
                eff_sstb_db,
                now,
            ),
        )
        con.execute("COMMIT")
        in_tx = False
        return {
            "slug": validate_workspace_slug(slug),
            "tax_year": tax_year,
            "entity_type": eff_entity,
            "filing_status": eff_status,
            "accounting_basis": eff_basis,
            "prior_year_tax_cents": eff_py_tax,
            "prior_year_agi_cents": eff_py_agi,
            "w2_wages_cents": eff_w2,
            "is_sstb": None if eff_sstb_db is None else bool(eff_sstb_db),
            "updated_at": now,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()


def add_est_tax_payment(
    slug: str,
    *,
    tax_year: int,
    quarter: int,
    paid_date: str,
    amount_cents: int,
    jurisdiction: str = "federal",
    reference: str = "",
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record a quarterly Form 1040-ES / state estimated tax payment in `est_tax_payments`."""
    from .ledger import validate_iso_date

    if isinstance(tax_year, bool) or not isinstance(tax_year, int) or not (2000 <= tax_year <= 2100):
        raise ValueError(f"Invalid tax_year: {tax_year!r}")
    if isinstance(quarter, bool) or not isinstance(quarter, int) or quarter not in (1, 2, 3, 4):
        raise ValueError("quarter must be 1, 2, 3, or 4.")
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) or amount_cents <= 0:
        raise ValueError("amount_cents must be a positive integer (cents).")
    pdate = validate_iso_date(paid_date, "paid_date")
    jur = str(jurisdiction or "federal").strip().lower() or "federal"
    ref = str(reference or "").strip()
    now = _utc_now_iso()

    con = open_workspace_ledger(slug, data_dir=data_dir)
    in_tx = False
    try:
        con.execute("BEGIN IMMEDIATE")
        in_tx = True
        ensure_smb_schema(con)
        cur = con.execute(
            """
            INSERT INTO est_tax_payments(
                tax_year, quarter, paid_date, amount_cents, jurisdiction, reference, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tax_year, quarter, pdate, amount_cents, jur, ref, now),
        )
        pid = int(cur.lastrowid)
        con.execute("COMMIT")
        in_tx = False
        return {
            "id": pid,
            "slug": validate_workspace_slug(slug),
            "tax_year": tax_year,
            "quarter": quarter,
            "paid_date": pdate,
            "amount_cents": amount_cents,
            "jurisdiction": jur,
            "reference": ref,
            "created_at": now,
        }
    except Exception:
        _safe_rollback(con, in_tx)
        raise
    finally:
        con.close()
