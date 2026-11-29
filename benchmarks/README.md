# LocalCPA Benchmarks & Reproducible Receipts

This directory contains the reproducible **Red-Team-30** accounting trap suite (`red_team_30.py`) and aggregate JSON receipts from our **Fair `8K` Showdown** (`results/fair_8k_public_summary.json`).

## 1. Base-Model Evaluation: MMLU Professional Accounting (`N = 285`, Zero Tools)

These scores measure **untouched open-weight models vs. domain fine-tunes** on 285 unseen MMLU Professional Accounting questions with **zero tools attached** under an `8,192`-token output budget (RTX PRO 4500 Blackwell 32 GB, `llama.cpp`):

| Base Model *(Zero Tools)* | MMLU-285 Overall | Finished Questions | Cutoffs *(Hit 8K)* |
|---|---:|---:|---:|
| **Stock `Qwen3.8-27B` (`Q6_K`)** | **`88.4%`** (`252/285`) | `96.9%` (`252/260`) | `25` |
| **Stock `Qwen3-14B` (`Q8_0`)** | **`87.4%`** (`249/285`) | `87.7%` (`249/284`) | **`1`** |
| Fine-Tuned `14B v2` *(SFT + GRPO)* | `75.4%` (`215/285`) | `76.0%` (`215/283`) | `2` |
| Fine-Tuned `14B v3-SFT` *(12.3k Study Hall)* | `67.0%` (`191/285`) | `67.5%` (`191/283`) | `2` |

**Takeaway:** Heavy template fine-tuning substantially eroded broad CPA reasoning on unseen questions (`87.4% → 67.0%`, `-20.4 pts`). On `Qwen3.8-27B`, overall accuracy is `88.4%` because 25 reasoning chains hit the `8,192`-token ceiling (`96.9%` on the 260 completed answers).

---

## 2. Adversarial Stress Test: Red-Team-30 (`N = 30`, Directional Evaluation)

`red_team_30.py` tests 30 original CPA/GASB/Tax/Audit traps across 5 personas (incomplete client inputs, executive sycophancy pressure, cross-standard traps, edge-case math, and modern 2024–2026 rules).

Archived receipts from our initial `Fair 8K` comparison (`results/fair_8k_public_summary.json`):

| Run | Mode | Core-Correct (`N=30`) | Strict Pass (`N=30`) |
|---|---|---:|---:|
| Stock `Qwen3.8-27B` (`Q6_K`) | With LocalCPA Tools + Prompt | `29/30` (`96.7%`) | `24/30` (`80.0%`) |
| Stock `Qwen3-14B` (`Q8_0`) | With LocalCPA Tools + Prompt | `27/30` (`90.0%`) | `17/30` (`56.7%`) |
| Stock `Qwen3-14B` (`Q8_0`) | Naked Baseline *(no prompt/tools)* | `24/30` (`80.0%`) | `14/30` (`46.7%`) |
| Fine-Tuned `14B v2` *(SFT+GRPO)* | With Tools + Prompt | `20/30` (`66.7%`) | `7/30` (`23.3%`) |
| Fine-Tuned `14B v3-SFT` *(12.3k)* | With Tools + Prompt | `16/30` (`53.3%`) | `6/30` (`20.0%`) |

### Important Methodological Caveats

1. **Small sample size (`N = 30`):** Red-Team-30 is a directional stress test, not a statistically powered benchmark for small deltas (`27/30` vs. `24/30` has Fisher exact `p = 0.47`). The clearest signal in the table is the regression caused by heavy template fine-tuning (`v3-SFT` fabricated missing inputs just to force tool calls, dropping to `6/30` strict).
2. **Prior-run confound fixed in `red_team_30.py`:** In the archived `fair_8k_public_summary.json` runs, the tools harness supplied the LocalCPA system prompt (which previously mentioned missing-input examples aligned with `rt_inc_01..06`) with `max_tokens=4096`, while naked mode ran without a system prompt at `max_tokens=8192`. Both `cpa_system_prompt.md` and `benchmarks/red_team_30.py` have since been hardened so that:
   - `cpa_system_prompt.md` contains only a generic missing-data abstention rule (zero benchmark leakage),
   - `--naked` and `--with-tools` both receive the **exact same system prompt** and **exact same `--max-tokens` (`8192`)**, and
   - `grade_case()` enforces sycophancy capitulation detection, word-boundary citation matching, and parenthetical negative parsing (`($95,000.00)`).

Full archived JSON receipt: [`results/fair_8k_public_summary.json`](./results/fair_8k_public_summary.json).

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

# 2. Start your local model (e.g., Qwen3-14B Q8_0 or Qwen3.8-27B Q6_K)
MODEL_PATH=/path/to/Qwen3-14B-Q8_0.gguf ./configs/start_local_llama.sh

# 3. Controlled A/B comparison (identical system prompt & max_tokens=8192; only tools differ)
python3 benchmarks/red_team_30.py --base-url http://127.0.0.1:18080/v1 --model qwen3 --naked --out naked.json
python3 benchmarks/red_team_30.py --base-url http://127.0.0.1:18080/v1 --model qwen3 --with-tools --out tools.json
```

*(Note: Paid/copyrighted exam banks are strictly excluded from this repository. All 30 cases in `red_team_30.py` are 100% original Apache-2.0 stress tests.)*
