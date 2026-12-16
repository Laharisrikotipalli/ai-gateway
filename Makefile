SHELL := /bin/bash
export HOST_UID := $(shell id -u)
export HOST_GID := $(shell id -g)
RUNS ?= 3
RUN_MINUTES ?= 10

.PHONY: help env up wait down logs smoke test test-live scan bench bench-full report real-headers fault-status clean aigw-run

help:          ## list targets
	@grep -E '^[a-z-]+:.*##' Makefile | sed 's/:.*## /\t/'

env:           ## create .env from .env.example if missing
	@[ -f .env ] || { cp .env.example .env; echo "created .env — edit keys (REAL_PROVIDER_API_KEY for the real-header capture)"; }

up: env        ## build + start gateway, mocks, ledger, ollama, prometheus, grafana, k6; fail if not healthy in 300 s
	docker compose up -d --build
	scripts/wait_healthy.sh 300

wait:          ## wait for all services to be healthy
	scripts/wait_healthy.sh 300

down:          ## stop the stack (keeps the model volume)
	docker compose down

logs:          ## tail gateway access logs
	docker compose logs -f envoy

smoke:         ## live functional checks for every core requirement -> results/smoke.log
	scripts/smoke.sh

test:          ## unit + contract tests (no docker needed)
	python3 -m pytest -m "not live"

test-live:     ## integration tests against the running stack
	GATEWAY_URL=http://localhost:10000 python3 -m pytest -m live tests/integration

scan:          ## secret scan (also runs in CI)
	python3 scripts/scan_secrets.py

bench:         ## 2 configs x RUNS x compressed 10-min fault schedule (~70 min) -> results/*.csv
	RUNS=$(RUNS) RUN_MINUTES=$(RUN_MINUTES) scripts/run_bench.sh

bench-full:    ## 2 configs x 3 runs x 1-hour scenario (~6.5 h)
	RUNS=3 RUN_MINUTES=60 scripts/run_bench.sh

report:        ## rebuild results/*.csv + summary from raw artifacts and Prometheus
	python3 scripts/generate_report.py

real-headers:  ## human gate: one real request through the gateway -> results/real_headers.txt
	scripts/capture_real_headers.sh

fault-status:  ## show mock fault modes
	python3 scripts/fault_inject.py status

aigw-run:      ## optional: run the Envoy AI Gateway reference config (needs aigw CLI installed)
	@command -v aigw >/dev/null || { echo "install the aigw CLI (pin a version) first"; exit 1; }
	aigw version; set -a; . ./.env; set +a; aigw run aigw/aigw_reference.yaml

clean:         ## remove the stack, volumes and raw run artifacts
	docker compose down -v
	rm -f results/raw/*.json results/raw/*.jsonl
