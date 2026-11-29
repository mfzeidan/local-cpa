# LocalCPA Small Business CPA Product & Architecture Design (v0.3 → v0.5)

- **Status:** `v0.3` (`M1 → M6`) implemented and verified on `main`; `v0.4`–`v0.5` roadmap open.
- **Date:** 2026-11-29
- **Baseline:** `v0.2.0`, commit `e293810`
- **Basis:** full review of `README.md`, `pyproject.toml`, `src/local_cpa/` (`ledger.py`, `intake.py`, `web.py`, `mcp_server.py`, `calc.py`, `calc_extra.py`, `corpus.py`, `setup_wizard.py`, `cli.py`), `benchmarks/`, `tests/`, and the ecosystem/UX research notes.

**Bottom line:** build LocalCPA into the **open-source, `IRC § 7216`-safe write-up and tax planning workbench for Small Business CPAs** (solo practitioners and 2–10 person CPA/EA practices). Center `v0.3` on one loop: **client statements in → reconciled, tied-out, Schedule C–mapped workpapers out**, ready to key into Drake, Lacerte, ProConnect, or UltraTax. Ship a **3-tier hardware model** where deterministic tie-outs and a bundled open-source US Merchant & Guardrail Pack deliver 70–80% resolution instantaneously with **zero LLM**, a `4B–8B` local model handles unfamiliar vendor strings on a standard 16 GB laptop, and an optional office LAN box (`14B–27B` + Vision OCR) scales across staff. Extend Schema v2 via sidecar tables in one SQLite file per client business without breaking existing v1/v2 hash chains.

---

## 1. Target persona, `IRC § 7216` posture, and 3-tier hardware model

### Primary wedge: Small Business CPAs & EAs (1–10 person tax & CAS practices)

**Target job:** after-the-fact catch-up and monthly write-up + tax planning for **10–50 Schedule C / single-member LLC / small S-corp clients** who arrive with bank/card statements and messy or nonexistent books.

Why Small Business CPAs come before DIY founders or institutional/municipal CPAs:

- **Fast software decisions, zero enterprise gatekeepers.** A solo CPA or 3-person firm is a small business itself and can test LocalCPA on one shoebox client CSV in 15 minutes.
- **`IRC § 7216` & `§ 6713` create urgent local-first demand.** Under `Treas. Reg. § 301.7216-1(b)(5)`, sending identifiable Tax Return Information (TRI) to *any* third-party cloud API — **even hosted open-weight models like Qwen on Together/OpenRouter/Fireworks** — is a third-party disclosure. Relying on `§ 301.7216-2(d)` ("auxiliary services") fails immediately if any routing/contractor touches non-US infrastructure and triggers mandatory standalone written taxpayer consent (`Rev. Proc. 2013-14`). Keeping processing on `127.0.0.1` (or an air-gapped/firewalled office LAN) means **zero third-party disclosure occurs** and **zero `§ 7216` AI consent forms are required**.
- **Competent human review protects trust early.** "Human approves exceptions" only works when the reviewer knows an owner draw, loan principal split, or credit-card payment from an expense. Practitioners harden the rules and catch edge cases first; technical solo founders can use the identical single-workspace loop as a secondary feedback channel, and CPAs themselves become the future distribution bridge to SMB clients.
- **Anti-QBO tailwinds.** Small firms actively resent paying $30–$90/month per once-a-year write-up client and having cloud SaaS train on client data.
- **Tax-season calendar.** The write-up crunch runs Jan–Apr 2027, and TY2026 introduces OBBBA changes (`$2,000` 1099-NEC/MISC threshold, restored `$20,000`/200-txn 1099-K threshold, `100%` § 168(k) bonus depreciation, widened § 199A QBI phase-in).

| Alternative | Why LocalCPA wins for a Small Business CPA | Where the alternative stays ahead |
|---|---|---|
| QuickBooks Online | Zero per-client monthly fee for shoebox write-up; zero cloud AI egress (`§ 7216` safe); cross-client rule pack | Live bank feeds, payroll filing, client invoicing |
| Tax-prep spreadsheets | Double-entry guardrails, exact `opening + Σ = closing` tie-outs, transfer pairing, reusable merchant rules, audit hash chain | Zero learning curve |
| Wave | Local multi-client batch review, Schedule C lead sheet, no single-owner cloud signup per client | Zero-install hosted UI |
| Beancount / Fava | Keyboard batch review queue staff can run without plain-text syntax; Schedule C & 1099 worksheets; Apache-2.0 | Query language maturity |

### 3-tier local hardware model (no GPU gatekeeping)

Unlike multi-step CPA exam benchmarks (`benchmarks/red_team_30.py`, which required `14B–27B` models with `8,192` reasoning tokens), **write-up payee classification is a short-context, `thinking=off`, 22-enum task (`~1.5K` input tokens, `~20` output tokens)**. Hardware requirements scale cleanly across three automatic tiers:

