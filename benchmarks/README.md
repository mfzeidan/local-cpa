# LocalCPA Benchmarks & Reproducible Receipts

This directory contains the reproducible **Red-Team-30** accounting trap suite and aggregate JSON receipts from our **Fair `8K` No-Cutoff Truth Showdown**.

## Headline Finding: Why Deterministic Tools Beat Heavy Template Fine-Tuning

When we compared untouched open-weight models (`Qwen3-14B`, `Qwen3.8-27B`) against our own domain fine-tunes (`v2`, `v3-SFT`) under an unrestricted **8,192-token** thinking budget on an RTX PRO 4500 Blackwell (32 GB VRAM, `llama.cpp`):

| Model | MMLU-285 Overall | MMLU-285 *(Finished Qs)* | Cutoffs | Red-Team-30 *(Core-Correct)* | Red-Team-30 *(Strict)* |
|---|---:|---:|---:|---:|---:|
| **Stock `Qwen3.8-27B` (`Q6_K`) + Tools** | **`88.4%`** (`252/285`) | **`96.9%`** (`252/260`) | `25` | **`96.7%`** (`29/30`) | **`80.0%`** (`24/30`) |
| **Stock `Qwen3-14B` (`Q8_0`) + Tools** | **`87.4%`** (`249/285`) | **`87.7%`** (`249/284`) | **`1`** | **`90.0%`** (`27/30`) | **`56.7%`** (`17/30`) |
| Stock `Qwen3-14B` (`Q8_0`) Naked | `87.4%` (`249/285`) | `87.7%` (`249/284`) | `1` | `80.0%` (`24/30`) | `46.7%` (`14/30`) |
| Fine-Tuned `14B v2` *(SFT + GRPO)* + Tools | `75.4%` (`215/285`) | `76.0%` (`215/283`) | `2` | `66.7%` (`20/30`) | `23.3%` (`7/30`) |
| Fine-Tuned `14B v3-SFT` *(12.3k Study Hall)* + Tools | `67.0%` (`191/285`) | `67.5%` (`191/283`) | `2` | `53.3%` (`16/30`) | `20.0%` (`6/30`) |

**Key lesson:** Heavy template fine-tuning eroded broad CPA reasoning (`87.4% → 67.0%`) and taught the model to **fabricate missing inputs just to force tool calls** (crashing `v3-SFT` from `18/30` naked down to `6/30` with tools). Untouched stock `Qwen3.8-27B` + deterministic LocalCPA tools scored **`6/6 (100%)`** on missing-data traps and **`29/30 (96.7%)`** core-correct overall.

Full aggregate JSON receipt: [`results/fair_8k_public_summary.json`](./results/fair_8k_public_summary.json).

---

## Reproduce Red-Team-30 Locally

```bash
# 1. Sanity-check all 30 cases offline
python3 benchmarks/red_team_30.py --self-check

# 2. Start your local model (e.g., Qwen3-14B Q8_0 or Qwen3.8-27B Q6_K)
MODEL_PATH=/path/to/Qwen3-14B-Q8_0.gguf ./configs/start_local_llama.sh

# 3. Compare Naked vs. LocalCPA Tools side-by-side
python3 benchmarks/red_team_30.py --base-url http://127.0.0.1:18080/v1 --model qwen3 --naked
python3 benchmarks/red_team_30.py --base-url http://127.0.0.1:18080/v1 --model qwen3 --out my_results.json
```

*(Note: Paid/copyrighted exam banks are strictly excluded from this repository. All 30 cases in `red_team_30.py` are 100% original Apache-2.0 stress tests.)*
