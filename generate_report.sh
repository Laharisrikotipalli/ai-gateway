#!/usr/bin/env bash
# Thin wrapper kept for the task contract: queries Prometheus + parses k6 JSON -> results/gateway.csv
set -euo pipefail
cd "$(dirname "$0")"
exec python3 scripts/generate_report.py "$@"