| Tier | Hardware | What runs | Expected speed (1,200 txns / ~150 distinct payees) |
|---|---|---|---|
| **Tier 0: Deterministic Only** | Any 8 GB Windows/Mac office PC (zero LLM installed) | Statement tie-outs, continuity/gap checks, transfer pairing, bundled **Open US Merchant & Guardrail Pack**, firm's saved cross-client rules, keyboard payee-group review, Schedule C lead sheet & 1099-NEC worksheet | **Instant (`<1s`)**; CPA manually codes the ~30–50 unfamiliar local payees once |
| **Tier 1: Laptop Local AI** | Standard 16 GB Windows PC or Mac + Ollama / `llama.cpp` (`Qwen3-4B` or `8B`, `2.5–5 GB` RAM) | Tier 0 + enum-constrained local LLM category suggestions (`thinking=off`, `temperature=0`) for unfamiliar local vendor names | **~1–3 min** background queue |
| **Tier 2: Office "CPA Box"** | 24–64 GB Mac Mini (`$599–$1,199`, § 179 deductible) or GPU box on office LAN | Tier 1 + `14B–27B` multi-turn `Ask` & anomaly prose + local Vision OCR (`v0.4–v0.5`) shared across firm staff on LAN | **Seconds** |

---

## 2. End-to-end CPA write-up & tax workflow

| Stage | CPA / Staff does | Deterministic code | Local LLM (optional, Tier 1/2) |
|---|---|---|---|
| Client setup | Names client; picks entity/tax type (`Schedule C` in v0.3), `cash` basis, tax year; adds bank & card accounts | Creates `~/.local-cpa/books/<slug>/books.sqlite`; loads Schedule C chart + tax-line map; posts opening balances | None |
| Statement intake | Drops CSVs (`v0.3`) or digital PDFs (`v0.4`) per account | Saved column/sign mapping; exact `opening + Σ = closing` cent tie-out; prior-statement date & balance continuity check; cross-batch dedupe | None |
| Auto-resolve | Nothing | Payee normalization, transfer/card-payment pairing, **Guardrail detectors**, firm-wide & client rules, bundled Open Merchant Pack, prior-approval history | None |
| Review queue | Works exceptions **grouped by payee**; 1 keystroke approves group, marks `Owner Draw / Personal`, marks `Transfer`, splits, or flags `Ask Client`; optionally saves rule (client or firm-wide) | Validates account, split sums, deductibility rules, and period locks | Suggests Schedule C category + 1-line reason for uncovered payees (never auto-posted) |
| Client chase | Exports `Ask Client` list (CSV / Markdown email table) for mystery checks, Zelle, Amazon, commingled items | Tracks open vs. resolved client questions | None |
| Receipts (`v0.4`) | Drops receipts / invoices | Exact-cents match within date window; flags candidates | Extracts vendor, date, total |
| Post | Clicks **Post Approved** | Atomic `BEGIN IMMEDIATE` transaction: balanced hash-chained JEs linked to source bank lines | None |
| Reconcile | Confirms statement period | Verifies GL account balance == statement closing balance and every statement row is posted or explicitly excluded | Never |
| Tax & Lead Sheets | Reviews **Schedule C Lead Sheet**, P&L, Balance Sheet, W-9s & 1099-NEC worksheet, 1040-ES safe-harbor planner | Computes Book vs. Tax-Deductible columns (`50%` meals, `0%` draws/penalties/fed tax); flags 1099-NEC vendors missing W-9s | Explains flagged anomalies using verified payload numbers only |
| Year-end binder | Resolves open items; locks tax year | Exports immutable **CPA Workpaper Packet (`.zip`)**: Schedule C Lead Sheet, TB, GL, Reconciliations, 1099-NEC worksheet, `Ask Client` log, SHA-256 manifest & ledger chain head | Optional draft transmittal/cover note |

### Non-negotiable SMB accounting & tax rules ("Open-Source CPA Knowledge")

