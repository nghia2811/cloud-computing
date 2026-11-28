#!/usr/bin/env bash
# =============================================================================
# [CHẠY TRÊN MÁY HOST] — Công việc 3a: bắn tải JMeter vào nhóm VM qua load balancer
#   ./loadtest/run-jmeter.sh <IP_VM_DEVSTACK>          # chế độ CLI, sinh HTML report
#   GUI=1 ./loadtest/run-jmeter.sh <IP_VM_DEVSTACK>    # mở JMeter GUI để demo trực quan
# Tuỳ chỉnh: PEAK_THREADS=30 WORK_MS=300 TOTAL_DURATION=1500 ./loadtest/run-jmeter.sh ...
# =============================================================================
set -euo pipefail
HOST=${1:?Cách dùng: $0 <IP của VM DevStack> (xem bằng: multipass info devstack)}
DIR=$(cd "$(dirname "$0")" && pwd)
command -v jmeter >/dev/null || { echo "Chưa có JMeter. Cài: brew install jmeter"; exit 1; }

PROPS=(-JHOST="$HOST" -JPORT="${PORT:-8088}" -JWORK_MS="${WORK_MS:-200}"
       -JBASE_THREADS="${BASE_THREADS:-2}" -JBASE_THINK_MS="${BASE_THINK_MS:-3000}"
       -JPEAK_THREADS="${PEAK_THREADS:-20}" -JPEAK_DELAY="${PEAK_DELAY:-180}"
       -JPEAK_DURATION="${PEAK_DURATION:-540}" -JTOTAL_DURATION="${TOTAL_DURATION:-1200}")

echo "[i] Kiểm tra load balancer: http://$HOST:${PORT:-8088}/"
curl -s --max-time 10 "http://$HOST:${PORT:-8088}/" || echo "(chưa có backend — vẫn tiếp tục)"
echo

if [ "${GUI:-0}" = "1" ]; then
  exec jmeter -t "$DIR/webapp-load.jmx" "${PROPS[@]}"
fi

OUT="$DIR/results/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
jmeter -n -t "$DIR/webapp-load.jmx" "${PROPS[@]}" -l "$OUT/results.jtl" -e -o "$OUT/report"
echo "[✓] Báo cáo HTML: $OUT/report/index.html"
