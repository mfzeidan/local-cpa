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

### 0. One-Command Token & Setup Helper
Generate a fresh 256-bit Bearer token and print the exact copy-pasteable startup and registration commands (no files written):
```bash
local-cpa setup --client grok
```
This outputs JSON with `bearer_token`, `url` (`http://127.0.0.1:8743/mcp`), `server_command`, `register_command`, and an `irc_7216_warning`.

### 1. Start LocalCPA Streamable HTTP MCP (strictly on `127.0.0.1`)
```bash
# Safe Draft Mode (using the token from `local-cpa setup --client grok`, or omit LOCAL_CPA_MCP_TOKEN to auto-generate one on startup):
LOCAL_CPA_MCP_TOKEN=<token> local-cpa mcp --transport http --port 8743 --profile smb-agent

# Full Close Mode (enables human-confirmed GL posting, final $0.00 recon, and period locks):
LOCAL_CPA_MCP_TOKEN=<token> local-cpa mcp --transport http --port 8743 --profile smb-agent --allow-direct-post
```

> **Security defaults:**
> - Auto-generates and requires an `Authorization: Bearer <token>` header by default even on `127.0.0.1` (override with `--bearer-token` / `LOCAL_CPA_MCP_TOKEN`).
> - Refuses to bind to non-loopback addresses unless `--allow-lan` **and** a Bearer token are both provided.
> - Validates `Host`, `Content-Type: application/json`, and `Content-Length`, and rejects cross-site or cross-port browser `Origin` headers (`403`).
> - Confines file-path imports strictly to `--inbox-dir <path>` (CSV, JSON, and digital bank PDFs) or accepts direct JSON transaction arrays / CSV text / base64 receipts with zero host filesystem access.
> - Serves the agent playbook directly as MCP Prompt `smb_zero_screen_close_prompt` and MCP Resource `localcpa://skills/zero-screen-close`.

### 2. Register with Grok Build CLI / Grok Bot
```bash
grok mcp add --transport http --header "Authorization: Bearer <token>" local-cpa http://127.0.0.1:8743/mcp
grok mcp list-tools local-cpa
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

## Quickstart 4: Schedule E Rental — CSV to Binder in 5 Commands

Go from a rental checking CSV to a Schedule E Part I lead sheet and verifiable `.zip` CPA binder in 5 commands:

```bash
# 1. Create a Schedule E rental workspace (seeds 1010 Checking, 4010 Rents Received, 6140 Repairs, etc.)
local-cpa smb init-client --slug oak-rental --name "Oak St Rental LLC" --tax-year 2026 --template schedule-e-rental

# 2. Register the rental operating bank account
local-cpa smb add-account --slug oak-rental --code 1010 --name "Rental Operating Checking" --kind checking --opening 5000.00

# 3. Import bank CSV with exact-cent opening + Σ == closing statement tie-out
local-cpa smb import-csv --slug oak-rental --account-id 1 rental-2026.csv --opening 5000.00 --closing 21450.00

# 4. Approve staged transactions (e.g. 4010 Rents Received, 6140 Repairs) and post to the hash-chained GL
local-cpa smb approve --slug oak-rental --txn-ids 1 --account 4010 && local-cpa smb approve --slug oak-rental --txn-ids 2 --account 6140 && local-cpa smb post-ready --slug oak-rental

# 5. Generate the Schedule E Lead Sheet and build the year-end CPA workpaper binder (.zip)
local-cpa smb lead-sheet --slug oak-rental --tax-year 2026 && local-cpa smb packet --slug oak-rental --tax-year 2026
```
*(Tip: Run `local-cpa smb reconcile --slug oak-rental --account-id 1 --start-date 2026-01-01 --end-date 2026-12-31 --opening 5000.00 --closing 21450.00 --finalize` before passing `--require-ready` to `smb packet` to enforce a `$0.00` reconciled close.)*

---

## Privacy & `IRC § 7216` Note

- **Business owner closing your own books:** You can connect Grok Bot, Claude, Codex, or a local model depending on your own privacy preference.
- **CPA firms / paid tax preparers handling client data:** Sending identifiable client Tax Return Information to any cloud agent (including cloud Grok Bot or Claude) triggers standalone written taxpayer consent under `IRC § 7216` / `Rev. Proc. 2013-14`. For zero-consent compliance, run LocalCPA with a **100% local model on `127.0.0.1`** (Ollama / `llama.cpp`, e.g., `Qwen4-35B-A3B` or `Qwen3-8B`).