1. **Transfers & credit-card payments (`XFER` guardrail):** Payments between checking, savings, and credit cards (`CHASE AUTOPAY`, `AMEX EPAYMENT`, `ONLINE TRANSFER TO/FROM`) appear on two statements. Pair equal-and-opposite amounts within `±4` calendar days into **one** journal entry (`DR Credit Card Liability / CR Checking`), or route unmatched card payments to a `Transfers Clearing` warning — never let a card payment hit an expense account.
2. **Commingled personal spending (`DRAW` guardrail):** 1-keystroke `Owner Draw / Personal` posts `DR 3200 Owner's Draws & Personal (0% deductible) / CR Bank` (or `CR 3100 Owner's Contributions` for personal inflows), keeping the bank reconciliation exact to the cent while keeping Schedule C clean.
3. **Zero reconciliation plugs:** A reconciliation variance is resolved strictly by locating the missing/duplicate statement line or posting an explicit human adjustment with a mandatory audit memo surfaced in the workpaper packet.
4. **Net payment-processor payouts (`1099-K` gross-up guardrail):** `STRIPE`, `SQUARE`, `SHOPIFY`, `TOAST`, and `PAYPAL` payouts arrive net of merchant fees, understating gross receipts relative to Form 1099-K. Flag processor deposits for gross-up (`DR Cash [net] + DR Merchant Fees / CR Gross Receipts`).
5. **Never auto-approve split-required payees:** Loan servicers (principal vs. interest), payroll debits (`GUSTO`, `ADP`, `PAYCHEX` — wages vs. employer tax vs. fees), IRS/state tax payments (`IRS USATAXPYMT`, `EFTPS`), checks (`CHECK #...`), ATM withdrawals, and multi-category retailers (`AMAZON`, `COSTCO`, `WALMART`, `TARGET`, `VENMO`, `ZELLE`) **cannot** receive `auto_approve=1` rules.
6. **Deductibility multipliers (`Book != Tax`):** Map accounts to Schedule C lines with explicit deductibility factors: `1.00` standard business expenses, `0.50` business meals (`IRC § 274(n)`), `0.00` federal/self-employment taxes, penalties/fines (`IRC § 162(f)`), political contributions, and owner draws/distributions.
7. **Year-keyed `1099-NEC` & `1099-K` logic (`tax_tables/`):** Sum posted payments per vendor from **non-card** accounts (checking/ACH/check/Zelle/cash) into service/rent/contractor accounts. Apply statutory year-keyed thresholds: **`$600` for TY2025** and **`$2,000` for TY2026** under OBBBA (`IRC § 6041` / `§ 6041A`, indexed for inflation starting TY2027). Exclude credit-card and third-party network TPSO payments (`Stripe`, `Square`, `PayPal` goods/services, which fall under `1099-K` — restored by OBBBA to `$20,000` and `200` transactions); **include Zelle, ACH, wire, and paper checks**. Exclude C-corps/S-corps unless legal (`IRC § 6045(f)`) or medical payments. Output is a **1099-NEC Prep Worksheet & W-9 Chase List**, never an e-filing.
8. **1040-ES Safe-Harbor & Tax Reserve Worksheet:** Clearly labeled *"Planning Worksheet — Not a Tax Return."* Displays side-by-side: (a) **Prior-Year Safe Harbor** (`100%` of prior-year total tax, or `110%` if prior-year AGI > `$150,000` / `$75,000` MFS) and (b) **90% Current-Year Projected Tax** composed deterministically from `calc_schedule_se`, `calc_qbi_199a`, and `calc_tax1040`, explicitly listing scope exclusions (AMT, credits, state/local income tax, annualized-installment Form 2210 Schedule AI).

---

## 3. Data model, ledger integrity, and workspaces

### Core ledger compatibility & exact code fixes on `v0.2.0`

**Preserve Schema v2 hash compatibility (`SCHEMA_VERSION = "2"`).** `ledger_meta` is frozen once entries exist (`src/local_cpa/ledger.py:161`), and `_bind_or_verify_meta_for_write` rejects version mismatches (`src/local_cpa/ledger.py:378`). All workflow state lives in sidecar tables inside the same per-client `books.sqlite` file so **"Approve & Post" executes inside one atomic `BEGIN IMMEDIATE` SQLite transaction**, with five mandatory code-level alignments:

1. **Allow `'cash'` and `'tax'` basis in `SCHEMA_SQL` (`src/local_cpa/ledger.py:69`):** Currently `funds` enforces `CHECK (basis IN ('modified_accrual', 'full_accrual'))`, and `fund_meta = (fund_type, basis)` is hashed into every v2 `entry_hash` (`src/local_cpa/ledger.py:325, 513`). Widen `SCHEMA_SQL` for new ledgers to `CHECK (basis IN ('cash', 'tax', 'modified_accrual', 'full_accrual'))`. Existing v1/v2 databases remain 100% hash-valid because `verify_chain` reads `(fund_type, basis)` dynamically from `funds` (`src/local_cpa/ledger.py:1058-1061`), while new cash-basis Schedule C ledgers record `'cash'` honestly in their tamper-evident chain.
2. **Name the attachment table `source_documents`, never `documents`:** `open_ledger()` refuses to open a SQLite file if `{"documents", "chunks"}` exist without `journal_entries` (`src/local_cpa/ledger.py:426`). Naming the sidecar table `source_documents` eliminates any table-name collision with RAG databases.
3. **Separate cross-batch overlap from within-statement repeat charges (`src/local_cpa/intake.py:253, 308`):** Today `audit_bank_csv` treats identical `(date, amount, description)` rows inside one CSV as a hard `possible_duplicate` blocker. Legitimate same-day repeat charges (two $15 parking fees, two $20 Uber rides) occur routinely. Include `duplicate_ordinal` (`1, 2, ...` within `(statement_id_or_batch, date, signed_cents, norm_desc)`) in `bank_txns.fingerprint`. If `opening + Σ == closing` ties out to `$0.00`, within-statement repeats surface as a non-blocking review badge rather than deadlocking intake; cross-batch duplicate fingerprints are skipped/blocked cleanly.
4. **Canonical composite `reference` for paired transfers:** A single bank-line entry sets `journal_entries.reference = f"TXN:{fingerprint}"`. A paired two-statement transfer sets `journal_entries.reference = f"XFER:{min(fp_a, fp_b)}:{max(fp_a, fp_b)}"` and writes **both** rows into `entry_links`. Both bank lines are cryptographically bound into `entry_hash` without altering `compute_entry_hash`.
5. **Read-only tolerance:** Read paths (`open_ledger_ro`, `src/local_cpa/ledger.py:445`) must check `sqlite_master` before querying sidecar tables so legacy `v0.1`/`v0.2` ledgers open cleanly in `mode=ro`.

