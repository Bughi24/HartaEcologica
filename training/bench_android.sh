#!/usr/bin/env bash
# On-device latency of the exported TFLite models, measured with the official
# TFLite / LiteRT benchmark tool (prebuilt "android_aarch64_benchmark_model").
#
# Requirements: adb, phone in USB-debugging mode, the benchmark binary next to
# this script (or path in BENCH_BIN).
#
#   ./bench_android.sh results/clean android_bench.csv
#   python make_tables.py --android-csv android_bench.csv
#
# Close other apps, keep the phone plugged in and at room temperature; note the
# phone model and Android version for the paper.
set -euo pipefail
RES=${1:-results/clean}
OUT=${2:-android_bench.csv}
BIN=${BENCH_BIN:-./android_aarch64_benchmark_model}
THREADS=${THREADS:-4}

adb push "$BIN" /data/local/tmp/benchmark_model >/dev/null
adb shell chmod +x /data/local/tmp/benchmark_model
echo "device,$(adb shell getprop ro.product.model | tr -d '\r'),android,$(adb shell getprop ro.build.version.release | tr -d '\r')" > "${OUT%.csv}_device.txt"
echo "backbone,variant,latency_ms" > "$OUT"

for f in "$RES"/*_aug1_cw1_ft40_s42/tflite/model_*.tflite; do
  run=$(basename "$(dirname "$(dirname "$f")")")
  backbone=${run%%_aug*}
  variant=$(basename "$f" .tflite); variant=${variant#model_}
  adb push "$f" /data/local/tmp/m.tflite >/dev/null
  log=$(adb shell /data/local/tmp/benchmark_model --graph=/data/local/tmp/m.tflite \
        --num_threads="$THREADS" --warmup_runs=10 --num_runs=100 2>&1)
  ms=$(printf '%s\n' "$log" | python3 -c '
import re, sys
t = sys.stdin.read()
m = re.findall(r"Inference \(avg\):\s*([0-9.e+]+)", t) or re.findall(r"avg=([0-9.e+]+)", t)
print(round(float(m[-1]) / 1000, 2) if m else "")')
  echo "$backbone,$variant,$ms" | tee -a "$OUT"
done
adb shell rm -f /data/local/tmp/m.tflite
