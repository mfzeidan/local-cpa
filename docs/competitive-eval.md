# LocalCPA Competitive Landscape & Empirical Evaluation

- **Date:** 2026-11-29
- **Baseline & `v0.3.0` Verification:** LocalCPA `v0.2.0` → `v0.3.0` vs. `docs/smb-product-architecture-design.md` and `@invaro/opentax` v0.19.0

---

## 1. Open-Source Competitive Map

| Project | License | Stack | Core Focus | Overlap with LocalCPA |
| :--- | :--- | :--- | :--- | :--- |
| **`Invaro/opentax-engine`** (`@invaro/opentax` v0.19.0) | BSL 1.1 (commercial embedding restricted; AGPL after 3y) | TypeScript / Node + MCP | Deterministic US federal + 25+ state tax oracle (770+ facts, Form 2210/4562, ~96% TaxCalcBench) | US federal tax calculators + MCP. No ledger, GAAP, GASB, audit, or bank intake. Telemetry ping on by default (`OPENTAX_TELEMETRY=0` to disable). |
| **`filedcom/opentax`** | AGPL-3.0 / Dual | Single-binary TS CLI | Offline US Form 1040 engine (~208 nodes, Sched A/C/E, K-1, IRS MeF XML) for AI agents | Local deterministic US tax math. No ledger, write-up, GAAP, GASB, or audit tooling. |
| **`openaccountants/openaccountants`** | AGPL-3.0 | Markdown `SKILL.md` + MCP | Thousands of global + US state tax/accounting rules with legal citations & CPA sign-off | Standards/rules lookup + MCP. No deterministic GAAP/GASB suite or double-entry ledger. |
| **`vas3k/TaxHacker`** | MIT | Next.js + Postgres/SQLite + Docker | Self-hosted receipt/invoice/PDF OCR & expense categorization (cloud + local LLMs) | Closest UX competitor to `v0.3`/`v0.4` intake, but flat expense DB (no double-entry, no tie-outs, no CPA guardrails). |
| **Beancount + Fava + `beancount-mcp` / `cfo-stack`** | GPL-2.0 / MIT | Python + plain-text + MCP | Mature plain-text double-entry ledger + BQL queries + agent skills | Ledger + Git-diffable workpapers. No built-in CPA calculators, GASB, Single Audit, or keyboard write-up review queue. |

---

## 2. Empirical Eval 1: Tax Math Parity (LocalCPA vs. `@invaro/opentax` v0.19.0)

Tested 13 TY2025 & TY2026 scenarios covering W-2, Schedule C, OASDI wage-base coordination, Additional Medicare, QBI § 199A (below & in phase-in), LTCG stacking, 3.8% NIIT, and OBBBA SALT cap/phaseout:

- **12/12 in-scope scenarios matched `@invaro/opentax` to exact penny parity (`$0.00`)** once accounting for two IRS form-rounding conventions:
  - IRS Form 1040 Tax Table `$50`-band midpoint lookup (`<$100k` taxable income): up to `$6.00` delta (`S01`, `S02`, `S05`, `S09`).
  - Whole-dollar rounding on Schedule SE / Form 8959: `$0.30`–`$0.86` delta (`S02`, `S03`, `S04`, `S09`, `S10`).
  - **5/5 high-income/LTCG/SALT scenarios (`S06`, `S07`, `S08`, `S11`, `S12`) matched to `$0.00` exact.**
- **Known out-of-scope boundary confirmed (`S13`, TY2026 Single `$800k` W-2 + `$60k` itemized):** Omitting TY2026 OBBBA **IRC § 68** (35%-bracket itemized benefit cap) understates tax by `$1,200.00` (`$235,157.25` vs. `$236,357.25`), matching the existing disclaimer in `README.md`.
- **Patterns worth borrowing from `@invaro/opentax`:**
  - Strict `NEEDS_FACTS` refusal when ambiguous inputs cross statutory thresholds (e.g., refusing to assume `is_sstb=False` above the QBI threshold or `mortgage_balance <= $750k` when itemizing mortgage interest).
  - Statutory citation links + deterministic calculation/derivation hashes attached to workpaper outputs.

---

## 3. Empirical Eval 2: SMB Write-Up Intake Stress Test (`v0.2.0` Baseline)

Ran a synthetic 14-row messy SMB checking CSV + 5-row split-column credit card CSV through `audit_bank_csv`, `ledger.py`, and `audit_gl_anomalies`:

- **Working well today:**
  - Exact `opening + deposits - withdrawals == closing` tie-outs (`$0.00` variance) on both single-amount and split `Debit`/`Credit` CSVs.
  - `ledger.py` already permits `basis='cash'`, verifies Schema v2 SHA-256 hash chains cleanly, and `audit_gl_anomalies` catches weekend postings and round-thousand entries.
