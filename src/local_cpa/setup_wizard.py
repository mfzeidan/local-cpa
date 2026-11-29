"""
LocalCPA Setup Wizard & Environment Doctor (`local-cpa doctor`, `local-cpa setup`).
Makes connecting LocalCPA to Claude Desktop, Cursor, omp, Ollama, or llama.cpp a 1-command experience.
"""
from __future__ import annotations

import json
import platform
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, get_data_dir, get_default_ledger_path, get_default_rag_db_path
from .ledger import init_ledger, verify_chain
from .rag import rag_stats


def _probe_http(url: str, timeout: float = 1.5) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def detect_local_llm_endpoints() -> List[Dict[str, Any]]:
    """Probe standard localhost OpenAI-compatible & Ollama ports (strictly loopback 127.0.0.1)."""
    candidates = [
        {"name": "llama.cpp (18080)", "base_url": "http://127.0.0.1:18080/v1", "health_url": "http://127.0.0.1:18080/health"},
        {"name": "llama.cpp (8080)", "base_url": "http://127.0.0.1:8080/v1", "health_url": "http://127.0.0.1:8080/health"},
        {"name": "Ollama (11434)", "base_url": "http://127.0.0.1:11434/v1", "health_url": "http://127.0.0.1:11434/api/tags"},
        {"name": "LM Studio (1234)", "base_url": "http://127.0.0.1:1234/v1", "health_url": "http://127.0.0.1:1234/v1/models"},
    ]
    found = []
    for c in candidates:
        if _probe_http(c["health_url"]):
            found.append({"name": c["name"], "base_url": c["base_url"], "status": "online"})
    return found


def resolve_mcp_command() -> Dict[str, Any]:
    """Return the most reliable command/args to launch local-cpa-mcp."""
    exe = shutil.which("local-cpa-mcp")
    if exe:
        return {"command": exe, "args": [], "env": {"LOCAL_CPA_HOME": str(get_data_dir())}}
    return {
        "command": sys.executable,
        "args": ["-m", "local_cpa.mcp_server"],
        "env": {"LOCAL_CPA_HOME": str(get_data_dir())},
    }


def client_config_path(client: str) -> Path:
    c = client.lower().strip()
    sys_name = platform.system()
    if c == "claude":
        if sys_name == "Darwin":
            return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if sys_name == "Windows":
            return Path.home() / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
        return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"
    if c == "cursor":
        return Path.home() / ".cursor" / "mcp.json"
    if c == "omp":
        return Path.home() / ".omp" / "agent" / "mcp.json"
    raise ValueError(f"Unsupported client '{client}'. Choose from: claude, cursor, omp")


def configure_mcp_client(client: str, dry_run: bool = False) -> Dict[str, Any]:
    """Safely merge local-cpa into an MCP client's config JSON (creating a .bak backup first)."""
    entry = resolve_mcp_command()
    if client.lower() == "print":
        return {"snippet": {"mcpServers": {"local-cpa": entry}}}

    cfg_path = client_config_path(client)
    existing: Dict[str, Any] = {}
    if cfg_path.is_file():
        existing = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(existing, dict):
        raise ValueError(f"Expected JSON object in {cfg_path}")
    existing.setdefault("mcpServers", {})
    existing["mcpServers"]["local-cpa"] = entry

    result: Dict[str, Any] = {
        "client": client,
        "config_path": str(cfg_path),
        "entry": entry,
        "dry_run": dry_run,
    }
    if not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if cfg_path.is_file():
            bak = cfg_path.with_suffix(cfg_path.suffix + ".bak")
            shutil.copy2(cfg_path, bak)
            result["backup_path"] = str(bak)
        cfg_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        result["written"] = True
    return result


def run_doctor(probe_llms: bool = True) -> Dict[str, Any]:
    """Inspect local LocalCPA installation health, ledger hash chain, RAG stats, and local LLM servers."""
    data_dir = get_data_dir()
    ledger_path = get_default_ledger_path()
    rag_path = get_default_rag_db_path()

    try:
        import pymupdf  # type: ignore  # noqa: F401
        pdf_ready = True
    except ImportError:
        pdf_ready = False

    ledger_info: Dict[str, Any] = {"path": str(ledger_path), "exists": ledger_path.is_file()}
    if ledger_path.is_file():
        ledger_info["chain"] = verify_chain(ledger_path)

    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "data_dir": str(data_dir),
        "pdf_support_installed": pdf_ready,
        "mcp_command": resolve_mcp_command(),
        "ledger": ledger_info,
        "rag": rag_stats(rag_path),
        "local_llms": detect_local_llm_endpoints() if probe_llms else [],
        "quick_tips": [
            "Launch the offline browser workbench: local-cpa web",
            "Auto-wire Claude Desktop: local-cpa setup --client claude",
            "Download public-domain US Gov standards (2 CFR 200, SEC SABs): local-cpa rag fetch-public --html-only",
        ],
    }


def quick_init_workspace(template: str = "gasb-municipal", ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    lp = ledger_path or get_default_ledger_path()
    return init_ledger(lp, template=template)
