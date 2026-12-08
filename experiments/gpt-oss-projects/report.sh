#!/usr/bin/env bash
# Whole-program numbers for every copy run.sh searched: plain build vs oqed-cc build of its lock, 11 alternating runs
# (oqed report). No model; needs a quiet CPU.
set -euo pipefail
OQED=$(cd "$(dirname "$0")/../.." && pwd)
for dir in "${ROOT:-$HOME/oqed-real}"/*-*/; do
    [ -s "$dir/oqed.lock" ] || { echo "== $dir: no entries"; continue; }
    echo "== $dir"
    (cd "$dir" && uv run --project "$OQED" oqed report . 2>&1 | tee report.log | tail -8)
done