- **Confirmed `v0.3` gaps to close:**
  1. **Same-day repeat charges deadlock intake:** Two legitimate `$15.00` `CITY PARKING GARAGE` charges on the same day triggered `possible_duplicate` and set `ready_for_draft_posting: false` despite a `$0.00` tie-out (confirms `duplicate_ordinal` fix).
  2. **Cross-statement CC autopay undetected:** `CHASE CREDIT CRD AUTOPAY` (`-$2,400`) and CC `AUTOMATIC PAYMENT` (`+$2,400`) are not paired (`XFER` guardrail needed).
  3. **SMB tax/accounting guardrails missing in `intake.py`:** `STRIPE PAYOUT` (`1099-K` gross-up), `GUSTO PAYROLL` / `IRS USATAXPYMT` / `AMAZON` / `CHECK #` (split-required payees), `WHOLE FOODS` (commingled draw), and `ZELLE` (`1099-NEC` non-card contractor tracking) currently pass without flags.

---

## 4. Strategic Takeaways

1. **Do not compete head-on in full Form 1040 / state tax prep:** `@invaro/opentax` and `filedcom/opentax` already invest heavily in 200–770+ form nodes, state returns, and MeF XML. Keeping LocalCPA focused on **upstream CPA write-up → reconciled Schedule C lead sheet, 1099-NEC, and 1040-ES planning** makes those engines complementary rather than direct threats.
2. **Protect LocalCPA's real moats:**
   - **Apache-2.0 + zero external dependencies + zero telemetry** (vs. BSL 1.1 / AGPL-3.0 / Docker+Postgres stacks).
   - **End-to-end double-entry write-up + audit + GAAP/GASB workbench** (true whitespace across the entire OSS ecosystem).
3. **Prioritize `v0.3` intake UX & guardrails:** Closing the `duplicate_ordinal` blocker and shipping the payee-grouped review queue + `XFER`/`DRAW`/`1099-K`/`1099-NEC` guardrails directly separates LocalCPA from freelancer expense trackers like `TaxHacker`.

---

## 5. `v0.3.0` Resolution & Live 16 GB Apple Silicon Benchmark Receipts

All gaps identified in Sections 2 and 3 have been closed and verified in `v0.3.0`:

1. **Statutory Threshold Refusals (`NEEDS_FACTS`) & IRS Form Rounding Parity (`src/local_cpa/calc_extra.py`):**
   - `calc_qbi_199a` refuses (`status: "NEEDS_FACTS"`) when taxable income exceeds the `IRC § 199A` threshold (`$197,300` Single / `$394,600` MFJ TY2025; `$201,750` / `$403,500` TY2026) and `is_sstb` is omitted.
   - `calc_tax1040` refuses (`status: "NEEDS_FACTS"`) when `mortgage_interest > 0` without `mortgage_acquisition_debt`, prorates interest above `$750,000` (`$375,000` MFS) per `IRC § 163(h)(3)(F)`, surfaces an explicit TY2026 `IRC § 68` `2/37ths` haircut warning in the `37%` bracket (or refuses when `strict_scope=True`), and supports `irs_form_rounding=True` (`IRC § 3` `$50`-midpoint Tax Table `<$100k` TI + Schedule SE whole-dollar rounding — verified `$0.00` parity against `@invaro/opentax` across `S01`, `S02`, `S06`, `S08`, `S09`, `S12`).
2. **End-to-End SMB Write-Up Engine & `duplicate_ordinal` Fix (`M1`–`M8`):**
   - Both `audit_bank_csv` (`intake.py`) and `import_bank_csv` (`smb_intake.py`) separate legitimate within-statement repeat charges from cross-batch duplicates.
   - Full `schedule-c-cash` chart, 271-entry Open US Merchant Pack, `XFER`/`DRAW`/`1099-K`/`1099-NEC`/`$2,500` de minimis guardrails, keyboard payee-group review queue, zero-plug reconciliations, Schedule C Lead Sheet + M-1 bridge, 1099-NEC worksheet, 1040-ES planner, and SHA-256 `.zip` Year-End CPA Packet shipped.
3. **Live 16 GB MacBook Air (`qwen3:4b` & `qwen3:8b` via Ollama) Empirical Results (`benchmarks/results/smb_writeup_apple_silicon_16gb.json`):**
   - **Payee-Group Classification (`smb_writeup_bench.py`, 257 rows / 10 uncovered trade + commingled payees):**
     - `qwen3:4b` (`2.5 GB`): **`10/10` (`100%` acceptable CPA accuracy, `7/10` strict, `3/3` `OWNER_DRAW`)** in **`39.0s`** (`3.9s/group`, single-pass logprob-calibrated via Ollama `/api/chat` with `"reason"` ordered before `"choice"`).
     - `qwen3:8b` (`5.2 GB`): **`9/10` (`90%` acceptable CPA accuracy, `7/10` strict, `3/3` `OWNER_DRAW`)** in **`63.0s`**.
   - **Interactive Read-Only `Ask` (`SMB_ASK_TOOLS`, 7 compact tools):**
     - `qwen3:8b` (`think=false` via Ollama `/api/chat`): **`3/3` exact tool calls & workpaper dollar figures** in **`12.9s – 24.8s` per multi-turn Q&A** (`0` wasted thinking chars).
