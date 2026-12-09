---
name: bookkeeping-close
description: End-to-end small-business monthly and year-end bookkeeping close without QuickBooks (local QuickBooks alternative via LocalCPA MCP/CLI). Imports bank/card/Stripe feeds, matches email receipts, resolves exceptions in chat, reconciles to $0.00, exports live-formula Excel (.xlsx), POSITIONS.md, QBO/IIF, and a SHA-256 CPA .zip binder, and runs year-over-year roll-forward.
---

# Bookkeeping Close Skill (Local QuickBooks Alternative)

> **Note:** `LocalCPA` (`localcpa`) is open-source Python software (Apache-2.0, zero third-party core dependencies) — **not** a CPA firm or tax advisor.

Use this skill when a business owner or bookkeeper wants to run a full monthly or year-end small-business close (Sole Prop / Schedule C, S-Corp `1120-S`, Partnership `1065`, or Rental `Schedule E`) locally with double-entry SQLite books and an immutable CPA workpaper binder.

## Non-Negotiable Guardrails

1. **`IRC § 7216` Privacy Boundary:**
   - **Business owner closing your own books:** LocalCPA stores per-client `0600` SQLite vaults locally on `127.0.0.1`. For zero cloud egress of bank statements, pair with a local LLM (Ollama / `llama.cpp`).
   - **Paid tax preparer / CPA firm handling client TRI:** Under `Treas. Reg. § 301.7216-1(b)(5)`, sending identifiable client Tax Return Information to any cloud LLM requires standalone written taxpayer consent (`Rev. Proc. 2013-14`). Use local `127.0.0.1` models for zero-consent compliance.
2. **Zero Mental Math:** Never sum transactions, compute P&L/Balance Sheet totals, or verify tie-outs in prose. Always delegate to LocalCPA MCP/CLI tools (exact integer cents / `Decimal`).
3. **Draft-Only Default (Human Approval for GL Writes):**
   - LocalCPA MCP blocks Tier C irreversible GL writes (`smb_post_ready`, `smb_signoff_review`, `smb_finalize_reconciliation`, `smb_lock_period`, `smb_set_policy`, `smb_roll_forward`) unless launched with `--allow-direct-post`.
   - Even with `--allow-direct-post`, **always summarize staged items and get explicit human approval** before posting, finalizing reconciliations, locking a period, or rolling forward.
4. **Zero-Plug Close:** Never force a variance plug. LocalCPA refuses to finalize reconciliations unless `variance_cents == 0` with zero unposted rows, and blocks auto-approve on payroll, loans, tax agencies, Stripe/Square/PayPal, Amazon/Costco/Walmart, and Venmo/Zelle/checks.

---

## 6-Step Monthly & Year-End Close Workflow

### 1. Inspect or Create Workspace
- Call `smb_list_workspaces`, then `smb_workspace_status(slug=...)` to inspect `close_readiness.blockers`, `close_readiness.next_steps`, and hash-chain validity.
- For a new business: `smb_create_workspace(slug=..., display_name=..., template="schedule-c-cash"|"s-corp-1120s"|"partnership-1065"|"schedule-e-rental", tax_year=2026)` (or `seed_demo=true` for the built-in sample) and `smb_add_bank_account(...)`.

### 2. Import Bank, Card & Stripe Feeds (`$0.00` Tie-Out)
- Call `smb_import_feed(slug=..., bank_account_id=..., transactions=[...]|csv_text=...|file_path=..., opening_balance_cents=..., closing_balance_cents=..., period_start=..., period_end=..., csv_preset="auto")`.
- Pass exact integer `signed_cents` or exact decimal strings — never floats. Confirm `variance_cents == 0` and `continuity_status` is `"continuous"` or `"first_statement"`.

### 3. Attach & Match Receipts
- Upload PDF/PNG/JPEG receipts via `smb_attach_receipt(slug=..., file_base64=..., filename=..., amount_cents=..., receipt_date=..., vendor_hint=..., auto_match=true, link_if_unique=true)` (or confined `--inbox-dir` `file_path`).
- Review candidate exact-cent `±7`-day matches with `smb_match_receipts(slug=...)`.

### 4. Triage Exceptions in Chat
- Call `smb_review_queue(slug=..., status_filter="needs_review", compact=true)`.
- Present open items grouped by payee in one concise message: `>$2,500` de minimis (`Treas. Reg. § 1.263(a)-1(f)`), Stripe/Square/PayPal `1099-K` fee splits, paired transfers/personal draws, and ambiguous retailers/P2P.
- Apply confirmed decisions with `smb_triage_transactions(slug=..., action="approve"|"owner_draw"|"transfer"|"split"|"ask_client"|"resolve_answer"|"exclude_duplicate", ...)`.

### 5. Reconcile to `$0.00` & Post (Human-Confirmed)
- Preview with `smb_reconcile_preview(slug=..., bank_account_id=..., period_start=..., period_end=..., opening_cents=..., closing_cents=...)` and optionally stage with `smb_save_draft_reconciliation(...)`.
- After explicit human sign-off (with `--allow-direct-post`): call `smb_post_ready(slug=...)`, `smb_finalize_reconciliation(...)`, and optionally `smb_lock_period(slug=..., event_type="hard_lock", lock_through_date="YYYY-MM-DD", reason=...)`.

### 6. Export CPA Binder, QBO/IIF & Roll Forward Next Year
- **MCP export:** `smb_export_packet(slug=..., tax_year=2026, format="zip", require_ready=true)` (or `format="xlsx"` for standalone live-formula Excel). The `.zip` binder includes `10_WORKPAPERS.xlsx` (7 live-formula tabs), `POSITIONS.md`, Tax Lead Sheet + M-1 bridge, P&L, Balance Sheet, ASC 230 Direct Cash Flow, Trial Balance, GL CSV, `1099-NEC`, `09_LEDGER.beancount`, receipts, and SHA-256 `MANIFEST.json`.
- **QuickBooks migration exports (CLI):**
  ```bash
  localcpa smb packet --slug <slug> --tax-year 2026 --require-ready --include-qb-export
  localcpa smb export-qb --slug <slug> --format qbo   # or --format iif
  ```
- **Year-over-year roll-forward** (after approval + `--allow-direct-post`): `smb_roll_forward(source_slug=..., target_tax_year=2027, require_closed=true)` or `localcpa smb roll-forward --slug <slug> --target-tax-year 2027 --require-closed`.

---

## Install & Run LocalCPA

```bash
# Install LocalCPA agent skills via skills.sh:
npx skills add mfzeidan/localcpa

# Or install the Claude Code plugin (70-tool stdio MCP server + skills):
/plugin install localcpa --marketplace mfzeidan/localcpa

# Run stdio MCP server directly (70 tools, or use --profile smb-agent for the 25 close tools):
uvx localcpa mcp --profile full
uvx localcpa mcp --profile smb-agent
```
