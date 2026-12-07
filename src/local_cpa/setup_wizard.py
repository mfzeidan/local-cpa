"""
LocalCPA Setup Wizard & Environment Doctor (`localcpa doctor`, `localcpa setup`).
Makes connecting LocalCPA to local-only agents (omp, Ollama, llama.cpp) a 1-command
experience while enforcing an explicit IRC § 7216 cloud-egress acknowledgement gate
before wiring cloud-backed MCP clients (Claude Desktop, Cursor).
"""
from __future__ import annotations

import json
import platform
import secrets
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import __version__, get_data_dir, get_default_ledger_path, get_default_rag_db_path
from .ledger import init_ledger, verify_chain
from .net_guard import pinned_urlopen
from .rag import rag_stats

CLOUD_MCP_CLIENTS = frozenset({"claude", "cursor", "grok", "codex"})


class CloudEgressPermissionError(PermissionError, ValueError):
    """Raised when a cloud-backed MCP client is configured without IRC § 7216 acknowledgement."""


def _cloud_egress_warning(client: str) -> str:
    c_norm = client.lower().strip()
    label_map = {
        "claude": "Claude Desktop",
        "cursor": "Cursor",
        "grok": "Grok Bot / Grok CLI",
        "codex": "OpenAI Codex / Claude Code",
    }
    label = label_map.get(c_norm, client)
    base = (
        f"IRC § 7216 / Treas. Reg. § 301.7216-1(b)(5) Cloud Egress Warning: "
        f"{label} transmits MCP tool inputs and outputs (including client ledger data / Tax Return Information [TRI]) "
        f"to third-party cloud servers, which constitutes a third-party disclosure under IRC § 7216 and may require "
        f"standalone written taxpayer consent (Rev. Proc. 2013-14). For zero cloud egress, use `localcpa web` "
        f"with local Ollama/llama.cpp on 127.0.0.1 or a local-only client (`omp`)."
    )
    if c_norm == "grok":
        return (
            f"{base} Business owners closing their own books may proceed directly; paid tax preparers handling "
            f"client TRI should obtain written taxpayer consent before connecting {label}."
        )
    return f"{base} To proceed anyway with {label}, pass `--acknowledge-cloud-egress` (`acknowledge_cloud_egress=True`)."


def _probe_json(url: str, timeout: float = 1.5) -> Tuple[bool, Optional[Dict[str, Any]]]:
    try:
        with pinned_urlopen(url, allow_private_lan=False, timeout=timeout) as r:
            if not (200 <= r.status < 300):
                return False, None
            raw = r.read(262_144)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return True, parsed if isinstance(parsed, dict) else None
            except Exception:
                return True, None
    except Exception:
        return False, None


def _probe_http(url: str, timeout: float = 1.5) -> bool:
    ok, _ = _probe_json(url, timeout=timeout)
    return ok


