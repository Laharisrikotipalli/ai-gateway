#!/usr/bin/env bash
# Record versions + hardware so absolute numbers can be interpreted.
set -uo pipefail
echo "captured_at: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "git_commit: $(git rev-parse --short HEAD 2>/dev/null || echo n/a)"
echo "host: $(uname -srm)"
echo "cpus: $(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null)"
echo "memory: $(free -h 2>/dev/null | awk '/Mem:/{print $2}' || sysctl -n hw.memsize 2>/dev/null)"
echo "cpu_model: $(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2 | xargs || sysctl -n machdep.cpu.brand_string 2>/dev/null)"
echo "docker: $(docker version --format '{{.Server.Version}}' 2>/dev/null)"
echo "images:"
docker compose images 2>/dev/null | tail -n +2 | awk '{print "  - "$1": "$2":"$3}'
echo "ollama_model: $(grep -E '^OLLAMA_MODEL=' .env 2>/dev/null | cut -d= -f2)"
echo "inputs_sha256:"; sed 's/^/  /' inputs/SHA256SUMS