### Workspace layout & firm-wide shared rule store

```text
~/.local-cpa/
├── firm/
│   └── firm.sqlite                # Cross-client merchant rules, preparer profile, workspace registry
├── books/
│   └── <client-slug>/
│       ├── books.sqlite           # Core v2 ledger + sidecar write-up tables (0600 perms)
│       ├── documents/             # Content-addressed source CSVs, PDFs, receipts, W-9s
│       └── exports/               # Immutable year-end packets & client question exports
└── rag.sqlite                     # Public-domain IRS / OMB / SEC standards index
```

- **Path confinement:** `web.py` currently binds a single `ledger_path` at startup (`src/local_cpa/web.py:631`). Refactor server handlers to accept a validated `workspace_slug` (`^[a-z0-9][a-z0-9_-]{0,62}$`) resolved strictly under `~/.local-cpa/books/<slug>/books.sqlite` — never accepting raw filesystem paths from HTTP requests.
- **Backup & client handoff:** One client = one self-contained folder under `books/<slug>/`.

### Sidecar tables in `books.sqlite`

| Table | Purpose | Mutability |
|---|---|---|
| `ext_meta` | Sidecar schema version, client display name, EIN last-4, industry/NAICS description | Mutable |
| `bank_accounts` | Maps GL cash/card `account_code` → institution, last-4, kind (`checking`, `savings`, `credit_card`), sign convention, saved CSV column preset | Mutable until used |
| `source_documents` | Content-addressed source files (`sha256`, filename, mime, byte size, uploaded_at) | Append-only |
| `import_batches` | `source_document_id`, `bank_account_id`, statement start/end dates, stated opening/closing cents, computed tie-out & prior-statement continuity status | Append-only |
| `bank_txns` | Raw statement lines: `batch_id`, `row_num`, `txn_date`, `raw_description`, `norm_payee`, `signed_cents`, `duplicate_ordinal`, `fingerprint` (`UNIQUE`) | Append-only |
| `txn_review` | Staging state per `bank_txn_id`: `status` (`needs_review`, `ready`, `ask_client`, `posted`, `excluded_dup`), `target_account_code`, `vendor_id`, `splits_json`, `paired_bank_txn_id`, `suggestion_source` (`guardrail`, `firm_rule`, `client_rule`, `merchant_pack`, `history`, `llm`, `manual`), `confidence`, `reason`, `client_question`, `posted_entry_id` | Mutable until `posted`, then frozen unless reversed |
| `review_events` | Immutable audit log of preparer/reviewer actions (actor, timestamp, before_json, after_json) | Append-only |
| `vendors`, `payee_aliases` | Display name, entity tax class (`individual_llc`, `s_corp`, `c_corp`, `tps_card`), W-9 status & `source_document_id`, TIN last-4 only, `is_1099_eligible` | Mutable |
| `rules` | Client-specific pattern → `account_code`, `vendor_id`, `auto_approve` (`0`/`1`), priority, hit count, guardrail blockcheck | Mutable, versioned |
| `entry_links` | Many-to-many link from `journal_entries.id` → `bank_txns.id`, `source_documents.id`, `vendors.id` | Append-only |
| `recon_statements` | Per `bank_account_id` + period: opening/closing cents, reconciled status, `head_hash` at sign-off, preparer note | Append-only once reconciled |
| `period_locks` | Soft/hard lock & explicit reopen events with `lock_through_date`, reason, and trial-balance digest; `BEFORE INSERT` trigger on `journal_entries` blocks `entry_date <= active hard lock` | Append-only |
| `account_tax_map` | Maps `account_code` → tax form (`sched_c`), line code (`L8_advertising` .. `L27a_other`), report section, cash-flow bucket, `deductibility_bps` (`10000` = 100%, `5000` = 50%, `0` = 0%) | Mutable (outside v2 hash) |
| `tax_profile`, `est_tax_payments` | Effective-dated tax year, entity type, filing status, prior-year total tax & AGI, W-2 wages, quarterly payments made | Mutable |
| `llm_runs` | `input_hash`, model id, prompt version, raw structured output, latency_ms, created_at | Append-only |

