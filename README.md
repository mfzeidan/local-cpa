<div align="center">

# LocalCPA

**Open-source, `IRC § 7216`-safe write-up, audit, and tax-planning workbench for Small Business CPAs — plus deterministic US GAAP, GASB governmental fund accounting, and OMB Single Audit tooling.**

[![License](https://img.shields.io/badge/License-Apache_2.0-0f4c81.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](./pyproject.toml)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero_(stdlib)-065f46.svg)](./pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-38_Typed_Tools-111827.svg)](./src/local_cpa/mcp_server.py)
[![Privacy](https://img.shields.io/badge/Privacy-100%25_Local_%7C_IRC_7216_Safe-065f46.svg)](#privacy--security-architecture)

*Keep the math out of the AI's head. Turn messy client bank and card statements into reconciled, tied-out, Schedule C–mapped workpapers on `127.0.0.1` — with zero third-party cloud disclosure and zero per-client SaaS fees.*

[Quickstart](#quickstart-3-easy-ways-to-use-localcpa) · [Small Business CPA Workbench](#small-business-cpa-write-up-workbench-v03) · [3-Tier Hardware Model](#3-tier-local-hardware-model-no-gpu-gatekeeping) · [38 Institutional Tools](#whats-included-38-deterministic-tools) · [Benchmarks](#reproducible-local-benchmarks) · [Privacy & IRC § 7216](#privacy--security-architecture)

</div>

---

## Why LocalCPA Exists

Small Business CPAs, EAs, controllers, internal auditors, and municipal finance directors face two hard realities with AI and bookkeeping SaaS today:

1. **Privacy & `IRC § 7216` Liability:** Under `Treas. Reg. § 301.7216-1(b)(5)`, sending identifiable client Tax Return Information (TRI) — bank statements, K-1s, SSNs, or trial balances — to *any* third-party cloud LLM API (even hosted open-weight APIs) is a third-party disclosure that triggers standalone written taxpayer consent (`Rev. Proc. 2013-14`). Keeping processing strictly on `127.0.0.1` (or your firewalled office LAN) means **zero third-party disclosure occurs**.
2. **LLMs Should Never Do Mental Accounting Math:** Even frontier models hallucinate present values, drop CSV rows, reverse debits and credits, or fudge bank reconciliations when forced to calculate in token space.

**LocalCPA** solves both with a **zero-dependency, Apache-2.0 local workbench** that runs 100% offline on any laptop or office workstation — pairing a complete **Small Business CPA catch-up write-up & tax-planning loop** with the **only open-source deterministic toolset for GASB governmental fund accounting and OMB `2 CFR Part 200` Single Audits**.

```mermaid
flowchart LR
    U["CPA / EA / Auditor"] --> UI["Offline Browser Workbench (local-cpa web)<br/>Strict CSP · Zero CDN · 127.0.0.1 Only"]
    UI --> W["Multi-Client Workspaces<br/>~/.local-cpa/books/&lt;slug&gt;/books.sqlite"]
    UI --> D["Deterministic Engine (Tier 0 — Zero LLM)<br/>Tie-Outs · Guardrails · Open US Merchant Pack"]
    UI -. "Optional Tier 1/2 (127.0.0.1)" .-> LLM["Untouched Local LLM<br/>Qwen3-4B / 8B / 14B / 27B"]
    W --> L["Append-Only Schema v2 SQLite Ledger<br/>Integer Cents · Hash Chain · Period Locks"]
    W --> P["Workpapers &amp; Year-End Packet (.zip)<br/>Schedule C Lead Sheet · 1099-NEC · 1040-ES · Recons"]
    D --> C["38 Deterministic GAAP / GASB / Audit / Tax Tools<br/>+ Local Hybrid Standards RAG"]
```

---

## Small Business CPA Write-Up Workbench (`v0.3`)

Built around the real catch-up and monthly write-up loop for Schedule C / single-member LLC clients — **client statements in → reconciled, tied-out, tax-mapped workpapers out**, ready to key into Drake, Lacerte, ProConnect, UltraTax, or open tax-filing engines:

- **Multi-Client Workspaces & Firm Rules:** Isolated per-client SQLite files (`~/.local-cpa/books/<slug>/books.sqlite`, `0600` permissions) plus `~/.local-cpa/firm/firm.sqlite` for cross-client merchant rules and the **Firm Overview Dashboard**.
- **Exact Integer-Cent Statement Tie-Outs & Top-8 Bank CSV Auto-Detection:** Stateful CSV intake with auto-detection & presets for **Chase, Bank of America, Amex, Wells Fargo, Capital One, Citibank, Mercury/Relay, and Stripe/PayPal** (`positive_inflow`, `positive_outflow`, `split_dr_cr`), exact `Opening + Σ = Closing` cent verification, prior-statement date/balance continuity checks, cross-batch dedupe, and `duplicate_ordinal` handling so legitimate same-day repeat charges never deadlock intake.
- **Built-In CPA Guardrails & Open US Merchant Pack:**
  - **Transfers & Credit-Card Payments (`XFER`):** Pairs equal-and-opposite legs within `±4` days into one hash-chained journal entry (`XFER:<fp1>:<fp2>`), hints `3200 Owner Draw` on transfers mentioning personal accounts, or routes unmatched legs to `1099 Transfers Clearing`.
  - **Commingled Personal Spending (`DRAW`):** 1-keystroke `Owner Draw / Personal` (`3200` / `3100`, 0% tax impact) keeps bank reconciliations exact without polluting Schedule C.
  - **1099-K Net Processor Gross-Up:** Flags `STRIPE`, `SQUARE` (`SQ *`), `SHOPIFY` (`SP *`), `TOAST` (`TST *`), and `PAYPAL` payouts for algebraic mixed-sign gross-up (`+$1,000` Gross Receipts + `-$29` Merchant Fees = `+$971` Cash).
  - **Split-Required Auto-Approve Blocklist:** Payroll (`GUSTO`, `ADP`, `PAYCHEX`), loans, IRS/state tax payments, checks/ATM, and multi-category retailers (`AMAZON`, `COSTCO`, `WALMART`, `TARGET`, `VENMO`, `ZELLE`) can never receive `auto_approve=1` rules.
  - **`$2,500` De Minimis Capitalization Flag:** Surfaces large purchases (`>= $2,500`) for `Treas. Reg. § 1.263(a)-1(f)` safe-harbor review against `1500 Machinery & Equipment` / `1510 Accumulated Depreciation`.
- **Keyboard-First Payee-Grouped Review Queue:** Review dozens of transactions per merchant in one decision (`/` account picker, `Enter` approve, `r` approve + save client/firm rule, `d` owner draw, `x` transfer, `s` split/gross-up, `q` ask client). Bulk Accept applies **only** to deterministic `Client Rule`, `Firm Rule`, and `History` hits — never `Local LLM` or `Merchant Pack` suggestions.
- **Zero-Plug Reconciliations & Period Locks:** Finalize per-account statement reconciliations only when `variance == $0.00`, zero unposted rows remain, and `verify_chain()` passes; `hard_lock` enforces a SQLite trigger blocking backdated inserts.
- **CPA Workpapers & Year-End Packet (`.zip`):**
  - **Schedule C Tax-Line Lead Sheet** (Parts I, II, III, V, M-1 Book-to-Tax Bridge with `50%` meals `IRC § 274(n)` & `0%` penalties `IRC § 162(f)`, Owner Equity Memo, and click-to-drill-down General Ledger).
  - **Date-Range P&L (Book vs. Tax)** and **Cumulative Balance Sheet (Virtual Close)**.
  - **Form 1099-NEC Prep Worksheet & W-9 Chase List** (year-keyed `$600` TY2025 vs. `$2,000` TY2026 OBBBA; excludes credit card/TPSO `1099-K` rails; includes ACH/Zelle/check/wire; applies corporate exemptions with legal/medical override).
  - **Form 1040-ES Safe-Harbor Planner** (*Planning Worksheet — Not a Tax Return*: compares `100%`/`110%` prior-year safe harbor vs. `90%` current-year projected federal tax).
  - **Immutable Year-End CPA Workpaper Packet (`.zip`)** with SHA-256 `MANIFEST.json` bound to the verified ledger `head_hash`.

---

## 3-Tier Local Hardware Model (No GPU Gatekeeping)

Write-up payee classification is a short-context, `thinking=off`, enum-constrained task (`~1.5K` input tokens), so **Tier 0 needs zero LLM and zero GPU**:

| Tier | Hardware | What Runs | Expected Speed (1,200 txns / ~150 payees) |
|---|---|---|---|
| **Tier 0: Deterministic Only** | Any 8 GB Windows/Mac office PC (no LLM installed) | Exact cent tie-outs, continuity checks, transfer pairing, Guardrail detectors, bundled **Open US Merchant Pack**, firm/client rules, keyboard payee-group review, Schedule C Lead Sheet, 1099-NEC & Year-End `.zip` packet | **Instant (`<1s`)**; CPA codes unfamiliar local payees once |
| **Tier 1: Laptop Local AI** | Standard 16 GB laptop + Ollama / `llama.cpp` (`Qwen3-4B` or `8B`) | Tier 0 + auto-detected stateless loopback classifier (`thinking=off`, `temperature=0`, labeled JSON enums to prevent 8B code-slip, calibrated logprob / 2-pass confidence, `llm_runs` cache; **never auto-posts**) | **~40s–2 min** |
| **Tier 2: Office "CPA Box"** | 24–64 GB Mac Mini / Studio or GPU workstation on office LAN | Tier 1 + `Qwen3-14B` / `Qwen3.8-27B` multi-turn read-only `Ask` & technical GAAP/GASB/Tax reasoning | **Seconds** |

---

## Quickstart (3 Easy Ways to Use LocalCPA)

Install once — **zero third-party Python packages required**:

```bash
git clone https://github.com/mfzeidan/local-cpa.git
cd local-cpa
# Recommended on macOS Homebrew / PEP 668 Python 3.12+: use a virtual environment
python3 -m venv .venv && .venv/bin/pip install -e .
# Or run directly from the cloned repo with zero installation:
# PYTHONPATH=src python3 -m local_cpa web
# Optional: add PyMuPDF only if you want to ingest IRS PDF publications locally
# .venv/bin/pip install -e '.[pdf]'
```

### Option 1 — Offline Browser Workbench *(Easiest for CPAs & Staff)*

```bash
local-cpa web
```

Opens **`http://127.0.0.1:8742`** locally with **strict CSP (zero `'unsafe-inline'`, zero external CDN calls)** and works 100% offline (click **Load Sample Client (Apex Plumbing Demo)** on first launch to explore a 12-month tied-out Schedule C client in 1 second):
1. **Firm / Home:** Multi-client Firm Overview Dashboard, active client checklist, and append-only period lock controls.
2. **Statements & Review:** Bank/Card setup, `25 MiB` drag-and-drop CSV intake with tie-out/continuity banners, keyboard-first payee-grouped review queue, optional local AI classifier, and atomic batch posting.
3. **Reconcile:** Per-account zero-plug reconciliation tie-out and immutable sign-off history.
4. **Workpapers & Reports:** Schedule C Tax-Line Lead Sheet (with GL drill-down), Book vs. Tax P&L, Virtual-Close Balance Sheet, and Trial Balance.
5. **1099s & Tax Planner:** Vendor/W-9 directory, year-keyed 1099-NEC Worksheet, 1040-ES Safe-Harbor Planner, `Ask Client` export, and 1-click `.zip` Year-End Packet download.
6. **Ask (Read-Only):** Loopback-only local LLM Q&A scoped to the active workspace and public-domain RAG.
7. **Institutional / Advanced:** All 23 deterministic GAAP/GASB/Single Audit/MUS calculators, manual/GASB ledger tools, and Hybrid Standards RAG.

### Option 2 — Scriptable CLI *(Small Business Write-Up & Audit Automation)*

```bash
# 1. Small Business CPA catch-up write-up workflow (Tier 0 — zero LLM required; or add `smb classify` for Tier 1 Ollama)
local-cpa smb init-client --slug acme-2026 --name "Acme Plumbing LLC" --tax-year 2026 --status mfj --industry "Plumbing"
local-cpa smb add-account --slug acme-2026 --code 1010 --name "Chase Checking" --kind checking --sign positive_inflow --opening 10000.00 --opening-date 2026-01-01
local-cpa smb import-csv --slug acme-2026 --account-id 1 jan_checking.csv --opening 10000.00 --closing 12450.75
local-cpa smb classify --slug acme-2026                         # optional: auto-detects local Ollama model (127.0.0.1 only)
local-cpa smb review-queue --slug acme-2026 --status needs_review --compact
local-cpa smb accounts --slug acme-2026 --compact
local-cpa smb add-vendor --slug acme-2026 --name "Jane Doe" --tax-class individual_sole_prop --default-account 6110 --aliases "ZELLE PAYMENT TO JANE DOE"
local-cpa smb approve --slug acme-2026 --txn-ids 1,2 --account 6220 --create-rule --rule-scope firm
local-cpa smb split --slug acme-2026 --txn-id 4 --lines '[{"account_code":"4010","amount":"1000.00"},{"account_code":"6272","amount":"-29.00"}]'
local-cpa smb approve-transfer --slug acme-2026 --txn-id 5 --paired-txn-id 12
local-cpa smb owner-draw --slug acme-2026 --txn-ids 3
local-cpa smb flag-question --slug acme-2026 --txn-ids 6 --question "Confirm 100% business supplies?"
local-cpa smb post-ready --slug acme-2026
local-cpa smb reconcile --slug acme-2026 --account-id 1 --start-date 2026-01-01 --end-date 2026-01-31 --opening 10000.00 --closing 12450.75 --finalize
local-cpa smb schedule-c --slug acme-2026 --tax-year 2026
local-cpa smb 1099-nec --slug acme-2026 --tax-year 2026
local-cpa smb 1040-es --slug acme-2026 --tax-year 2026
local-cpa smb packet --slug acme-2026 --tax-year 2026

# 2. Institutional GASB / Single Audit / GAAP calculators & fund ledger
local-cpa calc run calc_single_audit --json '{"total_federal_awards": 30000000, "low_risk_auditee": true}'
local-cpa ledger init --template gasb-municipal
local-cpa ledger budget --date 2026-07-01 --fund GF --est-rev 5000000 --approp 4800000
local-cpa ledger verify-chain
local-cpa rag fetch-public --html-only
```

### Option 3 — MCP Server Setup *(Local-First & `IRC § 7216`-Aware)*

```bash
# Local-only MCP client (zero third-party cloud egress):
local-cpa setup --client omp

# Preview config for any MCP client (read-only ledger writes by default unless --allow-direct-post is passed):
local-cpa setup --client print

# Cloud-backed MCP clients (Claude Desktop / Cursor) send MCP tool outputs to third-party cloud servers.
# Under IRC § 7216 / Treas. Reg. § 301.7216-1(b)(5), NEVER expose unconsented live client TRI to cloud MCP clients!
# Writing Claude or Cursor configs requires explicit acknowledgment:
local-cpa setup --client claude --dry-run
local-cpa setup --client claude --acknowledge-cloud-egress

# Verify installation, hash chain, RAG index, and local LLM servers:
local-cpa doctor
```

By default, `local-cpa mcp` / `local-cpa-mcp` blocks direct ledger write tools (`allow_ledger_writes=False`) to protect against autonomous unreviewed posting; pass `--allow-direct-post` (or set `LOCAL_CPA_MCP_ALLOW_WRITES=1`) only when explicitly opting into direct MCP ledger writes.

---

## Reproducible Local Benchmarks

> **Reproduce It Yourself:** Run [`benchmarks/calc_ab_100.py`](./benchmarks/calc_ab_100.py) (`N = 100`), [`benchmarks/smb_ab_bench.py`](./benchmarks/smb_ab_bench.py) (`12` end-to-end SMB workpaper tasks), or [`benchmarks/smb_writeup_bench.py`](./benchmarks/smb_writeup_bench.py) against any local Ollama / `llama.cpp` server. Every number below has an archived JSON receipt in [`benchmarks/results/`](./benchmarks/results/).

### 1. Technical Accounting, Tax & GASB Calculation Benchmark (`N = 100` Exact-Math Problems)

Controlled A/B on stock **`qwen3:8b`** (Ollama, `think=false`, `temperature=0`, RTX PRO 4500 Blackwell) across 10 core CPA/Tax/GASB domains (`10` seeded problems each; exact `Decimal` ground truth; archived receipt: [`calc_ab_100_qwen3_8b.json`](./benchmarks/results/calc_ab_100_qwen3_8b.json)):

| Domain (`N = 10` each) | Naked `qwen3:8b` *(Zero Tools)* | `qwen3:8b` + LocalCPA Tools | Delta |
|---|---:|---:|---:|
| **ASC 842 Lease Liability** (`calc_lease`) | `0/10` (`0%`) | **`10/10` (`100%`)** | `+100%` |
| **ASC 835-30 Bond Pricing** (`calc_bond`) | `0/10` (`0%`) | **`10/10` (`100%`)** | `+100%` |
| **IRS Pub. 946 MACRS** (`calc_macrs`) | `3/10` (`30%`) | **`10/10` (`100%`)** | `+70%` |
| **OMB Single Audit `2 CFR § 200.518`** (`calc_single_audit`) | `0/10` (`0%`) | **`10/10` (`100%`)** | `+100%` |
| **ASC 230 Operating Cash Flow** (`calc_asc230`) | `1/10` (`10%`) | **`10/10` (`100%`)** | `+90%` |
| **GASB 34 Gov-Wide Bridge** (`calc_gasb34`) | `0/10` (`0%`) | **`9/10` (`90%`)** | `+90%` |
| **IRC § 1(h) LTCG + 3.8% NIIT** (`calc_cap_gains`) | `0/10` (`0%`) | **`8/10` (`80%`)** | `+80%` |
| **IRC § 199A QBI Deduction** (`calc_qbi_199a`) | `1/10` (`10%`) | **`8/10` (`80%`)** | `+70%` |
| **IRS Schedule SE** (`calc_schedule_se`) | `0/10` (`0%`) | **`6/10` (`60%`)** | `+60%` |
| **Form 1040 Ordinary Brackets** (`calc_tax1040`)\* | `0/10` (`0%`) | `0/10` (`0%`) | `+0%` |
| **Total (`N = 100`)** | **`5/100` (`5.0%`)** | **`81/100` (`81.0%`)** | **`+76.0 pts` (`16.2×`)** |

*\*Honest failure note: on `Form 1040`, `qwen3:8b` attempted mental bracket arithmetic (`tools_used: []`) instead of invoking `calc_tax1040`. Across the 9 domains where it invoked the calculators, it jumped from `5/90` (`5.6%`) to `81/90` (`90.0%`).*

### 2. End-to-End SMB Write-Up Eval (`12` CPA Workpaper Tasks over a 12-Month Ledger)

Same 12-month checking + credit-card dataset (`Apex Plumbing & Drain LLC`), same 12 exact-cent workpaper tasks (Schedule C Line 1 / 28 / 31, `IRC § 274(n)` 50% meals M-1 bridge, Book Net Income, Owner Draws, Balance Sheet cash/assets, TY2026 `$2,000` 1099-NEC W-9 chase list excluding card rails, 1040-ES safe harbor, `$2,500` de minimis & `1099-K` Stripe gross-up flags). Local models evaluated on **RTX PRO 4500 Blackwell (32 GB)** via Ollama:

| Model | Class | Naked *(Raw CSVs in Prompt, Zero Tools)* | + LocalCPA Tools (`SMB_ASK_TOOLS`) | Speedup | Receipt |
|---|---|---:|---:|---:|---|
| **`qwen3.6:35b-a3b`** | Local 35B MoE (`127.0.0.1`) | `1/12` (`8.3%`) · `608s` | **`12/12` (`100.0%`)** · `240s` | **`2.5×`** | [`smb_ab_qwen3.6_35b-a3b.json`](./benchmarks/results/smb_ab_qwen3.6_35b-a3b.json) |
| **`qwen3.6:27b`** | Local 27B Dense (`127.0.0.1`) | `0/12` *(>120s/q timeout)* | **`12/12` (`100.0%`)** · `653s` | — | [`smb_ab_qwen3.6_27b.json`](./benchmarks/results/smb_ab_qwen3.6_27b.json) |
| **`gpt-oss:20b`** | Local 20B (`127.0.0.1`) | `0/12` (`0.0%`) · `388s` | **`11/12` (`91.7%`)** · `181s` | **`2.1×`** | [`smb_ab_gpt-oss_20b.json`](./benchmarks/results/smb_ab_gpt-oss_20b.json) |
| **`qwen3:8b`** | Local 8B *(Laptop-class, `127.0.0.1`)* | `2/12` (`16.7%`) · `336s` | **`10/12` (`83.3%`)** · **`96s`** | **`3.5×`** | [`smb_ab_qwen3_8b.json`](./benchmarks/results/smb_ab_qwen3_8b.json) |
| **Frontier Gemini 4 Neon** | Cloud Frontier *(Synthetic Ref.)*† | `5/12` (`41.7%`) | **`12/12` (`100.0%`)** | — | [`neon_naked`](./benchmarks/results/smb_ab_neon_naked.json) · [`neon_tools`](./benchmarks/results/smb_ab_neon_tools.json) |
| **Frontier Flash** | Cloud Fast *(Synthetic Ref.)*† | `4/12` (`33.3%`) | **`12/12` (`100.0%`)** | — | [`flash_naked`](./benchmarks/results/smb_ab_flash_naked.json) · [`flash_tools`](./benchmarks/results/smb_ab_flash_tools.json) |

*†Cloud frontier rows were evaluated on synthetic demo data via read-only CLI tools for reference only; LocalCPA's built-in `Ask` loop enforces `127.0.0.1`-only connections so live client data (`IRC § 7216`) never leaves your machine.*

**Key takeaway:** Without deterministic tools, *even frontier cloud models* only score `33%–42%` when asked to sum 4 quarters of raw bank/card CSVs, apply the 50% meals cap, and propagate Schedule C profit into 1040-ES safe-harbor math. With LocalCPA tools, **local `27B` / `35B-A3B` models match frontier models at `12/12` (`100.0%`)** — and even a laptop-class **8B local model (`qwen3:8b`) scores `83.3%`** (2× higher than a naked frontier cloud model) — completely offline and 2.1×–3.5× faster.

### 3. 16 GB Laptop Payee-Classification Check (Apple Silicon MacBook Air, Ollama)

On a standard **16 GB MacBook Air** (`benchmarks/smb_writeup_bench.py`, 257-row checking + card dataset where deterministic rules & the Merchant Pack cover routine merchants and the local LLM classifies the remaining 10 uncovered local payee groups; receipt: [`smb_writeup_apple_silicon_16gb.json`](./benchmarks/results/smb_writeup_apple_silicon_16gb.json)):

| Stock Ollama Model | RAM Footprint | Uncovered Payee Classification (`N=10` groups) | Commingled `OWNER_DRAW` Recall | Batch Runtime |
|---|---:|---:|---:|---:|
| **`qwen3:8b`** *(Recommended 16 GB all-rounder)* | `5.2 GB` | **`9/10` (`90%`)** acceptable (`7/10` strict) | `3/3` (`100%`) | `63.0s` (`10` calls) |
| **`qwen3:4b`** *(Ultra-lightweight)* | `2.5 GB` | **`10/10` (`100%`)** acceptable (`7/10` strict) | `3/3` (`100%`) | **`39.0s`** (`10` calls) |

*(Every LLM suggestion stays in `needs_review` for CPA sign-off — zero autonomous ledger posting.)*

### Why Deterministic Tools + Stock Models Beat Fine-Tuning

Before building LocalCPA, we tested our own domain fine-tunes (`14B SFT + GRPO`) against stock open-weight models (`Qwen3-14B`, `Qwen3.8-27B`) on **MMLU Professional Accounting (`N = 285`)** and a 30-case adversarial CPA/GASB/Tax stress test. Heavy fine-tuning degraded broad accounting reasoning (`87.4% → 67.0%`) and taught the model to fabricate missing inputs just to call tools. Keeping all calculations in **model-agnostic deterministic tools** lets you drop in stronger stock models and update IRS/OMB tables without retraining.

<details>
<summary>View archived MMLU-285 &amp; Red-Team-30 tables (<code>fair_8k_public_summary.json</code>)</summary>

**MMLU Professional Accounting (`N = 285` unseen CPA Qs, zero tools, `8K` budget):**

| Base Model *(Zero Tools)* | Overall Accuracy | Finished Qs | Cutoffs *(Hit 8K)* |
|---|---:|---:|---:|
| **Stock `Qwen3.8-27B` (`Q6_K`)** | **`88.4%`** (`252/285`) | `96.9%` (`252/260`) | `25` |
| **Stock `Qwen3-14B` (`Q8_0`)** | **`87.4%`** (`249/285`) | `87.7%` (`249/284`) | **`1`** |
| Fine-Tuned `14B v2` *(SFT + GRPO)* | `75.4%` (`215/285`) | `76.0%` (`215/283`) | `2` |
| Fine-Tuned `14B v3-SFT` *(12.3k rows)* | `67.0%` (`191/285`) | `67.5%` (`191/283`) | `2` |

**Directional Adversarial Stress Test — Red-Team-30 (`N = 30`, see [`benchmarks/README.md`](./benchmarks/README.md) for methodology notes):**

| Model & Mode | Core-Correct (`N=30`) | Strict Pass (`N=30`) |
|---|---:|---:|
| Stock `Qwen3.8-27B` (`Q6_K`) + LocalCPA Tools & Prompt | `29/30` (`96.7%`) | `24/30` (`80.0%`) |
| Stock `Qwen3-14B` (`Q8_0`) + LocalCPA Tools & Prompt | `27/30` (`90.0%`) | `17/30` (`56.7%`) |
| Stock `Qwen3-14B` (`Q8_0`) Naked *(no prompt/tools)* | `24/30` (`80.0%`) | `14/30` (`46.7%`) |
| Fine-Tuned `14B v2` *(SFT + GRPO)* + Tools & Prompt | `20/30` (`66.7%`) | `7/30` (`23.3%`) |
| Fine-Tuned `14B v3-SFT` *(12.3k rows)* + Tools & Prompt | `16/30` (`53.3%`) | `6/30` (`20.0%`) |

</details>

---

## What's Included (38 Deterministic Tools)

### Technical US GAAP & Bookkeeping Calculators (`10` tools)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_lease` | **ASC 842 / GASB 87** | Ordinary & annuity-due Lease Liability, ROU Asset, amortization schedule & balanced commencement JE |
| `calc_bond` | **ASC 835-30** | Effective-interest bond pricing, discount/premium amortization & Period *k* interest JE |
| `calc_asc230` | **ASC 230** | Indirect-method Net Cash Provided by Operating Activities |
| `calc_cecl` | **ASC 326 (CECL)** | AR aging expected loss schedule, required allowance & Credit Loss Expense / Recovery JE |
| `calc_asc805_ppa` | **ASC 805** | M&A Purchase Price Allocation, Goodwill vs. Bargain Purchase Gain (strictly expenses acquisition fees per `805-10-25-23`) |
| `calc_asc740_tax` | **ASC 740** | Book-to-Tax reconciliation, NOL DTAs, originating & reversing temporary diffs, valuation allowance & balanced JE |
| `calc_asc606_ssp` | **ASC 606** | Standalone Selling Price (SSP) allocation & recognized vs. contract liability (deferred revenue) JE |
| `calc_depreciation` | **ASC 360** | GAAP Straight-Line, Double-Declining Balance (with salvage floor), SYD & Units-of-Production schedules + JE |
| `calc_inventory` | **ASC 330** | Periodic FIFO/WA (LCNRV) & LIFO (Lower of Cost or Market [LCM]) COGS, Ending Inventory & write-down JE |
| `calc_payroll_je` | **IRC §§ 3101/3102(f)/3111/3301** | Gross-to-Net Employee Payroll (incl. `0.9%` Addl Medicare > `$200k` YTD) & Employer FICA/FUTA/SUTA JEs |

### GASB / Governmental Fund Accounting & Single Audit (`4` tools)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_gasb34` | **GASB 34** | Modified-Accrual Governmental Funds → Government-Wide Change in Net Position conversion bridge |
| `calc_sbita` | **GASB 96** | SBITA Subscription Liability & Asset (capitalizes initial implementation; expenses preliminary & training) |
| `calc_gasb_tax` | **GASB 33** | 60-day modified-accrual property tax Revenue, Unavailable Deferred Inflows & balanced General Fund JE |
| `calc_single_audit` | **OMB `2 CFR Part 200`** | 2024 Revision `$1,000,000` audit threshold (`§ 200.501`), Type A/B classification (`§ 200.518`), and `20%`/`40%` coverage check |

### Federal Tax Calculators (`5` tools — Verified 2025 & 2026 IRS Tables)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_tax1040` | **IRC § 1 / Form 1040** | 2025 & 2026 **ordinary-income bracket tax**, standard vs. itemized deduction & OBBBA SALT cap |
| `calc_schedule_se` | **IRS Schedule SE / Form 8959** | `92.35%` net SE earnings, `12.4%` OASDI (up to `$176.1k`/`$184.5k` cap), `2.9%` Medicare, 50% SE deduction & `0.9%` Additional Medicare |
| `calc_cap_gains` | **IRC § 1(h) / Form 8960** | 2025 & 2026 `0% / 15% / 20%` LTCG & qualified dividend stacking worksheet + `3.8%` NIIT |
| `calc_qbi_199a` | **IRC § 199A** | 2025 & 2026 OBBBA QBI deduction (`$75k`/`$150k` widened phase-in), W-2/UBIA limit, SSTB phaseout & `20%` TI cap |
| `calc_macrs` | **IRS Pub. 946 / IRC § 168** | Exact Table A-1..A-5 Half-Year (`3..20 yr`) & Mid-Quarter (`5/7 yr`, Q1–Q4) depreciation |

### Audit Tie-Outs, Anomaly Detection & Expression Evaluator (`6` tools)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_bank_recon` | **AU-C 500** | Bank-to-book cash reconciliation tie-out & balanced book adjusting JE |
| `calc_audit_sample` | **AU-C 530 (MUS)** | Monetary Unit Sampling sample size, interval, tainting projection & Upper Misstatement Limit (`ACCEPT`/`REJECT`) |
| `audit_bank_csv` | **AU-C 500 Zero-Trust** | Bank/card CSV parser with exact `opening + deposits - withdrawals == closing` tie-out & duplicate/round-dollar exception queue |
| `audit_gl_anomalies` | **AU-C 240 (JET)** | Journal Entry Testing over LocalCPA ledgers or GL CSVs: unbalanced entries, weekend postings, round-thousands, duplicates & Benford's Law chi-square |
| `check_je` | **Double-Entry Guard** | Exact `Dr == Cr` validation plus contra-asset & expense normal-balance anomaly warnings |
| `calc_expr` | **Exact Decimal AST** | Safe arithmetic evaluator supporting `pv_annuity`, `pv_factor`, `pv_lump`, `fv_lump`, `pmt_amort` (zero `eval()`) |

### Append-Only NoCRUD Ledger & GASB Budgetary Control (`11` tools)
- `ledger_init` (`gasb-municipal` | `commercial` | `schedule-c-cash`) · `ledger_post` · `ledger_reverse` · `ledger_trial_balance` · `ledger_verify_chain` · `ledger_gasb34_bridge`
- **GASB Budgetary & Encumbrance Lifecycle:** `ledger_post_budget` · `ledger_encumber` · `ledger_liquidate_encumbrance` · `ledger_budget_vs_actual`
- **Reviewable Workpaper Exports:** `ledger_export` (`beancount` | `csv` | `markdown`)

### Local Hybrid Standards RAG (`2` tools)
- `rag_search` · `rag_stats` — Pure-stdlib SQLite FTS5 BM25 + Word(1,2)-gram sublinear TF-IDF cosine similarity fused via Reciprocal Rank Fusion (RRF) with exact accounting/tax citation boosting (including IRS Schedule C Instructions, Instructions for Forms 1099-MISC/NEC, and Pub 463).

---

## Recommended Local Models (100% Offline)

| Hardware Tier | Recommended Stock Model | Launch Script | Best Fit |
|---|---|---|---|
| **Tier 0 (Any 8 GB PC/Mac)** | *None required* | `local-cpa web` | Full deterministic write-up, tie-outs, guardrails, Merchant Pack, Schedule C, 1099-NEC, `.zip` workpaper packet |
| **Tier 1 (16 GB RAM Laptop)** | `Qwen3-4B` or `Qwen3-8B` (Ollama / `llama.cpp`) | Ollama / `llama.cpp` | Stateless payee-group classification (`thinking=off`, `temperature=0`) |
| **Tier 2 (16–32 GB Apple Silicon / 16–24 GB VRAM)** | `Qwen3-14B` (`Q8_0`) | [`configs/start_local_llama.sh`](./configs/start_local_llama.sh) | Fast multi-turn `Ask` & technical GAAP/GASB/Tax (`87.4%` MMLU-285, `1/285` cutoffs) |
| **Tier 2+ (64 GB Apple Silicon / 32+ GB VRAM)** | `Qwen3.8-27B` (`Q6_K`) | [`configs/start_local_llama.sh`](./configs/start_local_llama.sh) | Deepest technical reasoning (`88.4%` MMLU-285, `29/30` archived Red-Team-30 core) |

> **Tip for multi-turn technical reasoning (Tier 2):** Run with `--n-predict 8192`, `--reasoning-preserve`, and `q8_0` KV cache (`-ctk q8_0 -ctv q8_0`). For payee-group write-up classification (`local-cpa smb classify`), LocalCPA automatically sends `thinking=off` and `temperature=0` so `4B–8B` laptop models stay fast and deterministic.

---

## Privacy & Security Architecture

- **Zero Cloud Egress & Strict Web UI Hardening:** Every calculator, SQLite ledger operation, SMB write-up action, RAG search, and browser tab executes locally. `local-cpa web` binds strictly to `127.0.0.1` (refusing non-loopback hosts without `--allow-remote-unsafe`), serves extracted static assets from `src/local_cpa/static/` under a strict CSP with **zero `'unsafe-inline'`** (`default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'`), validates `Host` and `Origin` headers, enforces `X-LocalCPA-Token` on `/api/*`, caps JSON POSTs at `1 MiB` and CSV statement uploads strictly at `25 MiB` (`text/csv` / `application/octet-stream`), and confines every SMB request via validated `workspace_slug` (never accepting raw filesystem paths over HTTP).
- **`IRC § 7216` Cloud MCP Disclosure Guard:** Cloud-backed MCP clients (`claude`, `cursor`) transmit tool outputs to third-party cloud servers and are **never** zero-egress. `local-cpa setup --client claude|cursor` blocks config writes unless `--acknowledge-cloud-egress` is explicitly passed, and `local-cpa-mcp` defaults to read-only ledger writes (`--allow-direct-post` required to enable writes).
- **Proxy-Free, Redirect-Blocked Loopback LLM Guard:** Both `/api/chat` and `classifier.py` verify DNS resolution stays strictly on loopback IPs (`127.0.0.1` / `::1`) by default, bypass `http_proxy` / `https_proxy` environment variables (`ProxyHandler({})`), and block all HTTP redirects.
- **Tamper-Evident Append-Only Ledger (Schema v2 + SMB v1 Sidecar):** On connections opened by LocalCPA (`PRAGMA recursive_triggers = ON`), SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers protect `journal_entries`, `journal_lines`, `bank_txns`, `import_batches`, `source_documents`, `entry_links`, `review_events`, `llm_runs`, finalized `recon_statements`, and `period_locks` (with `hard_lock` blocking backdated entries). `BEGIN IMMEDIATE` + `UNIQUE(prev_hash)` prevents concurrent chain forks. New ledgers are created with `0600` permissions and support keyed `hmac-sha256` via `LOCAL_CPA_HMAC_KEY`.
- **Clean Public-Domain Corpus (`17 U.S.C. § 105`):** `local-cpa rag fetch-public` fetches *only* official US Government publications (live dated eCFR `2 CFR Part 200` Subparts E & F, SEC SABs, IRS Publications & Instructions). Zero copyrighted third-party standards or exam banks.

---

## Roadmap

- [x] **v0.1.0 – v0.2.0:** 23 exact-`Decimal` US GAAP / GASB / Single Audit / Tax / Audit MUS calculators, tamper-evident Schema v2 append-only SQLite ledger with GASB encumbrances, Hybrid RAG, 38-tool hardened MCP server, and offline browser UI.
- [x] **v0.3.0 — Small Business CPA Write-Up Workbench:** Multi-client workspaces + `firm.sqlite` cross-client rules, `schedule-c-cash` chart & tax-line/deductibility map, stateful CSV intake with exact cent tie-outs & continuity checks, Guardrail detectors + bundled Open US Merchant Pack, keyboard-first Payee-Grouped Review Queue, optional stateless Local LLM classifier, zero-plug reconciliations, period locks, Schedule C Lead Sheet, Book vs. Tax P&L, Virtual-Close Balance Sheet, year-keyed 1099-NEC Worksheet (`$600` TY25 / `$2,000` TY26), 1040-ES Safe-Harbor Planner, immutable `.zip` Year-End CPA Workpaper Packet, strict-CSP static Web UI, and `IRC § 7216` MCP hardening.
- [x] **v0.4.0 — Monthly CAS & PDF Intake:** Optional MIT-licensed `pdfplumber` digital bank-statement parser, receipt drop & exact-cent matching, Direct-Method Cash Flow statement (ASC 230), and improved local 1040 tool routing.
- [x] **v0.5.0 — S-Corp / Partnership / Schedule E / Two-Step Sign-Off / Local Vision OCR / Desktop Packaging:** `s-corp-1120s`, `partnership-1065`, and `schedule-e-rental` chart templates & deterministic M-1 Tax-Line Lead Sheets (`local-cpa smb lead-sheet`), optional Preparer → Reviewer two-step sign-off (`local-cpa smb set-policy`, `smb review-signoff`), loopback-only Ollama Vision OCR for scanned PNG/JPG receipts (`local-cpa smb ocr-receipt`), and zero-bloat PyInstaller macOS/Windows desktop packaging specs ([`docs/release-packaging.md`](./docs/release-packaging.md)).

---

## Community & Contributing

Have a feature request, bank CSV format, accounting edge case, or merchant pack addition? Open a **GitHub Issue or Discussion** (see [CONTRIBUTING.md](./CONTRIBUTING.md)) — every PR is tested with `PYTHONPATH=src python3 -m unittest discover -s tests -v`.

---

## Professional, Tax & Legal Disclaimer — No Warranty & No Liability

**LocalCPA is open-source software built *for* CPAs, EAs, auditors, governmental finance officers, and accounting teams — it is NOT a licensed CPA firm and does NOT provide accounting, tax, audit, attestation, or legal advice.**

- **Provided "AS IS" — No Warranty & No Liability:** In accordance with Sections 7 and 8 of the [Apache License 2.0](./LICENSE), this software and all outputs, calculations, lead sheets, reconciliations, and AI/OCR suggestions are provided **"AS IS", WITHOUT WARRANTY OF ANY KIND**, express or implied (including merchantability, fitness for a particular purpose, accuracy, or compliance). **The authors, maintainers, and contributors accept zero liability and shall not be held liable for any direct, indirect, incidental, special, exemplary, or consequential damages** — including tax penalties, interest, audit adjustments, filing errors, misclassifications, data loss, regulatory or `IRC § 7216` compliance failures, or financial losses — arising in any way from the use of this software. You assume 100% of the risk and responsibility for verifying all outputs.
- **Complementary to Tax-Filing Software:** LocalCPA prepares tied-out books, Tax-Line Lead Sheets (Schedule C, 1120-S, 1065, Schedule E), 1099-NEC Prep Worksheets, 1040-ES Planning Worksheets, and immutable CPA workpaper binders — it is not an IRS e-filing engine.
- **Tax Calculator Scope (`calc_tax1040` & `1040-ES`):** Uses hardcoded **2025 & 2026** IRS statutory ordinary-income brackets, standard deductions, and OBBBA rules. `calc_tax1040` computes **federal ordinary-income bracket tax only** and explicitly omits the **2026 OBBBA 35%-bracket itemized-deduction benefit cap for 37%-bracket filers (IRC § 68)**, AMT, tax credits, and state/local taxes.
- **Rate Conventions:** All calculators require unambiguous decimal fractions in `[0, 1]` (e.g., `0.01` for 1%, `0.06` for 6%) or explicit percent strings (e.g., `"1%"`, `"6%"`).
- **Independent Professional Review Required:** All schedules, reconciliations, tax estimates, AI/OCR extractions, and draft journal entries must be independently verified and approved by a qualified professional before reliance or filing. Licensed under the [Apache License 2.0](./LICENSE).
