#!/bin/sh
# Render ${VAR} placeholders from the environment (.env via compose) into a
# private copy of the selected config, then exec Envoy. Secrets exist only in
# the container's memory/tmpfs — never in the repository.
set -eu
CONFIG="${ENVOY_CONFIG:-envoy_token_quotas.yaml}"
SRC="/etc/envoy/src/${CONFIG}"
OUT="/tmp/envoy.yaml"
[ -f "$SRC" ] || { echo "config not found: $SRC" >&2; exit 1; }

: "${PROVIDER_A_API_KEY:?PROVIDER_A_API_KEY must be set (see .env.example)}"
: "${PROVIDER_B_API_KEY:?PROVIDER_B_API_KEY must be set (see .env.example)}"
REAL_PROVIDER_API_KEY="${REAL_PROVIDER_API_KEY:-}"
REAL_PROVIDER_HOST="${REAL_PROVIDER_HOST:-api.groq.com}"
REAL_PROVIDER_PATH="${REAL_PROVIDER_PATH:-/openai/v1/chat/completions}"

esc() { printf '%s' "$1" | sed -e 's/[|&\\]/\\&/g'; }

sed -e "s|\${PROVIDER_A_API_KEY}|$(esc "$PROVIDER_A_API_KEY")|g" \
    -e "s|\${PROVIDER_B_API_KEY}|$(esc "$PROVIDER_B_API_KEY")|g" \
    -e "s|\${REAL_PROVIDER_API_KEY}|$(esc "$REAL_PROVIDER_API_KEY")|g" \
    -e "s|\${REAL_PROVIDER_HOST}|$(esc "$REAL_PROVIDER_HOST")|g" \
    -e "s|\${REAL_PROVIDER_PATH}|$(esc "$REAL_PROVIDER_PATH")|g" \
    "$SRC" > "$OUT"
chmod 600 "$OUT"
if grep -q '\${' "$OUT"; then echo "unrendered placeholder in $OUT" >&2; grep -n '\${' "$OUT" | sed 's/Bearer .*/Bearer ***/' >&2; exit 1; fi

echo "starting envoy with ${CONFIG}"
exec envoy -c "$OUT" --log-level "${ENVOY_LOG_LEVEL:-info}" --service-cluster ai-gateway --service-node "${HOSTNAME:-envoy}"