### Corrections, reclasses, and Schedule C chart template

- **Corrections after posting:** If only the expense/revenue category or vendor changes, post a linked **reclass entry** (`DR new_account / CR old_account`, referencing original `entry_id`). If split structure, transfer pairing, or bank account was wrong, invoke `reverse_entry` (`src/local_cpa/ledger.py:669`) and re-open `txn_review` via an append-only `review_events` transition so a corrected entry can be posted cleanly.
- **Schedule C chart template (`schedule-c-cash`):** Add alongside `commercial` and `gasb-municipal` in `ledger.py`, pre-populated with:
  - Assets & Liabilities: `1010..1090` Bank/Savings slots, `1099` Transfers Clearing, `2110..2190` Credit Card slots, `2200` Payroll Liabilities, `2500` Loans Payable.
  - Equity (`0%` tax impact): `3000` Opening Balance / Retained Equity, `3100` Owner Contributions, `3200` Owner Draws & Personal, `3300` Owner Federal/State Estimated Tax Paid.
  - Income (`Schedule C Part I`): `4010` Gross Receipts or Sales (`Line 1`), `4020` Merchant Returns & Allowances (`Line 2`, contra-revenue), `4090` Other Business Income (`Line 6`).
  - COGS (`Part III`, optional): `5010` Purchases (`Line 36`), `5020` Materials & Supplies (`Line 38`).
  - Expenses (`Schedule C Part II`, mapped 1:1): `6080` Advertising (`L8`), `6090` Car & Truck (`L9`), `6100` Commissions & Fees (`L10`), `6110` Contract Labor — 1099 Tracked (`L11`), `6130` Depreciation (`L13`), `6140` Employee Benefit Programs (`L14`), `6150` Insurance — Business (`L15`), `6161` Mortgage Interest (`L16a`), `6162` Other Business Interest (`L16b`), `6170` Legal & Professional Services — 1099 Tracked (`L17`), `6180` Office Expense (`L18`), `6201` Equipment Rent (`L20a`), `6202` Rent / Lease — Property (`L20b`), `6210` Repairs & Maintenance (`L21`), `6220` Supplies (`L22`), `6230` Taxes & Licenses (`L23`), `6241` Travel (`L24a`), `6242` Deductible Meals — 50% (`L24b`, `deductibility_bps=5000`), `6250` Utilities (`L25`), `6260` Wages (`L26`), `6271` Software & SaaS Subscriptions (`Part V / L27a`), `6272` Merchant & Bank Processing Fees (`Part V / L27a`), `6273` Postage & Shipping (`Part V / L27a`), `6274` Continuing Education & Dues (`Part V / L27a`), `6990` Nondeductible Penalties & Fines (`0%` deductible).

---

## 4. Browser UI redesign (CPA practice ergonomics)

Header: **Client Workspace Switcher** (`All Clients — Firm Dashboard` + fast type-ahead client selector) + **Tier / Local AI Status Badge** (`Offline Deterministic` | `Local AI Ready: Qwen3-8B` | `Hash Chain Verified`).

Primary navigation:

1. **Firm / Client Home:** Across all clients (firm view) or for one client: missing statement months, unreviewed payee groups, unreconciled statements, open `Ask Client` items, missing W-9s for `>$2,000` (`$600` TY25) vendors, and chain health.
2. **Statements & Review:** Drop CSVs, inspect instant tie-out & continuity banner, work the **Payee-Grouped Review Queue**.
3. **Reconcile:** Per bank/card account, per statement period, showing `Opening + Cleared Inflows - Cleared Outflows = Closing ($0.00 variance)` and sign-off button.
4. **Workpapers & Reports:** **Schedule C Tax-Line Lead Sheet** (Book, Nondeductible/50% Adjustment, Tax Return Amount, drill-down to GL & raw CSV row), Date-Range P&L, Balance Sheet, Trial Balance.
5. **1099s & Tax Planner:** W-9 tracker + 1099-NEC worksheet; 1040-ES Safe-Harbor & QBI/SE/S-Corp planning calculators; **Export Year-End CPA Packet (`.zip`)**.
6. **Ask (Read-Only):** Scoped local Q&A over the active client's ledger & public-domain IRS/OMB RAG.
7. **Institutional / Advanced:** Existing 23 GAAP/GASB/Single Audit/MUS calculators, manual JE workbench, GASB encumbrances, and chain verifier — preserved 100% intact.

Review queue ergonomics for fast write-up:

