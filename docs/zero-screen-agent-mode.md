# Zero-Screen Agent Mode (Grok Bot, Claude Code, Codex, OpenWorker & Headless MCP)

LocalCPA ships with **two complementary interfaces** backed by the exact same deterministic double-entry SQLite ledger (`SCHEMA_VERSION = "2"`):

1. **CPA Web Workbench (`localcpa web`):** Browser UI on `http://127.0.0.1:8742` for CPA firms doing keyboard-driven review, multi-client firm oversight, and two-step sign-off.
2. **Zero-Screen Agent Mode (`localcpa mcp --profile smb-agent`):** Headless **MCP (stdio + Streamable HTTP)** and **JSON CLI** for AI-native founders and technical teams who don't want accounting screens — they want their agent (Grok Bot, Claude Code, Codex, OpenWorker, or a local Ollama agent) to pull bank/payment feeds, attach email receipts, resolve the handful of edge cases in chat, reconcile to `$0.00`, and hand a verifiable `.zip` binder to their CPA.

---

## Architecture: Agent Orchestration + Deterministic Guardrails

```
  [ Your Agent: Grok Bot / Claude Code / Codex / Local Ollama ]
     │  1) Pulls bank/Stripe feeds (Plaid/Teller/Mercury/CSV)
     │  2) Pulls receipts from email/inbox
     │  3) Pings you in chat only for exceptions
     ▼
  [ LocalCPA MCP (stdio or Streamable HTTP on 127.0.0.1) ]
     │  • Read & Draft tools enabled by default
     │  • Irreversible GL posting & period locks blocked unless --allow-direct-post
     │  • Exact integer-cent / Decimal math only (floats rejected)
     │  • Unbypassable guardrails: $0.00 tie-outs, auto-approve blocklist,
     │    two-step sign-off, append-only SHA-256 hash-chained SQLite vaults
     ▼
  [ Signed CPA Workpaper Binder (.zip + MANIFEST.json + Beancount + Receipts) ]
     → Hand directly to your CPA for tax prep (Drake / Lacerte / ProConnect / UltraTax)
```

---

## Quickstart 1: Grok Bot / Grok Build CLI (Streamable HTTP MCP)

Grok Bot and Grok Build CLI connect natively to **Streamable HTTP MCP** servers (`POST /mcp`).

### 1. Start LocalCPA Streamable HTTP MCP (strictly on `127.0.0.1`)
```bash
# Safe Draft Mode (auto-generates a 256-bit Bearer token; agent can ingest feeds, attach receipts, triage drafts & preview recon — CANNOT post staged txns or finalize close):
localcpa mcp --transport http --port 8743 --profile smb-agent

# Full Close Mode (enables human-confirmed GL posting, final $0.00 recon, and period locks):
localcpa mcp --transport http --port 8743 --profile smb-agent --allow-direct-post
```

> **Security defaults:**
> - Auto-generates and requires an `Authorization: Bearer <token>` header by default even on `127.0.0.1` (override with `--bearer-token` / `LOCAL_CPA_MCP_TOKEN`).
> - Refuses to bind to non-loopback addresses unless `--allow-lan` **and** a Bearer token are both provided.
> - Validates `Host`, `Content-Type: application/json`, and `Content-Length`, and rejects cross-site or cross-port browser `Origin` headers (`403`).
> - Confines file-path imports strictly to `--inbox-dir <path>` (CSV, JSON, and digital bank PDFs) or accepts direct JSON transaction arrays / CSV text / base64 receipts with zero host filesystem access.
> - Serves the agent playbook directly as MCP Prompt `smb_zero_screen_close_prompt` and MCP Resource `localcpa://skills/zero-screen-close`.

### 2. Register with Grok Build CLI / Grok Bot
```bash
grok mcp add --transport http --header "Authorization: Bearer <token>" localcpa http://127.0.0.1:8743/mcp
grok mcp list-tools localcpa
```
Or in `~/.grok/config.toml`:
```toml
[mcp_servers.localcpa]
url = "http://127.0.0.1:8743/mcp"
# Add Authorization: Bearer <token> header matching the startup token
```

### 3. Prompt Your Bot
> *"Check `smb_workspace_status` for my business, ingest this month's Mercury/Stripe feed via `smb_import_feed`, attach matching PDF receipts from my inbox via `smb_attach_receipt`, ping me with just the flagged exceptions from `smb_review_queue`, and once I approve them reconcile to `$0.00` and build the CPA `.zip` binder."*

---

## Quickstart 2: Claude Code / Cursor / Codex / OpenWorker (stdio MCP)

```json
{
  "mcpServers": {
    "localcpa-agent": {
      "command": "localcpa",
      "args": ["mcp", "--profile", "smb-agent"]
    }
  }
}
```
- Use `--enable-smb` instead of `--profile smb-agent` if you want **all 38 core GAAP/GASB/Tax/Ledger tools + the 22 SMB Agent tools** in a single server.
- Default `localcpa mcp` (with no flags) stays unchanged at the original **38 deterministic tools** for full backward compatibility.

---

## Quickstart 3: Pure Headless CLI (Bash Agents / Cron / Scripts)

Every step also works over pure JSON CLI with zero MCP setup:

```bash
# 1. Seed sample client or create your own
localcpa smb seed-demo
localcpa smb status --slug apex-plumbing-demo

# 2. Import structured JSON feed (from Plaid/Mercury/Stripe script) or CSV
localcpa smb import-json --slug my-biz --account-id 1 feed.json --opening 25000.00 --closing 31420.50

# 3. Attach & exact-cent match receipts
localcpa smb attach-receipt --slug my-biz receipt.pdf --amount 185.00 --date 2026-11-15 --vendor "Acme"
localcpa smb match-receipts --slug my-biz

# 4. Inspect exceptions, post after approval, reconcile & export CPA binder
localcpa smb review-queue --slug my-biz --status needs_review --compact
localcpa smb pnl --slug my-biz --start 2026-01-01 --end 2026-12-31
localcpa smb balance-sheet --slug my-biz --as-of 2026-12-31
localcpa smb packet --slug my-biz --tax-year 2026 --require-ready
```

---

## Privacy & `IRC § 7216` Note

- **Business owner closing your own books:** You can connect Grok Bot, Claude, Codex, or a local model depending on your own privacy preference.
- **CPA firms / paid tax preparers handling client data:** Sending identifiable client Tax Return Information to any cloud agent (including cloud Grok Bot or Claude) triggers standalone written taxpayer consent under `IRC § 7216` / `Rev. Proc. 2013-14`. For zero-consent compliance, run LocalCPA with a **100% local model on `127.0.0.1`** (Ollama / `llama.cpp`, e.g., `Qwen4-35B-A3B` or `Qwen3-8B`).
