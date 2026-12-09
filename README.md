<!-- mcp-name: io.github.mfzeidan/localcpa -->
<div align="center">

# LocalCPA

### The 100% Local, `IRC § 7216`-Safe Write-Up, Audit & Tax-Planning Workbench for CPAs

[![PyPI](https://img.shields.io/pypi/v/localcpa?color=0f4c81)](https://pypi.org/project/localcpa/)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-io.github.mfzeidan%2Flocalcpa-0f4c81.svg)](https://registry.modelcontextprotocol.io/v0.1/servers?search=localcpa)
[![License](https://img.shields.io/badge/License-Apache_2.0-0f4c81.svg)](https://github.com/mfzeidan/localcpa/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](https://github.com/mfzeidan/localcpa/blob/main/pyproject.toml)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero_(stdlib)-065f46.svg)](https://github.com/mfzeidan/localcpa/blob/main/pyproject.toml)
[![Tools](https://img.shields.io/badge/Deterministic_Tools-45_Core_+_25_SMB_(70_Total)-111827.svg)](#45-core-deterministic-tools)
[![Privacy](https://img.shields.io/badge/Privacy-100%25_Local_%7C_IRC_7216_Safe-065f46.svg)](#privacy--security-architecture)

*Turn messy client bank & card statements into reconciled, tied-out, tax-mapped workpaper binders on `127.0.0.1` — with zero cloud disclosure, zero third-party dependencies, and zero per-client SaaS fees.*

</div>

https://github.com/user-attachments/assets/85a6a239-8728-4427-8a63-b810dc8a09a6

<div align="center">

<sub><b>72-Second Explainer (with audio)</b> · Zero cloud egress · Exact integer-cent math · <code>12/12 (100%)</code> local Qwen4 benchmark · Zero-Screen Grok Bot MCP</sub>

<br />

[30-Second Quickstart](#30-second-quickstart) · [Zero-Screen Agent Mode (Grok Bot / MCP)](#zero-screen-agent-mode-grok-bot-claude-code--mcp) · [How It Works](#how-it-works-statements-in--signed-workpaper-binder-out) · [Benchmarks](#reproducible-benchmarks-26--99-across-8-local-models--external-close-evals) · [45 Core / 70 Total Tools](#45-core-deterministic-tools) · [How LocalCPA Compares](#how-localcpa-compares) · [FAQ](#frequently-asked-questions) · [Privacy & IRC § 7216](#privacy--security-architecture)

</div>

---

## Why CPAs & Finance Teams Use LocalCPA

1. **Zero Cloud Disclosure (`IRC § 7216`-Safe by Architecture):** Under `Treas. Reg. § 301.7216-1(b)(5)`, sending identifiable client Tax Return Information (bank statements, K-1s, SSNs, trial balances) to *any* third-party cloud LLM API triggers standalone written taxpayer consent (`Rev. Proc. 2013-14`). LocalCPA runs strictly on `127.0.0.1` with isolated per-client SQLite files (`0600` permissions) — **zero bytes ever leave your machine**.
2. **Keep the Math Out of the AI's Head:** Even frontier cloud LLMs score just **`33%–42%`** when asked to reconcile raw bank/card CSVs and propagate Schedule C profit into 1040-ES math. With LocalCPA's **45 core + 25 SMB (70 total) exact-`Decimal` / integer-cent tools**, local open-weight models hit **`12/12 (100.0%)`** — completely offline and `1.4×–9.2×` faster.
3. **Small Business Write-Up + Institutional GASB & Single Audit in One Workbench:** Pairs a full catch-up & monthly CAS workbench (**Schedule C, S-Corp `1120-S`, Partnership `1065`, and `Schedule E`**) with the **only open-source deterministic toolset for GASB governmental fund accounting and OMB `2 CFR Part 200` Single Audits**.

### Who It's For / What It's Not

- **Who it's for:** CPAs, EAs, bookkeepers, auditors, and small-business owners who want **cash-basis catch-up & monthly write-up**, exact **`$0.00` statement tie-outs**, CPA review guardrails, immutable **year-end workpaper binders (`.zip`)**, GASB/Single Audit tooling, and **zero-screen MCP agent mode** — all 100% local on `127.0.0.1`.
- **What it's not:** LocalCPA is **not** a QuickBooks Online clone — it intentionally does **not** include live Plaid/OAuth bank feeds, customer invoicing/AR, bill-pay/AP, payroll filing, or direct IRS e-filing. It prepares clean, tied-out books and tax-line lead sheets ready to key into Drake, Lacerte, ProConnect, UltraTax, or open tax-filing engines.

---

## 30-Second Quickstart

**Zero third-party Python packages required.** Runs out of the box on Python `3.10+` via [PyPI](https://pypi.org/project/localcpa/) or the [Official MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers?search=localcpa) (`io.github.mfzeidan/localcpa`):

```bash
# Instant launch (zero repo clone, zero venv):
uvx localcpa web

# Or install via pip / pipx:
pip install localcpa && localcpa web

# Or run directly as a 70-tool stdio MCP server (Claude Code / Cursor / Codex / OpenClaw):
uvx localcpa mcp --profile full
```

> **From-source / strictly offline execution:** Clone [`https://github.com/mfzeidan/localcpa`](https://github.com/mfzeidan/localcpa) (`localcpa`; both `localcpa` and `local-cpa` are installed as CLI entrypoints) and run `PYTHONPATH=src python3 -m local_cpa web` directly with zero build tools — and run the full zero-install test suite with `PYTHONPATH=src python3 -m unittest discover -s tests -v`.

Opens **`http://127.0.0.1:8742`** offline (strict CSP, zero external CDNs). Click **Load Sample Client (Apex Plumbing Demo)** (or run `localcpa smb seed-demo`) to load 12 months of `$0.00`-tied-out Schedule C statements **plus a small set of intentional open exceptions (`needs_review`, `ask_client`, and a missing W-9)** so you can test the review queue, CPA guardrails, and 1099-NEC chase list immediately.

> **Optional extras:** `pip install 'localcpa[pdf-intake]'` adds MIT-licensed `pdfplumber` for digital bank-statement PDF parsing (`localcpa smb import-pdf`). `pip install 'localcpa[pdf]'` adds `pymupdf` (AGPL-3.0) for local IRS/standards PDF ingestion (`localcpa rag`). macOS/Windows desktop packaging specs live in [`docs/release-packaging.md`](https://github.com/mfzeidan/localcpa/blob/main/docs/release-packaging.md).

### Zero-Screen Agent Mode (Grok Bot, Claude Code & MCP)

Don't want accounting screens at all? Run LocalCPA headlessly over **Streamable HTTP MCP** (for **Grok Bot** / **Grok Build CLI**) or **stdio MCP** (for **Claude Code / Cursor / VS Code / Codex / OpenWorker**) — your agent pulls bank/Stripe feeds (`smb_import_feed`), attaches and auto-matches email PDF receipts (`smb_attach_receipt`), pings you in chat only for exceptions, reconciles to `$0.00`, and exports a SHA-256-manifested CPA `.zip` binder:

[![Install in Cursor](https://img.shields.io/badge/Cursor-Install_MCP-000000?style=flat-square)](https://cursor.com/install-mcp?name=localcpa&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJsb2NhbGNwYSIsIm1jcCIsIi0tcHJvZmlsZSIsImZ1bGwiXX0%3D)
[![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_MCP-0098FF?style=flat-square)](https://vscode.dev/redirect/mcp/install?name=localcpa&config=%7B%22name%22%3A%22localcpa%22%2C%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22localcpa%22%2C%22mcp%22%2C%22--profile%22%2C%22full%22%5D%7D)

```bash
# Claude Code plugin (installs the stdio MCP server + both CPA agent skills in one step):
/plugin install localcpa --marketplace mfzeidan/localcpa

# Cross-agent skills (Claude Code, Cursor, Codex, Windsurf, OpenClaw via skills.sh):
npx skills add mfzeidan/localcpa

# Streamable HTTP MCP on 127.0.0.1 (auto-generates a 256-bit Bearer token; draft-only unless --allow-direct-post):
localcpa mcp --transport http --port 8743 --profile smb-agent

# Connect from Grok Build CLI / Grok Bot using the printed Bearer token:
grok mcp add --transport http --header "Authorization: Bearer <token>" localcpa http://127.0.0.1:8743/mcp
```

> **`IRC § 7216` Note:** Business owners closing *their own* books can pair LocalCPA with any agent. Paid tax preparers / CPA firms handling *client* Tax Return Information must keep inference on `127.0.0.1` (Ollama / `llama.cpp`) for zero-consent compliance, or obtain standalone written taxpayer consent (`Rev. Proc. 2013-14`) before connecting a cloud LLM. Full setup, Bearer auth, stdio JSON config, and headless CLI reference live in [`docs/zero-screen-agent-mode.md`](https://github.com/mfzeidan/localcpa/blob/main/docs/zero-screen-agent-mode.md) and [`skills/local-cpa-agent/SKILL.md`](https://github.com/mfzeidan/localcpa/blob/main/skills/local-cpa-agent/SKILL.md).

---

## How It Works: Statements In → Signed Workpaper Binder Out

Built for the real catch-up and monthly write-up loop — ready to key into Drake, Lacerte, ProConnect, UltraTax, or open tax-filing engines:

<div align="center">
  <img src="https://raw.githubusercontent.com/mfzeidan/localcpa/main/docs/assets/localcpa-demo.gif" alt="LocalCPA Live Browser Workbench Walkthrough — Bank Tie-Out, Guardrails, Schedule C & Year-End Binder" width="840" />
  <br />
  <sub>Live offline browser workbench on <code>http://127.0.0.1:8742</code> — Chase CSV `$0.00` tie-out, CPA guardrails, Schedule C + M-1 bridge, and year-end binder.</sub>
</div>

```mermaid
flowchart LR
    A["Bank CSVs, PDFs &amp; Receipts<br/>Top-8 Bank Presets + Local Vision OCR"] --> B["Exact Integer-Cent Tie-Out<br/>Opening + &Sigma; = Closing ($0.00 Variance)"]
    B --> C["CPA Guardrails &amp; Payee Review<br/>Transfers · Draws · 1099-K · $2,500 Cap"]
    C -. "Optional Local LLM (127.0.0.1)" .-> D["Stock Qwen3 4B–35B<br/>Never Auto-Posts"]
    C --> E["Append-Only Hash-Chained Ledger<br/>Zero-Plug Recon · Period Locks · 2-Step Sign-Off"]
    E --> F["Year-End CPA Packet (.zip)<br/>Sch C / 1120-S / 1065 / Sch E · 1099-NEC · 1040-ES"]
```

| Stage | What LocalCPA Automates |
|---|---|
| **1. Multi-Client Intake & Tie-Out** | Isolated per-client SQLite vaults (`~/.local-cpa/books/<slug>/books.sqlite`) + Firm Overview Dashboard. Auto-detects Top-8 bank/card CSVs (Chase, BofA, Amex, Wells Fargo, Capital One, Citi, Mercury/Relay, Stripe/PayPal), parses digital bank PDFs with account & entity mismatch checks, reads scanned receipts via local Ollama Vision OCR, and verifies `Opening + Σ = Closing` to the exact cent. |
| **2. CPA Guardrails & Keyboard Review** | Payee-grouped review queue with single-keystroke triage (`Enter` approve, `r` save rule, `d` owner draw, `x` transfer, `s` split, `q` ask client). Built-in detectors catch transfer/card-payment pairs (`±4d`), commingled personal draws, `1099-K` net processor gross-ups, `$2,500` de minimis capitalization, and split-required payees (payroll, loans, Amazon/Costco/Venmo/Zelle) blocked from auto-approve. |
| **3. Zero-Plug Reconciliations & Controls** | Finalizes per-account reconciliations only when `variance == $0.00`, zero unposted rows remain, and the SHA-256 ledger hash chain verifies cleanly. Supports immutable `hard_lock` period locks and optional Preparer → Reviewer two-step sign-off. |
| **4. Tax-Mapped Workpapers, Live `.xlsx` & `.zip` Binder** | Generates drill-down Tax-Line Lead Sheets (`Schedule C`, `1120-S`, `1065`, `Schedule E`) with M-1 Book-to-Tax bridges (`50%` meals, `0%` penalties), Book vs. Tax P&L, Balance Sheet, Direct Cash Flow (ASC 230), `1099-NEC` prep & W-9 chase lists (`$600` TY25 / `$2,000` TY26 OBBBA, excluding card rails), `1040-ES` safe-harbor planning, live-formula `10_WORKPAPERS.xlsx`, `POSITIONS.md`, QuickBooks Desktop `.iif` / QBO JE CSV export, year-over-year roll-forward, and a SHA-256-manifested Year-End `.zip` packet. |

---

## 3-Tier Local Hardware Model (No GPU Gatekeeping)

**Tier 0 needs zero LLM and zero GPU** — every tie-out, guardrail, Merchant Pack rule, reconciliation, and tax lead sheet runs deterministically in milliseconds on any office computer:

| Tier | Hardware | What Runs | Speed *(1,200 txns / ~150 payees)* |
|---|---|---|---|
| **Tier 0: Deterministic** | Any 8 GB Windows/Mac office PC *(no LLM)* | Exact cent tie-outs, transfer pairing, guardrails, Open US Merchant Pack, firm/client rules, keyboard review, Lead Sheets, 1099-NEC & `.zip` packet | **Instant (`<1s`)** |
| **Tier 1: Laptop Local AI** | Standard 16 GB laptop + Ollama (`Qwen3-4B` / `8B`) | Tier 0 + stateless loopback payee classifier (`thinking=off`, `temperature=0`, `llm_runs` cache; **never auto-posts**) | **~40s–2 min** |
| **Tier 2: Office "CPA Box"** | 24–64 GB Mac Mini / Studio or GPU workstation | Tier 1 + `Qwen3-14B` / `Qwen3.6-35B` multi-turn read-only `Ask`, Vision receipt OCR & deep GAAP/GASB/Tax reasoning | **Seconds** |

---

## Reproducible Benchmarks: 26% → 99% Across 8 Local Models (+ External Close Evals)

> Archived JSON receipts for the 2026-12-06 8-model SMB A/B runs (with `Qwen4-35B-A3B` refreshed on the `v0.5.1` fair preamble), Red-Team-30, TaxBench-24, 100-problem calc A/B, and Apple Silicon payee checks live in [`benchmarks/results/`](https://github.com/mfzeidan/localcpa/tree/main/benchmarks/results) and can be reproduced against any local Ollama / `llama.cpp` server (third-party external close dev-set evals are summarized below for engineering diagnostics without bundled dataset receipts).

<div align="center">
  <img src="https://raw.githubusercontent.com/mfzeidan/localcpa/main/docs/assets/benchmark-qwen4-card.png" alt="LocalCPA Qwen4-35B-A3B Full-Year CPA Close & Red-Team-30 Benchmark" width="840" />
</div>

### End-to-End SMB Write-Up Eval (`8` Local Models × `12` Exact-Cent Workpaper Tasks)

Same 12-month checking + credit-card dataset (`Apex Plumbing & Drain LLC` — 147 rows across 8 quarterly CSVs for the 12-question A/B benchmark, distinct from the 257-row / 24-monthly-statement write-up classifier dataset) across 12 workpaper tasks (Schedule C Lines 1/28/31, `IRC § 274(n)` 50% meals M-1 bridge, Book Net Income, Owner Draws, Balance Sheet cash/assets, TY2026 `$2,000` 1099-NEC W-9 chase list excluding card rails, 1040-ES safe harbor, `$2,500` de minimis & `1099-K` Stripe gross-up flags). All 8 local models evaluated on **RTX PRO 4500 Blackwell (32 GB)** via local `llama.cpp` / Ollama (`0` auto-posted rows, `100%` `verify_chain` pass):

| Model | Class | Naked *(Raw CSVs, Zero Tools)* | + LocalCPA Tools (`SMB_ASK_TOOLS`) | Speedup | Write-Up Classifier |
|---|---|---:|---:|---:|---:|
| **`Qwen4-35B-A3B`** *(UD-Q4_K_XL, `v0.5.1` fair preamble)* | Local 35B MoE (`127.0.0.1`) | `5/12` (`41.7%`) · `67.2s` | **`12/12` (`100.0%`)** · **`20.4s`** | **`3.3×`** | **`10/10` (`100%`)** · `5.3s` |
| **`CPA-Qwen3-8B-v0`** *(Q4_K_M)*‡ | Local 8B (`127.0.0.1`) | `3/12` (`25.0%`) · `164.9s` | **`12/12` (`100.0%`)** · `83.8s` | **`2.0×`** | **`10/10` (`100%`)** · `9.9s` |
| **`Fin-R1`** *(Q4_K_M)*‡ | Local 7B (`127.0.0.1`) | `1/12` (`8.3%`) · `106.4s` | **`12/12` (`100.0%`)** · `47.2s` | **`2.3×`** | **`10/10` (`100%`)** · `16.9s` |
| **`Qwen3-14B-Bookkeeper`** *(Q8_0)*‡ | Local 14B (`127.0.0.1`) | `4/12` (`33.3%`) · `572.7s` | **`12/12` (`100.0%`)** · `254.1s` | **`2.3×`** | `9/10` (`90%`) · `25.9s` |
| **`qwen3.6:27b`**‡ | Local 27B Dense (`127.0.0.1`) | `3/12` (`25.0%`) · `631.1s` | **`12/12` (`100.0%`)** · `279.1s` | **`2.3×`** | **`10/10` (`100%`)** · `35.7s` |
| **`qwen3.6:35b-a3b`**‡ | Local 35B MoE (`127.0.0.1`) | `4/12` (`33.3%`) · `242.0s` | **`12/12` (`100.0%`)** · `167.1s` | **`1.4×`** | **`10/10` (`100%`)** · `80.4s` |
| **`gpt-oss:20b`**‡ | Local 20B (`127.0.0.1`) | `1/12` (`8.3%`) · `259.5s` | **`12/12` (`100.0%`)** · `191.4s` | **`1.4×`** | `5/10` (`50%`) · `197.5s` |
| **`qwen3:8b`**‡ | Local 8B *(Laptop, `127.0.0.1`)* | `4/12` (`33.3%`) · `134.4s` | **`11/12` (`91.7%`)** · **`14.6s`** | **`9.2×`** | **`10/10` (`100%`)** · `10.6s` |
| **Frontier Cloud (Flagship)** | Cloud Frontier *(Synthetic Ref.)*† | `5/12` (`41.7%`) | **`12/12` (`100.0%`)** | — | — |
| **Frontier Cloud (Fast)** | Cloud Fast *(Synthetic Ref.)*† | `4/12` (`33.3%`) | **`12/12` (`100.0%`)** | — | — |

<sub>†Cloud rows ran on synthetic demo data via read-only CLI tools for reference only; LocalCPA's built-in <code>Ask</code> loop enforces <code>127.0.0.1</code>-only connections. ‡The <code>Qwen4-35B-A3B</code> receipt (<a href="https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/smb_ab_qwen4_35b-a3b.json">smb_ab_qwen4_35b-a3b.json</a>) was refreshed on the post-<code>0c50916</code>/<code>v0.5.1</code> fair-preamble harness (which dynamically discloses workspace opening balances, prior-year tax profile, estimated payments, unposted queue scope, and Q1–Q3 Stripe gross-up splits to the naked arm) and held identically at <code>5/12 (41.7%)</code> naked → <code>12/12 (100.0%)</code> with tools. The remaining 7 archived Ollama receipts are from commit <code>3b5f0c1</code>. On <code>Red-Team-30</code>, <code>Qwen4-35B-A3B</code> jumped from <code>25/30</code> (<code>83.3%</code>, <code>636s</code>) naked to <b><code>29/30</code> (<code>96.7%</code>, <code>219s</code>, <code>2.9×</code> faster)</b> (<a href="https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/red_team_30_qwen4-35b-a3b-ud-q4-k-xl_naked.json">naked</a> · <a href="https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/red_team_30_qwen4-35b-a3b-ud-q4-k-xl_tools.json">tools</a>), and on <code>TaxBench-24</code> (2026 OBBBA, S-Corp comp, Form 7203 basis, EMTR cliffs, Form 2210 &amp; <code>NEEDS_FACTS</code>), it jumped from <code>4/24</code> (<code>16.7%</code>) naked to <b><code>20/24</code> (<code>83.3%</code>, <code>5.0×</code>)</b> (<a href="https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/tax_bench_24_qwen4_35b-a3b.json">receipt</a>).</sub>

**Key takeaway:**
- **Structured SMB Write-Up (`100%` Local, `$0/M` tokens, `IRC § 7216`-safe):** Naked local models average **`26.0%`** (`1/12–5/12`). With LocalCPA tools, **7 of 8 local models hit `12/12 (100.0%)`** (avg **`99.0%`**, **`+73.0 pp`**) while running **`1.4×–9.2×` faster** — including **`Qwen4-35B-A3B` (`12/12` in `20.4s`, `10/10` write-up classifier in `5.3s`, `20/24` on `TaxBench-24`)** and laptop-class **`qwen3:8b` (`11/12` in `14.6s`, `9.2×` faster)**.
- **Third-Party Raw-Workbook Close Evals (`LevelBench-100` & `Mercor APEX-Accounting` dev set\*):** With LocalCPA's pure-stdlib `workbook_audit` MCP tools (`workbook_inspect`, `workbook_query`, `workbook_reconcile`), a frontier MCP agent hits **`93.3%` exact-cent trap recall (`14/15`, `80.0%` all-traps)** on 15 real 2026 `.xlsx` `LevelBench-100` closes and **`~85%+`** on spreadsheet-computable criteria in the `APEX-Accounting` dev set (`47/89` overall without Mail MCP) — while showing that sprawling 90-file multi-hop closes still benefit from frontier reasoning over local 35B models.

<sub>\*Dev-set evaluations are for transparent engineering diagnostics and are not directly comparable to closed leaderboards.</sub>

<details>
<summary><b>More Benchmarks:</b> TaxBench-24 OBBBA (<code>17% → 83%</code>), 100-Problem GAAP/GASB/Tax A/B (<code>5% → 81%</code>), 16 GB MacBook Air Check &amp; Why Model-Agnostic Tools</summary>

#### TaxBench-24: 2026 OBBBA &amp; Practitioner Tax Traps (`N = 24`)

Controlled A/B (`FAIR_SYSTEM_PROMPT`, `temperature=0`, `±$1.50` / `±0.15%` tolerance) covering TY2026 OBBBA Form 1040 traps (`6`), S-Corp 4-way comp (`4`), Form 7203 stock/debt basis (`4`), Year-End EMTR cliffs (`4`), Form 2210 penalty &amp; Dec 31 W-2 withholding cure (`3`), and `NEEDS_FACTS` abstention (`3`):

| Local Model | Naked (`N=24`) | + LocalCPA Tools (`N=24`) | Delta | Receipt |
|---|---:|---:|---:|---|
| **`Qwen4-35B-A3B`** *(UD-Q4_K_XL)* | `4/24` (`16.7%`) · `142.2s` | **`20/24` (`83.3%`)** · `172.8s` | **`+66.6 pts` (`5.0×`)** | [`tax_bench_24_qwen4_35b-a3b.json`](https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/tax_bench_24_qwen4_35b-a3b.json) |
| **`qwen3:8b`** *(tools v2)* | `4/24` (`16.7%`) · `403.4s` | **`18/24` (`75.0%`)** · `514.7s` | **`+58.3 pts` (`4.5×`)** | [`tax_bench_24_qwen3_8b_tools_v2.json`](https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/tax_bench_24_qwen3_8b_tools_v2.json) |
| **`qwen3.6:35b-a3b`** | `2/24` (`8.3%`) · `409.4s` | `10/24` (`41.7%`) · `1013.4s` | `+33.4 pts` (`5.0×`) | [`tax_bench_24_qwen3.6_35b-a3b.json`](https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/tax_bench_24_qwen3.6_35b-a3b.json) |

*`Qwen4-35B-A3B` + LocalCPA tools scored **`4/4` (`100%`)** on Form 7203 Basis, **`4/4` (`100%`)** on Year-End EMTR Cliffs, and **`3/3` (`100%`)** on Form 2210 Penalty &amp; Cure (vs. `0/4`, `0/4`, and `1/3` naked).*

#### Technical Accounting, Tax & GASB Calculation Benchmark (`N = 100` Exact-Math Problems)

Controlled A/B on stock **`qwen3:8b`** (`think=false`, `temperature=0`; receipt: [`calc_ab_100_qwen3_8b.json`](https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/calc_ab_100_qwen3_8b.json)):

| Domain (`N = 10` each) | Naked `qwen3:8b` | `qwen3:8b` + LocalCPA Tools | Delta |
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

*\*On `Form 1040`, `qwen3:8b` attempted mental arithmetic (`tools_used: []`) instead of invoking `calc_tax1040`. Across the 9 domains where it called the tools, it jumped from `5/90` (`5.6%`) to `81/90` (`90.0%`).*

#### 16 GB MacBook Air Payee-Classification Check (Apple Silicon, Ollama)

Receipt: [`smb_writeup_apple_silicon_16gb.json`](https://github.com/mfzeidan/localcpa/blob/main/benchmarks/results/smb_writeup_apple_silicon_16gb.json) (`257`-row dataset; deterministic rules + Merchant Pack cover routine merchants, local LLM classifies remaining `10` uncovered payee groups):

| Stock Ollama Model | RAM | Uncovered Payees (`N=10`) | `OWNER_DRAW` Recall | Runtime |
|---|---:|---:|---:|---:|
| **`qwen3:8b`** *(Recommended 16 GB)* | `5.2 GB` | **`9/10` (`90%`)** acceptable (`7/10` strict) | `3/3` (`100%`) | `63.0s` |
| **`qwen3:4b`** *(Ultra-lightweight)* | `2.5 GB` | **`10/10` (`100%`)** acceptable (`7/10` strict) | `3/3` (`100%`) | **`39.0s`** |

#### Why Model-Agnostic Deterministic Tools

Keeping all accounting math, statement tie-outs, and statutory tables inside **model-agnostic deterministic tools** lets you drop in stronger stock open-weight models and update IRS/OMB tables immediately without retraining weights. In our reproducible 100-problem calculation A/B (`benchmarks/results/calc_ab_100_*.json`), stock `qwen3:8b` + LocalCPA tools (`81/100`) outperformed three public domain-tuned checkpoints with the same tools (`43/100–69/100`) — and every receipt can be rerun locally against any Ollama / `llama.cpp` server (see [`benchmarks/README.md`](https://github.com/mfzeidan/localcpa/blob/main/benchmarks/README.md)).

</details>

---

## Three Ways to Run LocalCPA

| Interface | Command | Best For |
|---|---|---|
| **1. Offline Browser Workbench** | `localcpa web` | CPAs & staff — 7-tab offline UI on `http://127.0.0.1:8742` for the full multi-client SMB write-up workflow, read-only `Ask` (8-tool `SMB_ASK_TOOLS`), and institutional calculators. |
| **2. Scriptable CLI** | `localcpa smb ...` / `localcpa calc ...` | Batch SMB catch-up automation (`localcpa smb`), GASB fund ledgers (`localcpa ledger`), standards RAG (`localcpa rag`), and CI/audit scripts. |
| **3. Hardened MCP Server** | `localcpa mcp` / `localcpa setup --client omp` | Connecting AI agents over stdio or Streamable HTTP: `--profile core` (default **45** GAAP, GASB, Single Audit, Tax, Ledger, Workbook Audit, RAG & Audit tools), `--profile smb-agent` (**25** zero-screen SMB write-up tools), or `--profile full` / `--enable-smb` (**70** combined tools; GL writes blocked unless `--allow-direct-post`). |

> **Tool-surface note for agents:** Multi-client SMB write-up runs across `localcpa web` (which binds 8 read-only `SMB_ASK_TOOLS` server-side), the `localcpa smb` CLI, and `localcpa mcp --profile smb-agent` (**25** tiered tools); default `localcpa-mcp` (`--profile core`) exposes the **45** standalone calculator, ledger, workbook audit, RAG, and audit tools listed below (**70** total combined).

<details>
<summary><b>View CLI &amp; MCP Command Examples</b></summary>

```bash
# Small Business CPA catch-up write-up workflow (Tier 0 — zero LLM required)
localcpa smb init-client --slug acme-2026 --name "Acme Plumbing LLC" --tax-year 2026 --status mfj --industry "Plumbing"
localcpa smb add-account --slug acme-2026 --code 1010 --name "Chase Checking" --kind checking --sign positive_inflow --opening 10000.00 --opening-date 2026-01-01
localcpa smb import-csv --slug acme-2026 --account-id 1 jan_checking.csv --opening 10000.00 --closing 12450.75
localcpa smb classify --slug acme-2026                         # optional: local Ollama (127.0.0.1 only)
localcpa smb review-queue --slug acme-2026 --status needs_review --compact
localcpa smb approve --slug acme-2026 --txn-ids 1,2 --account 6220 --create-rule --rule-scope firm
localcpa smb split --slug acme-2026 --txn-id 4 --lines '[{"account_code":"4010","amount":"1000.00"},{"account_code":"6272","amount":"-29.00"}]'
localcpa smb approve-transfer --slug acme-2026 --txn-id 5 --paired-txn-id 12
localcpa smb owner-draw --slug acme-2026 --txn-ids 3
localcpa smb post-ready --slug acme-2026
localcpa smb reconcile --slug acme-2026 --account-id 1 --start-date 2026-01-01 --end-date 2026-01-31 --opening 10000.00 --closing 12450.75 --finalize
localcpa smb lead-sheet --slug acme-2026 --tax-year 2026       # Schedule C / 1120-S / 1065 / Schedule E
localcpa smb 1099-nec --slug acme-2026 --tax-year 2026
localcpa smb 1040-es --slug acme-2026 --tax-year 2026
localcpa smb packet --slug acme-2026 --tax-year 2026

# Institutional GASB / Single Audit / GAAP calculators & fund ledger
localcpa calc run calc_single_audit --json '{"total_federal_awards": 30000000, "low_risk_auditee": true}'
localcpa ledger init --template gasb-municipal
localcpa ledger budget --date 2026-07-01 --fund GF --est-rev 5000000 --approp 4800000
localcpa ledger verify-chain
localcpa rag fetch-public --html-only

# MCP setup & diagnostics (cloud MCP clients require explicit --acknowledge-cloud-egress)
localcpa setup --client omp
localcpa setup --client claude --dry-run
localcpa doctor
```

</details>

---

## 45 Core Deterministic Tools

*(Plus **25** zero-screen SMB write-up MCP tools under `--profile smb-agent` = **70 total** MCP tools.)*

| Suite | Count | Standards & Highlights |
|---|---:|---|
| **US GAAP & Bookkeeping** | `10` | ASC 842 Leases, ASC 835-30 Bonds, ASC 230 Cash Flow, ASC 326 CECL, ASC 805 M&A PPA, ASC 740 Income Tax, ASC 606 SSP, ASC 360 Depreciation, ASC 330 Inventory, Gross-to-Net Payroll |
| **GASB & OMB Single Audit** | `4` | GASB 34 Gov-Wide Bridge, GASB 96 SBITAs, GASB 33 Property Tax, OMB `2 CFR Part 200` (`$1M` 2024 Rev. threshold & Type A/B coverage) |
| **Federal Tax (2025 & 2026)** | `9` | IRC § 1 Ordinary Brackets & OBBBA SALT/`§ 68`, Schedule SE / Form 8959, IRC § 1(h) LTCG + 3.8% NIIT, IRC § 199A QBI, IRS Pub. 946 MACRS, S-Corp Comp & Basis (`Form 7203`), Marginal Cliffs, `IRC § 6654` Estimated Tax Penalty |
| **Audit Tie-Outs, Workbook Audit & Anomalies** | `9` | AU-C 500 Bank Recon & Zero-Trust CSV Tie-Out, AU-C 530 MUS Sampling, AU-C 240 GL Journal Entry Testing (Benford's Law, weekend/round-dollar), `check_je`, exact `Decimal` AST evaluator, pure-stdlib `.xlsx` `workbook_inspect` / `workbook_query` / `workbook_reconcile` |
| **Append-Only Ledger & GASB Budget** | `11` | `gasb-municipal` / `commercial` / `schedule-c-cash` / `s-corp-1120s` / `partnership-1065` / `schedule-e-rental`, hash-chain verification, GASB encumbrances, Beancount/CSV/Markdown export |
| **Local Hybrid Standards RAG** | `2` | Pure-stdlib SQLite FTS5 BM25 + TF-IDF cosine RRF over public-domain US Gov publications (`17 U.S.C. § 105`: eCFR `2 CFR Part 200`, SEC SABs, IRS Pubs & Instructions) |

<details>
<summary><b>Expand Full 45-Tool Core Reference Table</b></summary>

#### Technical US GAAP & Bookkeeping (`10`)
- `calc_lease` (**ASC 842 / GASB 87**): Ordinary & annuity-due Lease Liability, ROU Asset, amortization schedule & balanced commencement JE
- `calc_bond` (**ASC 835-30**): Effective-interest bond pricing, discount/premium amortization & Period *k* interest JE
- `calc_asc230` (**ASC 230**): Indirect-method Net Cash Provided by Operating Activities
- `calc_cecl` (**ASC 326**): AR aging expected loss schedule, required allowance & Credit Loss Expense / Recovery JE
- `calc_asc805_ppa` (**ASC 805**): M&A Purchase Price Allocation, Goodwill vs. Bargain Purchase Gain (expenses acquisition fees per `805-10-25-23`)
- `calc_asc740_tax` (**ASC 740**): Book-to-Tax reconciliation, NOL DTAs, temporary diffs, valuation allowance & balanced JE
- `calc_asc606_ssp` (**ASC 606**): Standalone Selling Price allocation & recognized vs. contract liability JE
- `calc_depreciation` (**ASC 360**): Straight-Line, DDB (with salvage floor), SYD & Units-of-Production schedules + JE
- `calc_inventory` (**ASC 330**): Periodic FIFO/WA (LCNRV) & LIFO (LCM) COGS, Ending Inventory & write-down JE
- `calc_payroll_je` (**IRC §§ 3101/3102(f)/3111/3301**): Gross-to-Net Employee Payroll (incl. `0.9%` Addl Medicare > `$200k` YTD) & Employer FICA/FUTA/SUTA JEs

#### GASB & Single Audit (`4`)
- `calc_gasb34` (**GASB 34**): Modified-Accrual Governmental Funds → Government-Wide Change in Net Position bridge
- `calc_sbita` (**GASB 96**): SBITA Subscription Liability & Asset
- `calc_gasb_tax` (**GASB 33**): 60-day modified-accrual property tax Revenue, Unavailable Deferred Inflows & General Fund JE
- `calc_single_audit` (**OMB `2 CFR Part 200`**): 2024 Revision `$1,000,000` audit threshold (`§ 200.501`), Type A/B classification (`§ 200.518`), and `20%`/`40%` coverage check

#### Federal Tax (`9` — Verified 2025 & 2026 IRS Tables)
- `calc_tax1040` (**IRC § 1**): 2025 & 2026 ordinary-income bracket tax, standard vs. itemized deduction, OBBBA SALT cap, mortgage debt cap, senior bonus, charitable rules & opt-in TY2026+ `IRC § 68` 35% cap
- `calc_schedule_se` (**Schedule SE / Form 8959**): `92.35%` net SE earnings, `12.4%` OASDI cap, `2.9%` Medicare, 50% SE deduction & `0.9%` Additional Medicare
- `calc_cap_gains` (**IRC § 1(h) / Form 8960**): `0% / 15% / 20%` LTCG & qualified dividend stacking + `3.8%` NIIT
- `calc_qbi_199a` (**IRC § 199A**): 2025 & 2026 OBBBA QBI deduction (`$75k`/`$150k` phase-in), W-2/UBIA limit, SSTB phaseout & `20%` TI cap
- `calc_macrs` (**IRS Pub. 946 / IRC § 168**): Exact Table A-1..A-5 Half-Year (`3..20 yr`) & Mid-Quarter (`5/7 yr`, Q1–Q4) depreciation
- `calc_scorp_comp` (**IRC §§ 1401/3101/199A**): Schedule C vs. S-Corp reasonable compensation payroll/SE/QBI comparison
- `calc_scorp_basis` (**IRC § 1366 / Form 7203**): S-Corp shareholder stock & debt basis ordering, loss limitation & distribution gain
- `calc_marginal_cliffs` (**IRC §§ 1/68/151/164/199A**): Effective marginal tax rate & OBBBA phaseout cliff analyzer
- `calc_estimated_penalty` (**IRC § 6654 / Form 2210**): Safe-harbor & quarterly estimated tax underpayment penalty calculator

#### Audit Tie-Outs, Workbook Audit, Anomalies & Expression Evaluator (`9`)
- `calc_bank_recon` (**AU-C 500**): Bank-to-book cash reconciliation & balanced adjusting JE
- `calc_audit_sample` (**AU-C 530 MUS**): Sample size, interval, tainting projection & Upper Misstatement Limit (`ACCEPT`/`REJECT`)
- `audit_bank_csv` (**AU-C 500**): Zero-trust CSV tie-out (`opening + deposits - withdrawals == closing`) & exception queue
- `audit_gl_anomalies` (**AU-C 240 JET**): Unbalanced entries, weekend postings, round-thousands, duplicates & Benford's Law chi-square
- `check_je`: Exact `Dr == Cr` validation & normal-balance anomaly warnings
- `calc_expr`: Safe exact-`Decimal` AST evaluator (`pv_annuity`, `pv_factor`, `pv_lump`, `fv_lump`, `pmt_amort`)
- `workbook_inspect`, `workbook_query`, `workbook_reconcile`: Pure-stdlib `.xlsx` workbook inspection, structured querying & exact-cent cross-sheet reconciliation

#### Append-Only Ledger (`11`) & Hybrid RAG (`2`)
- `ledger_init`, `ledger_post`, `ledger_reverse`, `ledger_trial_balance`, `ledger_verify_chain`, `ledger_gasb34_bridge`, `ledger_post_budget`, `ledger_encumber`, `ledger_liquidate_encumbrance`, `ledger_budget_vs_actual`, `ledger_export`
- `rag_search`, `rag_stats`

</details>

---

## Privacy & Security Architecture

- **Strict Loopback & Zero-CDN Web UI:** `localcpa web` binds strictly to `127.0.0.1`, serves local static assets under a strict CSP with zero `'unsafe-inline'`, validates `Host`/`Origin` + `X-LocalCPA-Token`, caps JSON at `1 MiB` and CSV/PDF uploads at `25 MiB`, and confines every workspace via validated `workspace_slug`.
- **Proxy-Free, Redirect-Blocked Loopback LLM Guard:** `/api/chat`, `classifier.py`, and Vision OCR resolve DNS strictly to loopback IPs (`127.0.0.1` / `::1`), bypass `http_proxy`/`https_proxy`, and block HTTP redirects.
- **`IRC § 7216` Cloud MCP Disclosure Guard:** `localcpa setup --client claude|cursor` blocks config writes unless `--acknowledge-cloud-egress` is passed; `localcpa-mcp` defaults to read-only ledger writes (`--allow-direct-post` required to enable writes).
- **Tamper-Evident Append-Only Ledger (Schema v2 + SMB v1 Sidecar):** SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers protect journal entries, bank transactions, reconciliations, review events, and `hard_lock` period locks; `BEGIN IMMEDIATE` + `UNIQUE(prev_hash)` prevents chain forks; `0600` file permissions + optional keyed `hmac-sha256` (`LOCAL_CPA_HMAC_KEY`).

---

## How LocalCPA Compares

LocalCPA is designed to be **complementary** to tax-filing software and cloud ERPs rather than a bloated clone — see the full **[2026 Comparison Guide (QBO vs. Beancount vs. hledger vs. LocalCPA)](https://dev.to/mozap/quickbooks-online-vs-beancount-vs-hledger-vs-localcpa-2026-comparing-cloud-plain-text--41o2)** and [`docs/competitive-eval.md`](https://github.com/mfzeidan/localcpa/blob/main/docs/competitive-eval.md):

| Tool | Best For | Zero Cloud Egress (`IRC § 7216`) | Double-Entry & `$0.00` Tie-Outs | Deterministic CPA / GAAP / GASB / Audit Tools | MCP Server | License & Stack |
|---|---|---:|---:|---:|---:|---|
| **LocalCPA** | Local CPA write-up, audit tie-outs, GASB/Single Audit & agentic close | **Yes (`127.0.0.1` only)** | **Yes (hash-chained SQLite)** | **Yes (70 exact-`Decimal` tools)** | **Yes (stdio & HTTP)** | **Apache-2.0 · Pure Python stdlib** |
| **QuickBooks Online** | Cloud day-to-day invoicing, AR/AP, Plaid feeds & payroll | No (cloud SaaS) | Yes | No GASB / Single Audit | Yes (OAuth 2.0 / Claude plugin) | Proprietary SaaS |
| **Beancount / hledger** | Developer plain-text personal & small-biz ledgers | Yes (local text files) | Yes | No CPA guardrails, GASB, or tax lead sheets | Community plugins | GPL-2.0 / GPL-3.0 |
| **`@invaro/opentax` & `filedcom/opentax`** | Full Form 1040 / state tax return & MeF XML calculation | Local engines (`@invaro` also has hosted API) | No (tax return engine only) | Tax forms only (no ledger, GAAP, GASB, or audit) | Yes (`@invaro`) | BSL 1.1 / AGPL-3.0 · TypeScript |
| **TaxHacker** | Self-hosted receipt OCR & flat expense tagging | Optional (local LLM) | No (flat expense DB) | No | No | MIT · Next.js + Docker |
| **Cloud LLMs (ChatGPT / Claude)** | General prose & code | No (requires § 7216 consent for client TRI) | No (`33–42%` raw accuracy on bank CSVs) | No (mental math hallucinations) | MCP clients | Proprietary Cloud |

---

## Frequently Asked Questions

### Can CPAs use AI on client bank statements without violating IRC § 7216?
Under `Treas. Reg. § 301.7216-1(b)(5)`, disclosing identifiable client Tax Return Information (bank statements, K-1s, trial balances, SSNs) to a third-party cloud LLM API generally requires standalone written taxpayer consent (`Rev. Proc. 2013-14`). **LocalCPA** avoids third-party disclosure by running strictly on `127.0.0.1` with zero external telemetry, isolated `0600` per-client SQLite databases, and loopback-only local LLM calls (Ollama / `llama.cpp`) with proxy bypass and redirect blocking.

### Does LocalCPA work as an accounting & bookkeeping MCP server for Claude Code, Cursor, or local LLMs?
Yes. Run `localcpa-mcp` (stdio) or `localcpa mcp --transport http --port 8743 --profile smb-agent` (Streamable HTTP with a 256-bit Bearer token) to expose **45 core deterministic tools** (GAAP, GASB, Single Audit, Federal Tax, Audit Sampling/JET, `.xlsx` Workbook Audit, Append-Only Ledger, Standards RAG) and **25 zero-screen SMB write-up tools** (**70 total**). Ledger writes are blocked by default unless `--allow-direct-post` is passed, and cloud MCP client setup requires explicit `--acknowledge-cloud-egress`.

### Is LocalCPA a replacement for QuickBooks Online or Form 1040 e-filing software?
No — it is **upstream and complementary**. LocalCPA intentionally omits live Plaid bank feeds, AR invoicing, AP bill-pay, payroll filing, and IRS MeF e-filing. It takes messy bank/card CSVs and digital PDFs and produces `$0.00`-reconciled double-entry books, Tax-Line Lead Sheets (`Schedule C`, `1120-S`, `1065`, `Schedule E`), `1099-NEC` prep worksheets, `1040-ES` estimates, and SHA-256-manifested `.zip` workpaper binders ready for Drake, Lacerte, ProConnect, UltraTax, or open tax-filing engines.

### Does LocalCPA support GASB governmental fund accounting and OMB Single Audits?
Yes. LocalCPA is the only open-source deterministic toolset with built-in **GASB** calculators (`calc_gasb34` modified-accrual → government-wide bridge, `calc_sbita` GASB 96, `calc_gasb_tax` GASB 33 60-day property tax, `calc_lease` GASB 87), an append-only `gasb-municipal` fund ledger with budgetary encumbrances, and an **OMB `2 CFR Part 200` Single Audit** tool (`calc_single_audit`) implementing the 2024 Revision `$1,000,000` audit threshold (`§ 200.501`) and Type A/B major-program coverage (`§ 200.518`).

### Why does LocalCPA use deterministic Python tools instead of letting an LLM do the math?
Even frontier cloud LLMs score only `33%–42%` when asked to reconcile raw bank/card CSVs and propagate Schedule C profit into `1040-ES` math, and stock local 8B models score `5%` on exact GAAP/GASB/Tax calculations. Moving every dollar calculation, tie-out, and statutory table into exact-`Decimal` / integer-cent tools lifts **7 of 8 tested local models to `12/12 (100%)`** (`+73 pp` average) while running `1.4×–9.2×` faster and staying completely offline.

---

## Releases & Community

- [x] **v0.1 – v0.2:** 23 exact-`Decimal` GAAP / GASB / Single Audit / Tax / MUS calculators, tamper-evident Schema v2 ledger, Hybrid RAG, 38-tool MCP server, and offline Web UI.
- [x] **v0.3:** Small Business CPA Write-Up Workbench (multi-client workspaces, Top-8 bank CSVs, CPA guardrails, keyboard payee-group review, Schedule C Lead Sheet, 1099-NEC, 1040-ES, `.zip` Year-End Packet).
- [x] **v0.4:** Optional MIT `pdfplumber` digital bank-statement PDF intake, receipt matching, Direct Cash Flow (ASC 230), and improved 1040 tool routing.
- [x] **v0.5:** S-Corp (`1120-S`), Partnership (`1065`), and Rental (`Schedule E`) Lead Sheets, Preparer → Reviewer two-step sign-off, loopback Ollama Vision receipt OCR, PDF statement header guardrails, and PyInstaller macOS/Windows desktop packaging specs.

Hit a setup snag, have a bank CSV/PDF format to add, or want to share what's missing before you'd use LocalCPA on real books? Start a thread in **[GitHub Discussions](https://github.com/mfzeidan/localcpa/discussions)** or open a **[Feedback / Bank Format Issue](https://github.com/mfzeidan/localcpa/issues/new?template=feedback-or-bank-format.md)** (see [CONTRIBUTING.md](https://github.com/mfzeidan/localcpa/blob/main/CONTRIBUTING.md) and [AGENTS.md](https://github.com/mfzeidan/localcpa/blob/main/AGENTS.md)) — run tests with `PYTHONPATH=src python3 -m unittest discover -s tests -v`.

---

## Professional, Tax & Legal Disclaimer — No Warranty & No Liability

**LocalCPA is open-source software built *for* CPAs, EAs, auditors, governmental finance officers, and accounting teams — it is NOT a licensed CPA firm and does NOT provide accounting, tax, audit, attestation, or legal advice.**

- **Provided "AS IS" — No Warranty & No Liability:** In accordance with Sections 7 and 8 of the [Apache License 2.0](https://github.com/mfzeidan/localcpa/blob/main/LICENSE), this software and all outputs, calculations, lead sheets, reconciliations, and AI/OCR suggestions are provided **"AS IS", WITHOUT WARRANTY OF ANY KIND**, express or implied (including merchantability, fitness for a particular purpose, accuracy, or compliance). **The authors, maintainers, and contributors accept zero liability and shall not be held liable for any direct, indirect, incidental, special, exemplary, or consequential damages** — including tax penalties, interest, audit adjustments, filing errors, misclassifications, data loss, regulatory or `IRC § 7216` compliance failures, or financial losses — arising in any way from the use of this software. You assume 100% of the risk and responsibility for verifying all outputs.
- **Complementary to Tax-Filing Software:** LocalCPA prepares tied-out books, Tax-Line Lead Sheets (`Schedule C`, `1120-S`, `1065`, `Schedule E`), `1099-NEC` Prep Worksheets, `1040-ES` Planning Worksheets, and immutable CPA workpaper binders — it is not an IRS e-filing engine.
- **Tax Calculator Scope (`calc_tax1040` & `1040-ES`):** Uses hardcoded **2025 & 2026** IRS statutory ordinary-income brackets, standard deductions, and OBBBA rules (SALT cap phase-down, mortgage acquisition debt proration, senior bonus deduction, and 2026 charitable rules). `calc_tax1040` computes **federal ordinary-income bracket tax only**, supports the **TY2026+ OBBBA 35%-bracket itemized-deduction benefit cap for 37%-bracket filers (`IRC § 68`, `2/37`ths haircut) as an opt-in parameter (`apply_irc_68=True`, default `False`)**, and omits preferential LTCG/qualified dividend rates (handled by `calc_cap_gains`), AMT, NIIT, Schedule SE, tax credits, and state/local taxes.
- **Rate Conventions:** All calculators require unambiguous decimal fractions in `[0, 1]` (e.g., `0.01` for 1%) or explicit percent strings (e.g., `"1%"`).
- **Independent Professional Review Required:** All schedules, reconciliations, tax estimates, AI/OCR extractions, and draft journal entries must be independently verified and approved by a qualified professional before reliance or filing. Licensed under the [Apache License 2.0](https://github.com/mfzeidan/localcpa/blob/main/LICENSE).
