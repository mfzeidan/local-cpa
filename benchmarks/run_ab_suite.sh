#!/usr/bin/env bash
# Reproducible Naked vs. LocalCPA-Tools A/B Benchmark Suite
# Run on any local OpenAI-compatible or Ollama server (e.g., Blackwell RTX PRO 4500 / Mac Studio).
#
# Usage:
#   BASE_URL=http://127.0.0.1:11434/v1 MODEL=qwen3:8b ./benchmarks/run_ab_suite.sh
#   BASE_URL=http://127.0.0.1:8080/v1  MODEL=qwen3-14b ./benchmarks/run_ab_suite.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:11434/v1}"
MODEL="${MODEL:-qwen3:8b}"
SAFE_MODEL="$(echo "$MODEL" | tr '/:' '__')"
OUT_DIR="benchmarks/results"
mkdir -p "$OUT_DIR"

echo "=== LocalCPA A/B Benchmark Suite ==="
echo "  Base URL : $BASE_URL"
echo "  Model    : $MODEL"
echo "  Out Dir  : $OUT_DIR"
echo ""

echo "[1/3] Running SMB Write-Up A/B (N=12 exact-cent tasks: naked vs. tools)..."
PYTHONPATH=src python3 benchmarks/smb_ab_bench.py \
  --base-url "$BASE_URL" \
  --model "$MODEL" \
  --mode both \
  --out "$OUT_DIR/smb_ab_${SAFE_MODEL}.json"

echo ""
echo "[2/3] Running Red-Team-30 (N=30 CPA/GASB/Tax traps: --naked)..."
PYTHONPATH=src python3 benchmarks/red_team_30.py \
  --base-url "$BASE_URL" \
  --model "$MODEL" \
  --naked \
  --out "$OUT_DIR/red_team_30_${SAFE_MODEL}_naked.json"

echo ""
echo "[3/3] Running Red-Team-30 (N=30 CPA/GASB/Tax traps: --with-tools)..."
PYTHONPATH=src python3 benchmarks/red_team_30.py \
  --base-url "$BASE_URL" \
  --model "$MODEL" \
  --with-tools \
  --out "$OUT_DIR/red_team_30_${SAFE_MODEL}_tools.json"

echo ""
echo "Done! Receipts saved under $OUT_DIR/"
