---
name: bank-reconciliation
description: Exact-cent ($0.00 variance) bank and credit-card CSV/PDF statement intake, PDF page/row provenance tie-out isolation, within-batch repeat vs. cross-batch duplicate separation, ±4-day transfer/card-payment pairing, AU-C 500 bank-to-book reconciliation, and zero-plug reconciliation finalization via LocalCPA MCP/CLI.
---

# Bank Reconciliation Skill (`$0.00` Zero-Plug Tie-Out)

> **Note:** `LocalCPA` (`localcpa`) is open-source Python software (Apache-2.0, zero third-party core dependencies) — **not** a CPA firm or tax advisor.

Use this skill whenever the user needs to tie out bank or credit-card CSV/PDF statements to exact cents (`$0.00` variance), isolate statement parsing discrepancies, untangle duplicate charges or inter-account transfers, or perform AU-C 500 bank-to-book reconciliations.

## Non-Negotiable Guardrails

1. **`IRC § 7216` Privacy Boundary:**
   - **Business owner reconciling your own accounts:** LocalCPA runs locally on `127.0.0.1` with `0600` per-client SQLite vaults. Use a local LLM (Ollama / `llama.cpp`) to avoid uploading raw bank statements to cloud models.
   - **Paid tax preparer / CPA firm handling client statements:** Under `Treas. Reg. § 301.7216-1(b)(5)`, sending identifiable client Tax Return Information to a cloud LLM requires standalone written taxpayer consent (`Rev. Proc. 2013-14`). Use local `127.0.0.1` models for zero-consent compliance.
2. **Zero Mental Math:** Never sum statement rows, compute closing balances, or check bank-to-book differences in prose. Always call LocalCPA exact `Decimal` / integer-cent tools.
3. **Draft-Only Default & Human Approval:**
   - `smb_post_ready` and `smb_finalize_reconciliation` are Tier C tools blocked unless MCP is launched with `--allow-direct-post`.
   - Always show the exact `$0.00` preview (`smb_reconcile_preview`) and obtain explicit human sign-off before posting or finalizing.
4. **Never Plug a Variance:** LocalCPA refuses to finalize any reconciliation unless `variance_cents == 0`, `unposted_txn_count == 0`, and `chain_valid == true`.

---

## Reconciliation Workflows

### Path A — Stateless Bank CSV Tie-Out & AU-C 500 Bank-to-Book (`--profile core` or `full`)
1. **Audit a raw bank/card CSV statement:**
   - MCP: `audit_bank_csv(csv_text=..., opening_balance=..., closing_balance=..., large_round_threshold=1000)`
   - CLI: `localcpa audit bank-csv statement.csv --opening 10000.00 --closing 12500.00 --preset auto`
   - Verifies exact `Decimal` `opening + deposits - withdrawals == closing`, flags parse errors, blank amounts, round-dollar anomalies, and separates same-day repeats from cross-batch duplicates.
2. **Run AU-C 500 Bank-to-Book True-Cash Tie-Out:**
   - MCP: `calc_bank_recon(bank_bal=..., book_bal=..., dit=..., osc=..., bank_fee=..., unrecorded_deposit=..., chk_bank=..., chk_book=...)`
   - CLI: `localcpa calc run calc_bank_recon --json '{"bank_bal": 15000, "book_bal": 14650, "dit": 1200, "osc": 1600, "bank_fee": 50}'`
   - Outputs `adjusted_bank_balance`, `adjusted_book_balance`, `reconciled`, `difference`, and balanced book adjusting JE.

### Path B — Stateful Workspace Intake, Deduplication, Pairing & Zero-Plug Close (`--profile smb-agent` or `full`)
1. **Import CSV, JSON feed, or Digital PDF statement:**
   - MCP: `smb_import_feed(slug=..., bank_account_id=..., csv_text=...|transactions=[...]|file_path=..., opening_balance_cents=..., closing_balance_cents=..., period_start=..., period_end=..., csv_preset="auto", run_transfer_pairing=true)`
     *(Passing a `.pdf` via `file_path` inside `--inbox-dir` routes to `import_bank_pdf`; requires optional `pip install 'localcpa[pdf-intake]'`.)*
   - CLI:
     ```bash
     localcpa smb import-csv --slug <slug> --account-id <id> statement.csv --opening 104164.50 --closing 108459.00
     localcpa smb import-pdf --slug <slug> --account-id <id> statement.pdf
     ```
2. **Verify Exact-Cent Tie-Out & Continuity:**
   - Checking/savings (`ASSET`): `opening_cents + sum(signed_cents) == closing_cents`.
   - Credit cards (`LIABILITY`): `opening_cents - sum(signed_cents) == closing_cents`.
   - Confirm `variance_cents == 0` and `continuity_status` is `"continuous"` or `"first_statement"` (investigate `"date_gap"`, `"balance_mismatch"`, or `"date_overlap"` before continuing).
   - **PDF Error Isolation:** Digital PDF imports enforce account `last4` and entity-name header match guardrails, strip trailing running-balance columns cleanly, and tag every `bank_txns` row with `source_page` and `source_row_index`. If `variance_cents != 0`, inspect the exact `source_page`/`source_row_index` against the statement's running balance to locate any dropped or mis-signed line — never plug.
3. **Separate Repeats vs. Duplicates & Confirm Transfers (`±4d`):**
   - **Within-statement repeats** (`duplicate_ordinal > 1` / `within_batch_repeat`): legitimate same-day repeat charges kept non-blocking so the statement still ties to `$0.00`.
   - **Cross-batch duplicates** (`cross_batch_duplicate`): SHA-256 fingerprint matches against prior batches are excluded automatically (or manually via `smb_triage_transactions(..., action="exclude_duplicate", reason=...)`).
   - **Transfer & credit-card payment pairing:** Automatic transfer pairing (`run_transfer_pairing=true` on `smb_import_feed`) pairs equal-and-opposite cross-account legs within `±4` days; confirm via `smb_triage_transactions(..., action="transfer", bank_txn_id=..., paired_bank_txn_id=...)` so transfers hit `0%` tax impact through Transfers Clearing (`1099`).
4. **Preview, Draft, and Finalize to `$0.00`:**
   - Preview: `smb_reconcile_preview(slug=..., bank_account_id=..., period_start=..., period_end=..., opening_cents=..., closing_cents=...)`
   - Optional draft save: `smb_save_draft_reconciliation(...)`
   - Only after human sign-off (`--allow-direct-post`): `smb_post_ready(slug=...)` then `smb_finalize_reconciliation(...)` (binds the frozen recon to the verified SHA-256 ledger `head_hash`).
   - CLI equivalent: `localcpa smb reconcile --slug <slug> --account-id <id> --start-date YYYY-MM-DD --end-date YYYY-MM-DD --opening ... --closing ...` (add `--save-draft` to stage, or `--finalize` only after explicit approval — do not pass both flags together).

---

## Install & Run LocalCPA

```bash
# Install LocalCPA agent skills via skills.sh:
npx skills add mfzeidan/localcpa

# Or install the Claude Code plugin (70-tool stdio MCP server + skills):
/plugin install localcpa --marketplace mfzeidan/localcpa

# Run stdio MCP server directly:
uvx localcpa mcp --profile full        # Core + SMB reconciliation tools (70 tools)
uvx localcpa mcp --profile smb-agent   # Stateful SMB close tools only (25 tools)
```
