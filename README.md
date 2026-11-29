<div align="center">

# LocalCPA

**100% local, zero-cloud-egress deterministic accounting, US GAAP, GASB, Single Audit & Tax workbench for CPAs and local LLMs.**

[![License](https://img.shields.io/badge/License-Apache_2.0-0f4c81.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](./pyproject.toml)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero_(stdlib)-065f46.svg)](./pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-30_Typed_Tools-111827.svg)](./src/local_cpa/mcp_server.py)
[![Privacy](https://img.shields.io/badge/Privacy-100%25_Local_%7C_IRC_7216_Friendly-065f46.svg)](#privacy--security-architecture)

*Keep the math out of the AI's head. Let an untouched local LLM read, classify, explain, and draft — while exact `Decimal` calculators, an immutable hash-chained ledger, and cited public-domain rules guarantee every tie-out.*

[Quickstart](#quickstart-3-easy-ways-to-use-localcpa) · [30 Tools](#whats-included-30-deterministic-tools) · [Benchmarks](#why-local-tools-beat-fine-tuning-fair-8k-benchmarks) · [Local LLM Setup](#recommended-local-models-100-offline) · [Privacy](#privacy--security-architecture) · [Roadmap](#roadmap)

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
    LLM <-->|30 Typed Tools| MCP["LocalCPA Engine (Zero Cloud Egress)"]
    MCP --> C["17 Exact Decimal Calculators<br/>US GAAP · GASB · Single Audit · 1040"]
    MCP --> L["Immutable NoCRUD SQLite Ledger<br/>Integer Cents · SHA-256 Chain · Encumbrances"]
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
- **Calculators tab:** Point-and-click all 17 exact-`Decimal` US GAAP, GASB, Single Audit, and Form 1040 calculators with balanced journal entry tie-outs.
- **Immutable Ledger tab:** Initialize Commercial GAAP or GASB Municipal books, post balanced entries, verify the SHA-256 audit hash chain, and export **Beancount**, **CSV**, or **Markdown Trial Balance** workpapers in one click.
- **Standards Search tab:** Local Hybrid BM25 + TF-IDF search over public-domain OMB `2 CFR Part 200`, SEC SABs, and IRS Publications.
- **Private Local AI Chat tab:** Auto-detects `llama.cpp`, `Ollama`, or `LM Studio` strictly on `127.0.0.1` and runs automatic multi-turn deterministic tool calls with full JSON proof traces.

### Option 2 — 1-Command MCP Setup *(Claude Desktop, Cursor, `omp`, `OpenCode`)*

```bash
# Auto-detects path, backs up your existing config (.bak), and wires all 30 MCP tools:
local-cpa setup --client claude   # or: cursor | omp | print

# Verify installation, hash chain, RAG index, and running local LLM servers:
local-cpa doctor
```

LocalCPA also exposes its battle-tested CPA system prompt (`cpa_workbench_prompt`) directly via MCP `prompts/get` — enforcing zero mental math, mandatory `check_je` tie-outs, authoritative citations, and strict missing-data abstention.

### Option 3 — Scriptable CLI *(Month-End Pipelines & Audit Automation)*

```bash
# 1. OMB 2 CFR Part 200 (2024 Revision) Single Audit Type A/B & coverage check
local-cpa calc run calc_single_audit \
  --json '{"total_federal_awards": 30000000, "low_risk_auditee": true}'

# 2. GASB 34 Governmental Funds -> Government-Wide Net Position bridge
local-cpa calc run calc_gasb34 \
  --json '{"fund_change": 125000, "cap_outlay": 480000, "depr": 190000, "bond_proceeds": 300000, "principal_repaid": 85000}'

# 3. Immutable GASB Municipal Ledger + Budgetary Encumbrances + Git-Diffable Export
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

## Why Local Tools Beat Fine-Tuning (Fair `8K` Benchmarks)

Before building LocalCPA, we ran a controlled **Fair `8K` No-Cutoff Truth Showdown** comparing untouched stock open-weight models (`Qwen3-14B`, `Qwen3.8-27B`) against our own domain fine-tunes (`v2`, `v3-SFT`) under an unrestricted 8,192-token thinking budget with strict side-checked journal entry verifiers:

| Benchmark | Stock `Qwen3.8-27B` + LocalCPA Tools | Stock `Qwen3-14B` + LocalCPA Tools | Fine-Tuned `14B v2` *(SFT+GRPO)* | Fine-Tuned `14B v3-SFT` *(12.3k rows)* |
|---|---|---|---|---|
| **MMLU Prof. Accounting** *(285 unseen CPA Qs)* | **`88.4%`** *(`96.9%` on finished Qs!)* | **`87.4%`** *(only `1` cutoff!)* | `75.4%` *(-12.0 pts)* | `67.0%` *(-20.4 pts)* |
| **Hand-Written Red-Team-30** *(Core / Strict)* | **`96.7%` (`29/30`) / `80.0%` (`24/30`)** | **`90.0%` (`27/30`) / `56.7%` (`17/30`)** | `66.7%` / `23.3%` | `53.3%` / `20.0%` |
| **Offline Real-World CPE-390** *(Open Hybrid)* | *(In progress)* | **`91.3%` (`356/390`)** | `90.5%` (`353/390`) | `86.7%` (`338/390`) |

**What this proved:**
- Heavy template fine-tuning **eroded general CPA reasoning** (`87.4% → 67.0%`) and caused the model to **fabricate missing inputs** just to call tools.
- Untouched **Stock `Qwen3.8-27B` + LocalCPA tools** scored **`6/6 (100%)`** on missing-info traps (refusing to guess!) and **`29/30 (96.7%)`** core-correct on adversarial CPA traps.
- Keeping the intelligence in **model-agnostic deterministic tools** means you never have to retrain when tax brackets change or when a stronger open-weight model drops next month.

---

## What's Included (30 Deterministic Tools)

### Technical US GAAP Calculators (`8` tools)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_lease` | **ASC 842 / GASB 87** | Ordinary & annuity-due Lease Liability, ROU Asset, amortization schedule & balanced commencement JE |
| `calc_bond` | **ASC 835-30** | Effective-interest bond pricing, discount/premium amortization & Period *k* interest JE |
| `calc_asc230` | **ASC 230** | Indirect-method Net Cash Provided by Operating Activities |
| `calc_cecl` | **ASC 326 (CECL)** | AR aging expected loss schedule, required allowance & Credit Loss Expense / Recovery JE |
| `calc_asc805_ppa` | **ASC 805** | M&A Purchase Price Allocation, Goodwill vs. Bargain Purchase Gain (strictly expenses acquisition fees per `805-10-25-23`) |
| `calc_asc740_tax` | **ASC 740** | Book-to-Tax reconciliation, Current & Deferred Tax (`DTA`/`DTL`), ETR tie-out & JE |
| `calc_asc606_ssp` | **ASC 606** | Standalone Selling Price (SSP) allocation & recognized vs. contract liability (deferred revenue) JE |
| `calc_depreciation` | **ASC 360** | GAAP Straight-Line, Double-Declining Balance (with salvage floor), SYD & Units-of-Production schedules + JE |

### GASB / Governmental Fund Accounting & Single Audit (`4` tools)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_gasb34` | **GASB 34** | Modified-Accrual Governmental Funds → Government-Wide Change in Net Position conversion bridge |
| `calc_sbita` | **GASB 96** | SBITA Subscription Liability & Asset (capitalizes initial implementation; expenses preliminary & training) |
| `calc_gasb_tax` | **GASB 33** | 60-day modified-accrual property tax Revenue, Unavailable Deferred Inflows & balanced General Fund JE |
| `calc_single_audit` | **OMB `2 CFR Part 200`** | 2024 Revision `$1,000,000` audit threshold (`§ 200.501`), Type A/B classification (`§ 200.518`), and `20%`/`40%` coverage check |

### Federal Tax, Audit Tie-Outs & Expression Evaluator (`5` tools)
| Tool | Standard | What It Computes |
|---|---|---|
| `calc_tax1040` | **IRC § 1 / Form 1040** | 2025 & 2026 brackets, standard vs. itemized deductions & OBBBA SALT cap/phaseout |
| `calc_macrs` | **IRS Pub. 946 / IRC § 168** | Exact Table A-1..A-5 Half-Year (`3..20 yr`) & Mid-Quarter (`5/7 yr`, Q1–Q4) depreciation |
| `calc_bank_recon` | **AU-C 500** | Bank-to-book cash reconciliation tie-out & balanced book adjusting JE |
| `check_je` | **Double-Entry Guard** | Exact `Dr == Cr` validation plus contra-asset & expense normal-balance anomaly warnings |
| `calc_expr` | **Exact Decimal AST** | Safe arithmetic evaluator supporting `pv_annuity`, `pv_factor`, `pv_lump`, `fv_lump`, `pmt_amort` (zero `eval()`) |

### Immutable NoCRUD Ledger & GASB Budgetary Control (`11` tools)
- `ledger_init` · `ledger_post` · `ledger_reverse` · `ledger_trial_balance` · `ledger_verify_chain` · `ledger_gasb34_bridge`
- **GASB Budgetary & Encumbrance Lifecycle:** `ledger_post_budget` · `ledger_encumber` · `ledger_liquidate_encumbrance` · `ledger_budget_vs_actual`
- **Reviewable Workpaper Exports:** `ledger_export` (`beancount` | `csv` | `markdown`)

### Local Hybrid Standards RAG (`2` tools)
- `rag_search` · `rag_stats` — Pure-stdlib SQLite FTS5 BM25 + Word(1,2)-gram sublinear TF-IDF cosine similarity fused via Reciprocal Rank Fusion (RRF) with exact accounting/tax citation boosting.

---

## Recommended Local Models (100% Offline)

| Hardware Tier | Recommended Stock Model | Launch Script | Why It Works |
|---|---|---|---|
| **16–24 GB VRAM** or **Apple Silicon 16–32 GB** | `Qwen3-14B` (`Q8_0`) | [`configs/start_local_llama.sh`](./configs/start_local_llama.sh) | Fast, `87.4%` MMLU-285, `91.3%` Open CPE-390, virtually zero cutoffs (`1/285`) |
| **32+ GB VRAM** or **Apple Silicon 64+ GB** | `Qwen3.8-27B` (`Q6_K`) | [`configs/start_local_llama.sh`](./configs/start_local_llama.sh) | **`96.9%`** finished MMLU-285, **`96.7%`** Red-Team-30 w/ tools, `6/6` missing-info restraint |

> **Tip:** Always run with `--n-predict 8192`, `--reasoning-preserve`, and `q8_0` KV cache (`-ctk q8_0 -ctv q8_0`). Tight `1K–2K` output caps artificially cut off reasoning models mid-thought.

---

## Privacy & Security Architecture

- **Zero Cloud Egress:** Every calculator, SQLite ledger operation, RAG search, and browser tab executes 100% locally.
- **Strict Loopback LLM Guard:** `local-cpa web`'s `/api/chat` proxy strictly rejects any non-loopback endpoint (`127.0.0.1` / `localhost` / `::1` only), preventing accidental data leakage to external APIs.
- **NoCRUD Audit Immutability:** SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers make `journal_entries` and `journal_lines` strictly append-only; corrections require reversing entries and every entry is chained via SHA-256.
- **Clean Public-Domain Corpus (`17 U.S.C. § 105`):** `local-cpa rag fetch-public` fetches *only* official US Government publications (live dated eCFR `2 CFR Part 200`, SEC SABs, IRS Publications). Zero copyrighted third-party standards or exam banks.

---

## Roadmap

- [x] **v0.1.0:** 17 exact-`Decimal` US GAAP / GASB / Single Audit / Tax calculators, immutable NoCRUD SQLite ledger with GASB encumbrances & Beancount/CSV/Markdown exports, Hybrid RAG, 30-tool MCP server, `local-cpa setup` / `doctor`, and zero-dependency offline browser UI (`local-cpa web`).
- [ ] **v0.2.0 — Local PDF-to-Workpaper Intake:** `pdfplumber` + IBM `Docling` bank statement & invoice parser with zero-trust math tie-outs (`opening + deposits - withdrawals == closing`), clickable PDF bounding-box citations, and a confidence-gated human-review exception queue.
- [ ] **v0.3.0 — Open GASB & Audit Benchmark:** The first public-domain governmental fund-accounting & Single Audit LLM benchmark built on official open municipal ledgers (`MA CTHRU`, `DataSF`, `Checkbook L.A.`, `GSA FAC`) + evaluations on `TaxCalcBench` and `FinancialAuditBench`.

---

## Community & Contributing

Have a feature request, accounting edge case, or new calculator idea? Open a **GitHub Issue or Discussion** (see [CONTRIBUTING.md](./CONTRIBUTING.md)) — every PR is tested with `python -m unittest discover -s tests -v`.

---

## Professional & Legal Disclaimer

**LocalCPA is open-source software built *for* CPAs, auditors, governmental finance officers, and accounting teams — it is NOT a licensed CPA firm and does NOT provide accounting, tax, audit, attestation, or legal advice.** All schedules, reconciliations, and draft journal entries must be independently reviewed and approved by a qualified professional. Licensed under the [Apache License 2.0](./LICENSE).