- **Grouped by normalized payee:** `"42 × HOME DEPOT ($6,412.18)"` resolves in one decision, expandable to inspect individual dates/amounts (highlighting outlier large purchases > `$2,500` for `IRC § 1.263(a)-1(f)` de minimis safe-harbor capitalization review!).
- **Keyboard-first shortcuts:** `/` type-ahead account picker, `Enter` approve group, `r` approve + save rule (client or firm-wide), `d` mark `Owner Draw / Personal`, `x` pair/mark `Transfer`, `s` split, `q` `Ask Client` with quick note.
- **Provenance badge on every row:** `Guardrail`, `Firm Rule`, `Client Rule`, `Merchant Pack`, `History`, or `Local LLM` (showing one-line rationale). Bulk "Accept All High-Confidence" applies **only** to deterministic Rule / History hits; `Merchant Pack` and `Local LLM` suggestions require per-group human confirmation.
- **Static frontend packaging:** Keep zero-build vanilla JS/CSS (zero npm, zero CDN), extracted out of `web.py`'s inline Python string (`src/local_cpa/web.py:231`) into `src/local_cpa/static/` loaded via `importlib.resources` so CSP drops `'unsafe-inline'`. Add a dedicated multipart/octet-stream upload endpoint capped at `25 MiB` alongside the `1 MiB` JSON API cap (`src/local_cpa/web.py:47`).

---

## 5. Deterministic Merchant Pack + Local AI architecture

### Resolution waterfall (per statement row)

1. **Normalize payee & run Guardrail Detectors:** Strip store numbers/POS noise (`SQ *`, `TST*`, `PAYPAL *`, card suffixes); detect `Transfer/Autopay`, `Processor Net Deposit`, `IRS/State Tax`, `Payroll Provider`, `Check/ATM`, and `Multi-Category Ambiguous` (`Amazon`, `Costco`, `Walmart`, `Venmo`, `Zelle`).
2. **Apply CPA-authored Rules** (`client` rules first, then `firm` rules): the **only** tier eligible for `auto_approve=1` (subject to the blocklist on split/ambiguous payees).
3. **Apply Client History:** Exact normalized payee approved `>= 2` times consistently in this client's books → high-confidence suggestion.
4. **Apply Bundled Open Merchant Pack (`src/local_cpa/merchant_pack.json`):** Curated, Apache-2.0 pattern dictionary of ~300–500 ubiquitous US SMB merchants (`USPS`, `UPS`, `FEDEX`, `VERIZON`, `COMCAST`, `ADOBE`, `GOOGLE WORKSPACE`, `INTUIT`, `HOME DEPOT`, `FERGUSON`, `ULINE`, `CHEVRON`, `SHELL`, `DELTA`, `HILTON`, etc.) → suggested Schedule C account (requires 1-click group confirmation until promoted to a Firm Rule).
5. **Local LLM Payee Classifier (Tier 1/2, optional):** Only uncovered payee groups reach the model — **one stateless, tool-free call per payee group**.

### Local LLM guardrails

- **Prompt & token budget:** Client industry description + Schedule C account enum (plus `OWNER_DRAW`, `TRANSFER`, `UNSURE`) + up to 8 approved examples from this client + up to 5 sample rows for the payee (`date`, `raw_description`, `signed_dollars`). Fits `<1.8K` tokens with `thinking` disabled (`enable_thinking=false` / `/no_think`), `temperature=0`, JSON-schema constrained.
- **Calibrated confidence:** Logprob margin between top-1 and top-2 enum tokens when supported; otherwise two-pass agreement with reversed enum order. Never trust verbalized confidence scores.
- **Zero write authority:** The classifier cannot create/alter bank lines, split amounts, reconcile, or post. Prompt injection inside bank memo text can at worst propose a wrong category badge for a human CPA to reject.
- **Scoped `Ask` (`v0.4`):** Restrict to 8 read-only ledger/report/RAG tools (rather than exposing all 38 tools in `src/local_cpa/web.py:139`), plus a single `draft_review_note` tool that never mutates `journal_entries`.

### `IRC § 7216` & MCP Hardening

- **Cloud MCP Egress Gate (`src/local_cpa/setup_wizard.py:72`):** `local-cpa setup --client claude` and `--client cursor` must print a prominent `IRC § 7216` third-party cloud disclosure warning and require `--acknowledge-cloud-egress` before writing config files (`omp` and local clients remain unrestricted). Update `README.md` so cloud MCP clients are never presented as zero-egress.
- **Safe MCP Default (`src/local_cpa/mcp_server.py:278`):** Default `local-cpa-mcp` to staging/draft writes (`allow_direct_ledger_post=False` unless `--allow-direct-post` is passed), routing agent-proposed entries into the human review queue.

---

## 6. Phased roadmap (`v0.3 → v0.5`)