def _extract_models_from_payload(payload: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(payload, dict):
        return []
    models: List[str] = []
    seen: set[str] = set()

    # Ollama `/api/tags` format: {"models": [{"name": "qwen3:8b", ...}]}
    ollama_models = payload.get("models")
    if isinstance(ollama_models, list):
        for item in ollama_models:
            if not isinstance(item, dict):
                continue
            mname = str(item.get("name") or item.get("model") or "").strip()
            if mname and mname not in seen:
                seen.add(mname)
                models.append(mname)

    # OpenAI `/v1/models` format: {"data": [{"id": "qwen3:8b", ...}]}
    openai_models = payload.get("data")
    if isinstance(openai_models, list):
        for item in openai_models:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                models.append(mid)

    return models


def detect_local_llm_endpoints(
    candidates: Optional[Sequence[Dict[str, Optional[str]]]] = None,
    timeout: float = 1.5,
) -> List[Dict[str, Any]]:
    """
    Probe standard localhost OpenAI-compatible & Ollama ports (strictly loopback 127.0.0.1).
    Returns online endpoints including `name`, `base_url`, `status`, and parsed `models: List[str]`.
    """
    probe_list: Sequence[Dict[str, Optional[str]]] = (
        candidates
        if candidates is not None
        else (
            {
                "name": "llama.cpp (18080)",
                "base_url": "http://127.0.0.1:18080/v1",
                "health_url": "http://127.0.0.1:18080/health",
                "models_url": "http://127.0.0.1:18080/v1/models",
            },
            {
                "name": "llama.cpp (8080)",
                "base_url": "http://127.0.0.1:8080/v1",
                "health_url": "http://127.0.0.1:8080/health",
                "models_url": "http://127.0.0.1:8080/v1/models",
            },
            {
                "name": "Ollama (11434)",
                "base_url": "http://127.0.0.1:11434/v1",
                "health_url": "http://127.0.0.1:11434/api/tags",
                "models_url": None,
            },
            {
                "name": "LM Studio (1234)",
                "base_url": "http://127.0.0.1:1234/v1",
                "health_url": "http://127.0.0.1:1234/v1/models",
                "models_url": None,
            },
        )
    )
    found: List[Dict[str, Any]] = []
    for c in probe_list:
        health_url = c.get("health_url") or ""
        if not health_url:
            continue
        ok, payload = _probe_json(health_url, timeout=timeout)
        if not ok:
            continue
        models = _extract_models_from_payload(payload)
        models_url = c.get("models_url")
        if not models and models_url:
            m_ok, m_payload = _probe_json(models_url, timeout=timeout)
            if m_ok:
                models = _extract_models_from_payload(m_payload)
        found.append(
            {
                "name": str(c.get("name") or ""),
                "base_url": str(c.get("base_url") or ""),
                "status": "online",
                "models": models,
            }
        )
    return found


def resolve_mcp_command() -> Dict[str, Any]:
    """Return the most reliable command/args to launch localcpa-mcp."""
    exe = shutil.which("localcpa-mcp") or shutil.which("local-cpa-mcp")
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


def configure_mcp_client(
    client: str,
    dry_run: bool = False,
    *,
    acknowledge_cloud_egress: bool = False,
    bearer_token: Optional[str] = None,
    port: int = 8743,
) -> Dict[str, Any]:
    """
    Safely merge local-cpa into an MCP client's config JSON (creating a .bak backup first).

    Cloud-backed MCP clients (`claude`, `cursor`) transmit MCP tool outputs to third-party
    cloud servers, triggering IRC § 7216 / Treas. Reg. § 301.7216-1(b)(5) TRI disclosure
    rules. `dry_run=True` previews the config with an `irc_7216_warning`, while real config
    writes (`dry_run=False`) require explicit `acknowledge_cloud_egress=True`.
    """
    entry = resolve_mcp_command()
    c_norm = client.lower().strip()
    if c_norm == "print":
        return {
            "snippet": {"mcpServers": {"local-cpa": entry}},
            "privacy_notice": (
                "IRC § 7216 Notice: Pasting this MCP snippet into a cloud-backed client "
                "(e.g. Claude Desktop or Cursor) sends MCP tool outputs to third-party cloud "
                "servers (Treas. Reg. § 301.7216-1(b)(5)). For zero cloud egress on live client "
                "Tax Return Information (TRI), use `localcpa web` with local Ollama/llama.cpp "
                "or a local-only client such as `omp`."
            ),
        }
    is_cloud = c_norm in CLOUD_MCP_CLIENTS
    warning = _cloud_egress_warning(c_norm) if is_cloud else None
    if is_cloud and not dry_run and not acknowledge_cloud_egress:
        raise CloudEgressPermissionError(warning)

    if c_norm == "grok":
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            raise ValueError(f"Invalid MCP HTTP port: {port!r}. Must be an integer between 1 and 65535.")
        token = (bearer_token or "").strip() or secrets.token_hex(32)
        mcp_url = f"http://127.0.0.1:{port}/mcp"
        return {
            "client": "grok",
            "mode": "cli_instructions",
            "written": False,
            "dry_run": dry_run,
            "transport": "http",
            "url": mcp_url,
            "port": port,
            "bearer_token": token,
            "token_env_var": "LOCAL_CPA_MCP_TOKEN",
            "server_command": f"LOCAL_CPA_MCP_TOKEN={token} local-cpa mcp --transport http --port {port} --profile smb-agent",
            "register_command": f'grok mcp add --transport http --header "Authorization: Bearer {token}" local-cpa {mcp_url}',
            "irc_7216_warning": warning,
            "cloud_egress_acknowledged": bool(acknowledge_cloud_egress),
            "privacy_notice": (
                "Business owners closing their own books can connect Grok Bot directly. "
                "Paid tax preparers handling client TRI should note IRC § 7216 / Rev. Proc. 2013-14 consent rules."
            ),
        }
    if c_norm == "codex":
        agent_entry = {
            **entry,
            "args": [*entry.get("args", []), "--profile", "smb-agent"],
        }
        return {
            "client": "codex",
            "snippet": {"mcpServers": {"local-cpa-agent": agent_entry}},
            "dry_run": dry_run,
            "irc_7216_warning": warning,
            "cloud_egress_acknowledged": bool(acknowledge_cloud_egress),
            "privacy_notice": (
                "Business owners closing their own books can connect Codex / Claude Code directly. "
                "Paid tax preparers handling client TRI should note IRC § 7216 / Rev. Proc. 2013-14 consent rules."
            ),
        }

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
    if warning is not None:
        result["irc_7216_warning"] = warning
        result["cloud_egress_acknowledged"] = bool(acknowledge_cloud_egress)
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
            "Launch the offline IRC § 7216-safe browser workbench: localcpa web",
            "Connect a local-only MCP agent (omp) or local Ollama/llama.cpp server on 127.0.0.1: localcpa setup --client omp",
            "Download public-domain US Gov standards (IRS Schedule C / 1099 / Pub 463, 2 CFR 200, SEC SABs): localcpa rag fetch-public --html-only",
        ],
    }


def quick_init_workspace(template: str = "gasb-municipal", ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    lp = ledger_path or get_default_ledger_path()
    return init_ledger(lp, template=template)
