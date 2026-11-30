"""LocalCPA: 100% local deterministic accounting, US GAAP, GASB, Single Audit, and Tax workbench."""
from __future__ import annotations

import os
from pathlib import Path

__version__ = "0.4.0"


def get_data_dir() -> Path:
    """Return the local LocalCPA data directory (override via LOCAL_CPA_HOME)."""
    raw = os.environ.get("LOCAL_CPA_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local-cpa"


def get_books_dir() -> Path:
    """Return the root directory containing per-client workspace folders."""
    return get_data_dir() / "books"


def get_firm_db_path() -> Path:
    """Return the firm-wide shared SQLite database path (workspaces registry & shared rules)."""
    return get_data_dir() / "firm" / "firm.sqlite"


def get_default_ledger_path() -> Path:
    return get_data_dir() / "ledger.sqlite"


def get_default_rag_db_path() -> Path:
    return get_data_dir() / "rag_index.sqlite"
