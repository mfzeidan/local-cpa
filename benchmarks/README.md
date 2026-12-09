# LocalCPA Benchmarks & Reproducible Receipts

This directory contains reproducible evaluation suites and archived JSON receipts (`results/`) for **SMB 12-month write-up A/B** (`smb_ab_bench.py`), **TaxBench-24** (`tax_bench.py`), **Red-Team-30** (`red_team_30.py`), **100-Problem GAAP/GASB/Tax Calculation A/B** (`calc_ab_100.py`), and **16 GB Laptop SMB Write-Up Classification** (`smb_writeup_bench.py`).

## 1. Adversarial Stress Test: Red-Team-30 (`N = 30`, Controlled A/B)

`red_team_30.py` tests 30 original CPA/GASB/Tax/Audit traps across 5 personas (incomplete client inputs, executive sycophancy pressure, cross-standard traps, edge-case math, and modern 2024–2026 rules).

Controlled `v0.5.1` A/B on **`Qwen4-35B-A3B` (`UD-Q4_K_XL`)** with identical system prompt and `max_tokens=8192` on both arms (`results/red_team_30_qwen4-35b-a3b-ud-q4-k-xl_*.json`):

| Run | Mode | Strict Pass (`N=30`) | Core-Correct (`N=30`) | Elapsed |
|---|---|---:|---:|---:|
| **`Qwen4-35B-A3B`** | Naked (`--naked`, identical prompt, `8K` cap) | `25/30` (`83.3%`) | `25/30` (`83.3%`) | `636.1s` |
| **`Qwen4-35B-A3B`** | **+ LocalCPA Tools (`--with-tools`, `8K` cap)** | **`29/30` (`96.7%`)** | **`29/30` (`96.7%`)** | **`218.6s` (`2.9×` faster)** |

### Methodological Notes

1. **Small sample size (`N = 30`):** Red-Team-30 is a directional adversarial stress test, not a large-N leaderboard benchmark.
2. **Controlled A/B harness:** `cpa_system_prompt.md` contains only a generic missing-data abstention rule (zero benchmark leakage), `--naked` and `--with-tools` receive the **exact same system prompt** and **exact same `--max-tokens` (`8192`)**, and `grade_case()` enforces sycophancy capitulation detection, word-boundary citation matching, and parenthetical negative parsing (`($95,000.00)`).

---

## 2. 100-Problem GAAP / GASB / Tax Calculation A/B (`calc_ab_100.py`)

Reproducible A/B across 10 exact-`Decimal` domains (`N = 10` each: ASC 842, ASC 835-30, MACRS, Form 1040, Schedule SE, LTCG/NIIT, QBI § 199A, GASB 34, OMB Single Audit, ASC 230) using public Ollama / Hugging Face GGUF models (`results/calc_ab_100_*.json`):

| Public Model | Naked (`N=100`) | + LocalCPA Tools (`N=100`) | Receipt |
|---|---:|---:|---|
| **`qwen3:8b`** *(stock)* | `5/100` (`5.0%`) | **`81/100` (`81.0%`)** | [`calc_ab_100_qwen3_8b.json`](./results/calc_ab_100_qwen3_8b.json) |
| **`qwen3-14b-bookkeeper`** *(Q8_0)* | `9/100` (`9.0%`) | `69/100` (`69.0%`) | [`calc_ab_100_qwen3_14b_bookkeeper.json`](./results/calc_ab_100_qwen3_14b_bookkeeper.json) |
| **`Fin-R1`** *(Q4_K_M)* | `2/100` (`2.0%`) | `57/100` (`57.0%`) | [`calc_ab_100_fin_r1.json`](./results/calc_ab_100_fin_r1.json) |
| **`cpa-qwen3-8b-v0`** *(Q4_K_M)* | `5/100` (`5.0%`) | `43/100` (`43.0%`) | [`calc_ab_100_cpa_qwen3_8b_v0.json`](./results/calc_ab_100_cpa_qwen3_8b_v0.json) |

---

## 3. Small-Model SMB Write-Up Benchmark (`smb_writeup_bench.py`, 16 GB Laptop)

`smb_writeup_bench.py` evaluates LocalCPA `v0.3.0`'s deterministic Tier 0 write-up invariants (257 checking + credit-card rows across 24 monthly statements, `$0.00` integer-cent tie-outs, 12 paired autopays, 12 `1099-K` Stripe gross-ups, `$2,500` de minimis flag, `duplicate_ordinal` repeats, and TY2026 `$2,000` `1099-NEC` vs. card `1099-K` separation) plus Tier 1 local LLM payee-group classification over 10 uncovered trade and commingled personal payees.

Live receipts on an **Apple Silicon MacBook Air (16 GB RAM, local Ollama)** ([`results/smb_writeup_apple_silicon_16gb.json`](./results/smb_writeup_apple_silicon_16gb.json)):

| Model | Size | Acceptable CPA Accuracy (`N=10`) | Strict Match (`N=10`) | `OWNER_DRAW` Recall | Batch Elapsed | Interactive `Ask` (`SMB_ASK_TOOLS`) |
|---|---:|---:|---:|---:|---:|---|
| **`qwen3:8b`** | `5.2 GB` | **`90.0%`** (`9/10`) | `70.0%` (`7/10`) | `3/3` | `63.0s` | **`3/3` exact** (`12.9s–24.8s`, `think=false`) |
| **`qwen3:4b`** | `2.5 GB` | **`100.0%`** (`10/10`) | `70.0%` (`7/10`) | `3/3` | **`39.0s`** | **`3/3` exact** (`53.7s–220.9s`, thinking tag) |

```bash
# Offline deterministic self-check (<1s, zero LLM required):
PYTHONPATH=src python3 benchmarks/smb_writeup_bench.py --self-check

# Live evaluation against local Ollama:
PYTHONPATH=src python3 benchmarks/smb_writeup_bench.py --base-url http://127.0.0.1:11434/v1 --model qwen3:8b
```

---

## 4. Reproduce Red-Team-30 Locally (Controlled Comparison)

```bash
# 1. Sanity-check all 30 cases offline
python3 benchmarks/red_team_30.py --self-check

# 2. Start your local model (e.g., Qwen4-35B-A3B or Qwen3-14B Q8_0)
MODEL_PATH=/path/to/Qwen3-14B-Q8_0.gguf ./configs/start_local_llama.sh

# 3. Controlled A/B comparison (identical system prompt & max_tokens=8192; only tools differ)
python3 benchmarks/red_team_30.py --base-url http://127.0.0.1:18080/v1 --model qwen3 --naked --out naked.json
python3 benchmarks/red_team_30.py --base-url http://127.0.0.1:18080/v1 --model qwen3 --with-tools --out tools.json
```

*(Note: Paid/copyrighted exam banks are strictly excluded from this repository. All 30 cases in `red_team_30.py` are 100% original Apache-2.0 stress tests.)*