| Release | Target | Scope |
|---|---|---|
| **`v0.3` — CPA Catch-Up Write-Up** | Tax Season (Q1 2027) | Multi-client workspaces (`books/<slug>/`) + `firm.sqlite` shared rules; `schedule-c-cash` chart & tax-line/deductibility map; stateful CSV intake with column presets, exact cent tie-outs & statement continuity checks; Guardrail detectors + Open US Merchant Pack; Payee-Grouped Review Queue (`Owner Draw`, `Transfer`, `Split`, `Ask Client`, `$2,500` de minimis asset flag); optional Tier 1/2 stateless Local LLM classifier; atomic batch posting & reconciliation sign-off; **Schedule C Lead Sheet**, Date-Range P&L, Balance Sheet, **1099-NEC Worksheet** (`$600` TY25 / `$2,000` TY26), **Year-End CPA Workpaper Packet (`.zip`)**; static-file Web UI shell; `§ 7216` MCP hardening; synthetic 12-month SMB write-up benchmark |
| **`v0.4` — Monthly CAS & Advisory** | Q2 2027 | Digital-PDF bank statement parser (`pdfplumber`, MIT); receipt drop & exact-cent matching; Direct-Method Cash Flow statement; **1040-ES Safe-Harbor & S-Corp vs. Schedule C Tax Planner**; hard/soft period locks; anomaly prose explanations; scoped read-only `Ask`; multi-client Firm Status Dashboard |
| **`v0.5` — Firm-Grade & Desktop Installer** | H2 2027 | Local Vision OCR for scanned statements/receipts; **Form 1120-S (S-Corp), 1065 (Partnership), and Schedule E (Rental)** templates; preparer → reviewer two-step sign-off; year-end roll-forward; signed Windows (`.exe`/MSIX) and macOS (`.dmg`) installers bundling Python + Tier 0/1 setup |

**Explicit non-goals (`v0.3–v0.5`):** Plaid/bank OAuth; live payroll calculation or tax remittance (import Gusto/ADP summary lines instead); sales-tax filing; client invoicing/AR/AP; 1099 or 1040 e-filing; hosted multi-tenant SaaS; perpetual inventory or multi-currency; autonomous unreviewed posting; domain fine-tuning; two-way QuickBooks sync. *(Move `GASB-Bench` from `README.md` into a parallel `benchmarks/` research track.)*

---

## 7. Locked architecture & product decisions

1. **Primary persona:** **Small Business CPAs & EAs** doing Schedule C / single-member LLC write-up and tax planning (`v0.3`), expanding to S-Corp/Schedule E in `v0.5`. Vocabulary uses practitioner terms (*Lead Sheet, Tie-Out, Reclass, Owner Draw, W-9 Chase, Safe Harbor*).
2. **Schema & close policy:** **Sidecar tables on Schema v2** (`books.sqlite` per client + `firm.sqlite` for cross-client rules), widening `funds.basis` `CHECK` to include `'cash'` and `'tax'` on new ledgers, naming the file table `source_documents`, binding paired transfers via `XFER:<min_fp>:<max_fp>`, and using a **virtual year-end close** + `period_locks` trigger.
3. **Hardware & AI policy:** **Tier 0 (No-LLM) is a first-class, complete product** powered by deterministic tie-outs, Guardrail detectors, and the bundled Apache-2.0 US Merchant Pack. Tier 1 (`4B–8B` laptop) and Tier 2 (`14B–27B` LAN box) are strictly additive, stateless, and **never auto-post**.
4. **Tax table governance:** Isolate all statutory year-keyed figures (`2025`, `2026`) in `src/local_cpa/tax_tables.py` with exact `IRC` / `Rev. Proc.` / `OBBBA` citations and dedicated unit tests (`1099-NEC` `$600` vs. `$2,000`, brackets, `§ 199A` phase-ins, OASDI wage base, `50%` meals). Add IRS **Schedule C Instructions**, **Instructions for Forms 1099-MISC/NEC**, and **Pub 463** to `corpus.py`.
5. **PDF & licensing hygiene:** Replace `pymupdf` (AGPL) with `pdfplumber` (MIT) for optional digital-PDF statement & IRS publication ingestion before any binary distribution.

---

## 8. `v0.3` Modular Build Plan (Lead Architect + Targeted Subagent Tracks)

To build `v0.3` cleanly with a **Lead Architect / Reviewer agent** coordinating **targeted implementation subagents**, work is partitioned into **6 file-isolated milestones** with strict SQL/Python contracts and zero-regression test gates (`PYTHONPATH=src python3 -m unittest discover -s tests`):

