#!/usr/bin/env bash
# Start a 100% local, zero-cloud-egress OpenAI-compatible LLM server via llama.cpp.
# Recommended models (Fair 8K Truth Showdown verified):
#   - 16-24 GB VRAM / Apple Silicon 16-32 GB: Qwen3-14B Q8_0 (87.4% MMLU, 91.3% Open CPE, 1 cutoff)
#   - 32+ GB VRAM / Apple Silicon 64+ GB:    Qwen3.8-27B Q6_K (96.9% finished MMLU, 96.7% Red-Team w/ tools)
#
# Usage:
#   MODEL_PATH=/path/to/Qwen3-14B-Q8_0.gguf ./configs/start_local_llama.sh
set -euo pipefail

MODEL_PATH="${MODEL_PATH:?Set MODEL_PATH to your local GGUF file}"
PORT="${PORT:-18080}"
CTX="${CTX:-32768}"
MAX_PREDICT="${MAX_PREDICT:-8192}"

exec llama-server \
  -m "$MODEL_PATH" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --ctx-size "$CTX" \
  --n-predict "$MAX_PREDICT" \
  --n-gpu-layers 999 \
  --flash-attn on \
  --jinja \
  --reasoning-preserve \
  -ctk q8_0 -ctv q8_0
