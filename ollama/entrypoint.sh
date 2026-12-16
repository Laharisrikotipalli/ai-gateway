#!/bin/sh
set -eu
MODEL="${OLLAMA_MODEL:-qwen2.5:0.5b}"
rm -f /tmp/ollama-ready
ollama serve &
PID=$!
i=0
until ollama list >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -gt 120 ] && { echo "ollama did not start" >&2; exit 1; }
  sleep 1
done
if [ -s /import/model.gguf ]; then
  echo "importing /import/model.gguf as gateway-chat"
  cat > /tmp/Modelfile <<'MF'
FROM /import/model.gguf
TEMPLATE """{{ if .System }}<|im_start|>system
{{ .System }}<|im_end|>
{{ end }}{{ if .Prompt }}<|im_start|>user
{{ .Prompt }}<|im_end|>
{{ end }}<|im_start|>assistant
"""
PARAMETER stop "<|im_end|>"
MF
  ollama create gateway-chat -f /tmp/Modelfile
else
  n=0
  until ollama pull "${MODEL}"; do
    n=$((n + 1)); [ "$n" -ge 60 ] && { echo "pull failed" >&2; exit 1; }
    echo "pull failed, retry $n in 10s"; sleep 10
  done
  ollama cp "${MODEL}" gateway-chat
fi
ollama run gateway-chat "Reply with OK." >/dev/null 2>&1 || true
touch /tmp/ollama-ready
echo "ollama ready: gateway-chat"
wait "$PID"