| Track | Module Ownership (Files) | Deliverable & Key Invariants | Parallelizable? |
|---|---|---|---|
| **M1 — Foundation: Workspaces, Sidecar Schema, Schedule C & Tax Tables** | `src/local_cpa/ledger.py` (widen `basis` CHECK + `schedule-c-cash` template), new `src/local_cpa/workspaces.py`, `src/local_cpa/schema_smb.py`, `src/local_cpa/tax_tables.py` | `~/.local-cpa/books/<slug>/` + `firm/firm.sqlite`; all sidecar DDL (`source_documents`, `bank_accounts`, `import_batches`, `bank_txns`, `txn_review`, `account_tax_map`, `period_locks`, etc.); Schedule C line map + `deductibility_bps`; 2025/2026 statutory tables. **Gate:** legacy v1/v2 `verify_chain` & `mode=ro` tests pass 100%; `period_locks` trigger blocks locked dates. | **Run first** (defines shared DB contracts) |
| **M2 — Stateful CSV Intake, Tie-Outs & Guardrail / Merchant Engine** | New `src/local_cpa/smb_intake.py`, `src/local_cpa/guardrails.py`, `src/local_cpa/merchant_pack.json` (keep legacy `intake.py` MCP tools intact) | Saved column/sign mappings; content-addressed CSV store; integer-cent `opening + Σ == closing` tie-out; prior-statement continuity detector; `duplicate_ordinal` fingerprinting (within-statement warning vs. cross-batch skip); transfer pairer (`±4d`); processor gross-up, `$2,500` asset, draw & split-blocklist guardrails; ~300-entry Open US Merchant Pack. | **Parallel** after M1 |
| **M3 — Review Queue, Rules, Atomic Posting, Reconcile & Corrections** | New `src/local_cpa/review.py`, `src/local_cpa/reconcile.py` | Payee-grouped queue queries; client & firm rule engine (enforcing `auto_approve` blocklist); `Owner Draw`, `Transfer` (`XFER:<fp1>:<fp2>`), `Split`, and `Ask Client` transitions; single-transaction `post_approved_batch()`; statement reconciliation sign-off recording `head_hash`; reclass & reversal-reopen flows. | **Parallel** after M1 (integrates M2 outputs) |
| **M4 — CPA Workpapers: Schedule C Lead Sheet, Financial Reports, 1099-NEC & Year-End Packet** | New `src/local_cpa/reports.py`, `src/local_cpa/tax_1099.py`, `src/local_cpa/packet.py` | Date-range P&L (Book vs. Tax-Deductible columns), Balance Sheet, drill-down GL; **Schedule C Lead Sheet** (Lines 1–27b + Part V); year-keyed **1099-NEC Worksheet & W-9 Chase List** (card/TPSO excluded, Zelle/ACH/check included); `Ask Client` CSV/Markdown exporter; deterministic `.zip` packet with SHA-256 manifest + `verify_chain` proof. | **Parallel** after M1 |
| **M5 — Stateless Local LLM Classifier & `IRC § 7216` Hardening** | New `src/local_cpa/classifier.py`; targeted edits to `src/local_cpa/setup_wizard.py`, `src/local_cpa/mcp_server.py`, `src/local_cpa/corpus.py`, `benchmarks/smb_writeup_bench.py` | Loopback-only stateless payee-group classifier (`thinking=off`, enum schema, logprob/2-pass calibration, `llm_runs` cache); `--acknowledge-cloud-egress` gate on Claude/Cursor MCP setup; draft-only MCP write default; synthetic 12-month SMB statement benchmark (`~1,000` txns with planted transfers, net Stripe payouts, personal draws, 1099 vendors). | **Parallel** after M1 |
| **M6 — CPA Web Workbench & CLI Wiring** | `src/local_cpa/web.py`, new `src/local_cpa/static/{index.html,app.js,styles.css}`, `src/local_cpa/cli.py` | Extract inline HTML/JS to `static/` (strict CSP without `'unsafe-inline'`); `25 MiB` upload route; server-side `workspace_slug` routing; Firm Overview + Client Switcher + Keyboard-First Payee Review Grid + Reconcile + Schedule C Lead Sheet + 1099/Packet UI + relocated `Institutional / Advanced` tab; end-to-end HTTP security & workflow tests. | **Runs after M2–M5** (wires APIs to UI) |

### Architect Review Checklist (enforced before merging any subagent track)

1. **Zero float math on money:** Every sidecar column, sum, split check, tie-out, and tax rollup uses `int` cents or `Decimal` (`primitives.py`); floats appear only at final JSON serialization boundaries if required by existing schemas.
2. **Hash-chain & NoCRUD invariants:** `verify_chain()` passes after every batch post, transfer pair, reclass, and reversal; `open_ledger_ro()` never writes or fails on pre-`v0.3` ledgers.
3. **Zero network egress outside explicit user commands:** No CDN fonts/scripts in `static/`, no non-loopback LLM calls without explicit LAN configuration, and zero unacknowledged cloud MCP wiring.
4. **Zero external runtime dependencies in core:** `pyproject.toml` `dependencies = []` stays empty; all core modules run on Python `3.10+` stdlib only.
