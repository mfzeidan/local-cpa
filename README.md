<div align="center">

# LocalCPA

**100% local, zero-cloud-egress deterministic accounting, US GAAP, GASB, Single Audit & Tax workbench for CPAs and local LLMs.**

[![License](https://img.shields.io/badge/License-Apache_2.0-0f4c81.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](./pyproject.toml)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero_(stdlib)-065f46.svg)](./pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-38_Typed_Tools-111827.svg)](./src/local_cpa/mcp_server.py)
[![Privacy](https://img.shields.io/badge/Privacy-100%25_Local_%7C_IRC_7216_Friendly-065f46.svg)](#privacy--security-architecture)

*Keep the math out of the AI's head. Let an untouched local LLM read, classify, explain, and draft — while exact `Decimal` calculators, a tamper-evident hash-chained ledger, and cited public-domain rules guarantee every tie-out.*

[Quickstart](#quickstart-3-easy-ways-to-use-localcpa) · [38 Tools](#whats-included-38-deterministic-tools) · [Benchmarks](#why-local-tools-beat-fine-tuning-reproducible-benchmarks) · [Local LLM Setup](#recommended-local-models-100-offline) · [Privacy](#privacy--security-architecture) · [Roadmap](#roadmap)

</div>

---

## Why LocalCPA Exists

CPAs, controllers, internal auditors, and municipal finance directors face two hard realities with AI today:

1. **Privacy & Liability (IRC § 7216):** Pasting client SSNs, K-1s, bank statements, or trial balances into consumer cloud chatbots is a non-starter for most practices.
2. **LLMs Should Never Do Mental Accounting Math:** Even frontier models hallucinate present values, drop table rows, reverse debits and credits, or fudge bank reconciliations when forced to calculate in token space.

**LocalCPA** solves both with a **zero-dependency, Apache-2.0 local workbench** that runs completely offline on your laptop, office workstation, or Mac Studio — including the **first open-source deterministic toolset for GASB governmental fund accounting and OMB `2 CFR Part 200` Single Audits**.

```mermaid
flowchart LR
    U["CPA / Controller / Auditor"] --> UI["Browser UI (local-cpa web)<br/>or MCP Client (Claude / Cursor / omp)"]
    UI --> LLM["Untouched Local LLM<br/>Qwen3-14B / Qwen3.8-27B<br/>(127.0.0.1 only)"]
    LLM <-->|38 Typed Tools| MCP["LocalCPA Engine (Zero Cloud Egress)"]
    MCP --> C["23 Exact Decimal Calculators<br/>US GAAP · GASB · Single Audit · Tax · Audit MUS"]
    MCP --> L["Append-Only SQLite Ledger & Audit Intake<br/>Integer Cents · Hash Chain · Encumbrances · CSV/JET"]
    MCP --> R["Local Hybrid Standards RAG<br/>BM25 + Bigram TF-IDF RRF"]
    L --> W["Git-Diffable Workpapers<br/>Beancount · CSV · Markdown TB"]
```

---

## Quickstart (3 Easy Ways to Use LocalCPA)

Install once — **zero third-party Python packages required**:

```bash
git clone https://github.com/mfzeidan/local-cpa.git
cd local-cpa
pip install -e .
# Optional: add PyMuPDF only if you want to ingest IRS PDF publications locally
# pip install -e '.[pdf]'
```

### Option 1 — Offline Browser App *(Easiest for CPAs & Non-Developers)*

```bash
local-cpa web
```

Opens **`http://127.0.0.1:8742`** locally with **zero external CDN calls** (works even with Wi-Fi turned off):
- **Calculators tab:** Point-and-click all 23 exact-`Decimal` US GAAP, GASB, Single Audit, Audit MUS, Inventory, Payroll, and Federal Tax calculators with balanced journal entry tie-outs.
- **Append-Only Ledger tab:** Initialize Commercial GAAP or GASB Municipal books, post balanced entries, verify the SHA-256 / HMAC audit hash chain, and export **Beancount**, **CSV**, or **Markdown Trial Balance** workpapers in one click.
- **Standards Search tab:** Local Hybrid BM25 + TF-IDF search over public-domain OMB `2 CFR Part 200`, SEC SABs, and IRS Publications.
- **Private Local AI Chat tab:** Auto-detects `llama.cpp`, `Ollama`, or `LM Studio` strictly on `127.0.0.1` and runs automatic multi-turn deterministic tool calls with full JSON proof traces.

### Option 2 — 1-Command MCP Setup *(Claude Desktop, Cursor, `omp`, or Any MCP Client)*

```bash
# Auto-detects path, backs up your existing config (.bak), and wires all 38 MCP tools:
local-cpa setup --client claude   # supported: claude | cursor | omp | print

# Verify installation, hash chain, RAG index, and running local LLM servers:
local-cpa doctor
```

LocalCPA also exposes its battle-tested CPA system prompt (`cpa_workbench_prompt`) directly via MCP `prompts/get` — enforcing zero mental math, mandatory `check_je` tie-outs, authoritative citations, and strict missing-data abstention. *(Use `--client print` for any other MCP-compatible client.)*

### Option 3 — Scriptable CLI *(Month-End Pipelines & Audit Automation)*

```bash
# 1. OMB 2 CFR Part 200 (2024 Revision) Single Audit Type A/B & coverage check
local-cpa calc run calc_single_audit \
  --json '{"total_federal_awards": 30000000, "low_risk_auditee": true}'

# 2. GASB 34 Governmental Funds -> Government-Wide Net Position bridge
local-cpa calc run calc_gasb34 \
  --json '{"fund_change": 125000, "cap_outlay": 480000, "depr": 190000, "bond_proceeds": 300000, "principal_repaid": 85000}'

# 3. Append-Only GASB Municipal Ledger + Budgetary Encumbrances + Git-Diffable Export
local-cpa ledger init --template gasb-municipal
local-cpa ledger budget --date 2026-07-01 --fund GF --est-rev 5000000 --approp 4800000
local-cpa ledger encumber --date 2026-07-15 --fund GF --amount 120000 --po PO-2026-01 --desc "Dump Truck"
local-cpa ledger liquidate --date 2026-08-01 --fund GF --encumbered 120000 --actual 115000 --exp-acct 5800 --po PO-2026-01 --desc "Dump Truck Delivered"
local-cpa ledger budget-vs-actual --fund GF
local-cpa ledger verify-chain
local-cpa ledger export --format beancount --fund GF

# 4. Pull 100% public-domain US Gov standards (2 CFR 200 Subparts E & F + SEC SABs; zero extra deps)
local-cpa rag fetch-public --html-only
local-cpa rag search "2 CFR 200.501 Single Audit threshold"
```

---

## Why Local Tools Beat Fine-Tuning (Reproducible Benchmarks)

> **Reproduce It Yourself:** All 30 original adversarial CPA/GASB/Tax traps and archived JSON receipts are bundled in [`benchmarks/red_team_30.py`](./benchmarks/red_team_30.py), [`benchmarks/README.md`](./benchmarks/README.md), and [`benchmarks/results/fair_8k_public_summary.json`](./benchmarks/results/fair_8k_public_summary.json).

Before building LocalCPA, we evaluated untouched open-weight models (`Qwen3-14B`, `Qwen3.8-27B`) against our own domain fine-tunes (`v2`, `v3-SFT`) under an `8,192`-token output budget (RTX PRO 4500 Blackwell, `llama.cpp`):

**1. Base-Model Reasoning — MMLU Professional Accounting (`N = 285` unseen CPA Qs, zero tools):**

| Base Model *(Zero Tools)* | Overall Accuracy | Finished Qs | Cutoffs *(Hit 8K)* |
|---|---:|---:|---:|
| **Stock `Qwen3.8-27B` (`Q6_K`)** | **`88.4%`** (`252/285`) | `96.9%` (`252/260`) | `25` |
| **Stock `Qwen3-14B` (`Q8_0`)** | **`87.4%`** (`249/285`) | `87.7%` (`249/284`) | **`1`** |
| Fine-Tuned `14B v2` *(SFT + GRPO)* | `75.4%` (`215/285`) | `76.0%` (`215/283`) | `2` |
| Fine-Tuned `14B v3-SFT` *(12.3k rows)* | `67.0%` (`191/285`) | `67.5%` (`191/283`) | `2` |

**2. Directional Adversarial Stress Test — Hand-Written Red-Team-30 (`N = 30`):**

| Model & Mode | Core-Correct (`N=30`) | Strict Pass (`N=30`) |
|---|---:|---:|
| Stock `Qwen3.8-27B` (`Q6_K`) + LocalCPA Tools & Prompt | `29/30` (`96.7%`) | `24/30` (`80.0%`) |
| Stock `Qwen3-14B` (`Q8_0`) + LocalCPA Tools & Prompt | `27/30` (`90.0%`) | `17/30` (`56.7%`) |
| Stock `Qwen3-14B` (`Q8_0`) Naked *(no prompt/tools)* | `24/30` (`80.0%`) | `14/30` (`46.7%`) |
| Fine-Tuned `14B v2` *(SFT + GRPO)* + Tools & Prompt | `20/30` (`66.7%`) | `7/30` (`23.3%`) |
| Fine-Tuned `14B v3-SFT` *(12.3k rows)* + Tools & Prompt | `16/30` (`53.3%`) | `6/30` (`20.0%`) |

**What this showed (and honest caveats):**
- **Heavy template fine-tuning eroded broad CPA reasoning (`87.4% → 67.0%` on MMLU-285) and taught the model to fabricate missing inputs just to call tools** (dropping `v3-SFT` to `6/30` strict on Red-Team-30).
- Keeping calculations in **model-agnostic deterministic tools** lets you adopt stronger stock models and update IRS/OMB tables without retraining.
- *Methodological note:* Red-Team-30 (`N = 30`) is a directional stress test (not statistically powered for small deltas like `27/30` vs. `24/30`, `p = 0.47`). In the archived runs above, tools mode also included the LocalCPA system prompt (which previously listed missing-input examples) at `4K` tokens while naked mode used no prompt at `8K` tokens; `benchmarks/red_team_30.py` and `cpa_system_prompt.md` have now been updated to use an identical generic system prompt and `8K` budget in both `--naked` and `--with-tools` modes (see [`benchmarks/README.md`](./benchmarks/README.md)).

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
- `ledger_init` · `ledger_post` · `ledger_reverse` · `ledger_trial_balance` · `ledger_verify_chain` · `ledger_gasb34_bridge`
- **GASB Budgetary & Encumbrance Lifecycle:** `ledger_post_budget` · `ledger_encumber` · `ledger_liquidate_encumbrance` · `ledger_budget_vs_actual`
- **Reviewable Workpaper Exports:** `ledger_export` (`beancount` | `csv` | `markdown`)

### Local Hybrid Standards RAG (`2` tools)
- `rag_search` · `rag_stats` — Pure-stdlib SQLite FTS5 BM25 + Word(1,2)-gram sublinear TF-IDF cosine similarity fused via Reciprocal Rank Fusion (RRF) with exact accounting/tax citation boosting.

---

## Recommended Local Models (100% Offline)

| Hardware Tier | Recommended Stock Model | Launch Script | Observed Trade-Offs (Base Model, `8K` Cap) |
|---|---|---|---|
| **16–24 GB VRAM** or **Apple Silicon 16–32 GB** | `Qwen3-14B` (`Q8_0`) | [`configs/start_local_llama.sh`](./configs/start_local_llama.sh) | Fast, `87.4%` overall MMLU-285, virtually zero cutoffs (`1/285`) |
| **32+ GB VRAM** or **Apple Silicon 64+ GB** | `Qwen3.8-27B` (`Q6_K`) | [`configs/start_local_llama.sh`](./configs/start_local_llama.sh) | `88.4%` overall MMLU-285 (`25` cutoffs at `8K`; `96.9%` on 260 finished Qs), `29/30` archived Red-Team-30 core |

> **Tip:** Always run with `--n-predict 8192`, `--reasoning-preserve`, and `q8_0` KV cache (`-ctk q8_0 -ctv q8_0`). Tight `1K–2K` output caps artificially cut off reasoning models mid-thought.

---

## Privacy & Security Architecture

- **Zero Cloud Egress & Strict Web UI Hardening:** Every calculator, SQLite ledger operation, RAG search, and browser tab executes locally. `local-cpa web` binds strictly to `127.0.0.1` (refusing non-loopback hosts without `--allow-remote-unsafe`), validates `Host` and `Origin` headers (blocking browser CSRF and DNS rebinding), requires `Content-Type: application/json`, injects a per-session random `X-LocalCPA-Token` (defending against browser cross-origin attacks; local processes running as the same OS user already have filesystem access to `~/.local-cpa`), and keeps AI chat **read-only by default** (ledger writes require explicit opt-in).
- **Proxy-Free, Redirect-Blocked Loopback LLM Guard:** `local-cpa web`'s `/api/chat` client verifies DNS resolution stays strictly on loopback IPs (`127.0.0.1` / `::1`), bypasses `http_proxy` / `https_proxy` environment variables (`ProxyHandler({})`), and blocks all HTTP redirects.
- **Confined MCP Paths & Read-Only Queries:** MCP `db_path` arguments are confined strictly inside `LOCAL_CPA_HOME` (`~/.local-cpa`), new ledger DBs are created with `0600` permissions, `ledger_init` refuses to write into a RAG index DB, and read-only ledger tools open SQLite in `mode=ro`.
- **Tamper-Evident Append-Only Ledger (Schema v2):** On connections opened by LocalCPA (`PRAGMA recursive_triggers = ON`), SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers block plain updates/deletes and `INSERT OR REPLACE` across entries, lines, used accounts/funds, and locked metadata; `BEGIN IMMEDIATE` + `UNIQUE(prev_hash)` prevents concurrent chain forks. Schema v2 binds `chain_mode` (`sha256` or keyed `hmac-sha256` via `LOCAL_CPA_HMAC_KEY`) and hashes entry metadata + fund/account types into every entry. *(Security boundary: direct raw `sqlite3` CLI access with default pragmas can bypass SQLite triggers, and an unkeyed local SQLite file or tail truncation cannot be detected without an external anchor — use `LOCAL_CPA_HMAC_KEY` and Git-committed Beancount exports for external tamper detection.)*
- **Clean Public-Domain Corpus (`17 U.S.C. § 105`):** `local-cpa rag fetch-public` fetches *only* official US Government publications (live dated eCFR `2 CFR Part 200` Subparts E & F, SEC SABs, IRS Publications). Zero copyrighted third-party standards or exam banks.

---

## Roadmap

- [x] **v0.1.0:** 17 exact-`Decimal` US GAAP / GASB / Single Audit / Tax calculators (strict decimal-or-percent rate parsing), tamper-evident append-only SQLite ledger with GASB encumbrances & formula-safe CSV/Beancount/Markdown exports, Hybrid RAG, 30-tool hardened MCP server, `local-cpa setup` / `doctor`, and security-hardened offline browser UI (`local-cpa web`).
- [ ] **v0.2.0 — Reproducible Benchmarks, Full 1040 Engine & Local PDF Intake:** Add reproducible `benchmarks/` scripts, expand `calc_tax1040` with Schedule SE / LTCG / NIIT / credits for `TaxCalcBench`, and add local `pdfplumber` + IBM `Docling` bank-statement & invoice parsing with zero-trust tie-outs and human-review exception queues.
- [ ] **v0.3.0 — Open GASB & Audit Benchmark (`GASB-Bench`):** Publish the first public-domain governmental fund-accounting & Single Audit LLM benchmark built on official open municipal ledgers (`MA CTHRU`, `DataSF`, `Checkbook L.A.`, `GSA FAC`) alongside `FinancialAuditBench`.

---

## Community & Contributing

Have a feature request, accounting edge case, or new calculator idea? Open a **GitHub Issue or Discussion** (see [CONTRIBUTING.md](./CONTRIBUTING.md)) — every PR is tested with `python -m unittest discover -s tests -v`.

---

## Professional, Tax & Legal Disclaimer

**LocalCPA is open-source software built *for* CPAs, auditors, governmental finance officers, and accounting teams — it is NOT a licensed CPA firm and does NOT provide accounting, tax, audit, attestation, or legal advice.**

- **Tax Calculator Scope (`calc_tax1040`):** Uses hardcoded **2025 & 2026** IRS statutory ordinary-income brackets, standard deductions, and OBBBA SALT cap rules. It computes **federal ordinary-income bracket tax only** and explicitly omits the **2026 OBBBA 35%-bracket itemized-deduction benefit cap for 37%-bracket filers (IRC § 68)**, AMT, tax credits, and state/local taxes (use `calc_schedule_se`, `calc_cap_gains`, and `calc_qbi_199a` separately for SE tax, LTCG/NIIT, and QBI).
- **Rate Conventions:** All calculators require unambiguous decimal fractions in `[0, 1]` (e.g., `0.01` for 1%, `0.06` for 6%) or explicit percent strings (e.g., `"1%"`, `"6%"`).
- All schedules, reconciliations, tax estimates, and draft journal entries must be independently reviewed and approved by a qualified professional before reliance or filing. Licensed under the [Apache License 2.0](./LICENSE).
