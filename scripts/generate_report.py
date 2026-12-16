#!/usr/bin/env python3
"""Aggregate Prometheus + k6 summaries + ledger/mock snapshots into results/*.csv.

Outputs
  results/gateway.csv        the contract (exact 11-column header), one row per config x run x tenant
  results/gateway_extra.csv  per-tenant diagnostics incl. the NAIVE request-count metric (induced mistake)
  results/runs.csv           per-run: duplicate spend, local backstop queue depth/overflow
  results/phases.csv         per-run TTFT by fault phase (baseline/throttle/outage/...)
  results/summary.md         mean ± sd across runs; also injected into README.md between markers

Token, fallback and served-by numbers come from PromQL (gateway_* series carry
config/run labels, so a max_over_time per series is exact). If Prometheus is not
reachable the ledger snapshot saved by the harness is used and token_source says so.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import re
import statistics
import urllib.parse
import urllib.request

HEADER = ["config", "run", "tenant", "requests", "input_tokens", "output_tokens", "rejected_429",
          "quota_overrun_pct", "fallbacks", "ttft_p95_ms", "served_by_local_pct"]
EXTRA_HEADER = ["config", "run", "tenant", "ok", "errors_non_429", "retries", "served_provider_a",
                "served_provider_b", "served_local", "estimated_usage_responses", "intended_budget_tokens",
                "consumed_tokens", "naive_request_budget_used_pct", "naive_within_request_limit",
                "token_source"]
RUNS_HEADER = ["config", "run", "duration_s", "provider_billed_tokens", "gateway_provider_tokens",
               "duplicate_spend_tokens", "duplicate_spend_pct", "local_active_max", "local_pending_max",
               "local_overflow_total", "local_requests_total"]
PHASE_HEADER = ["config", "run", "phase", "requests", "ok", "ttft_p50_ms", "ttft_p95_ms"]
LOCAL = "local-ollama"


def prom_query(base: str, query: str, at: float) -> list | None:
    url = f"{base}/api/v1/query?" + urllib.parse.urlencode({"query": query, "time": f"{at:.0f}"})
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.load(r)
        return data["data"]["result"] if data.get("status") == "success" else None
    except (OSError, ValueError, KeyError):
        return None


def prom_sum(result: list | None, *labels: str) -> dict:
    out: dict = {}
    for s in result or []:
        key = tuple(s["metric"].get(l, "") for l in labels)
        out[key] = out.get(key, 0.0) + float(s["value"][1])
    return out


def k6_value(metrics: dict, name: str, stat: str = "count") -> float:
    m = metrics.get(name)
    if not m:
        return 0.0
    v = m.get("values", {}).get(stat)
    return 0.0 if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def fmt(x: float, nd: int = 1) -> str:
    return f"{x:.{nd}f}"


def mean_sd(vals: list[float]) -> str:
    if not vals:
        return "–"
    m = statistics.fmean(vals)
    return f"{m:,.1f} ± {statistics.stdev(vals):,.1f}" if len(vals) > 1 else f"{m:,.1f}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results")
    ap.add_argument("--prometheus", default=os.getenv("PROMETHEUS_URL", "http://localhost:9090"))
    ap.add_argument("--readme", default="README.md")
    a = ap.parse_args()
    raw = os.path.join(a.results, "raw")
    tenants_cfg = load("inputs/tenants.json")
    quotas = {t: c["token_quota_per_hour"] for t, c in tenants_cfg["tenants"].items() if c.get("load_profile")}
    req_limit = tenants_cfg["request_limit_per_min"]

    rows, extra, runs, phases = [], [], [], []
    metas = sorted(glob.glob(os.path.join(raw, "meta_*_run*.json")))
    if not metas:
        raise SystemExit(f"no runs in {raw}; run `make bench` first")
    for mp in metas:
        meta = load(mp)
        cfg, run = meta["config"], str(meta["run"])
        start, end = float(meta["start"]), float(meta["end"])
        dur = max(1.0, end - start)
        at, window = end + 15, int(end + 15 - start) + 5
        k6 = load(os.path.join(raw, f"k6_{cfg}_run{run}.json"))["metrics"]
        ledger = load(os.path.join(raw, f"ledger_{cfg}_run{run}.json"))
        sel = f'config="{cfg}",run="{run}"'

        def pdelta(selector, *labels):
            end_v = prom_sum(prom_query(a.prometheus, selector, at), *labels)
            if not end_v:
                return {}
            begin_v = prom_sum(prom_query(a.prometheus, selector, start - 1), *labels)
            return {k: v - begin_v.get(k, 0.0) for k, v in end_v.items()}

        tok = pdelta(f"gateway_tokens_total{{{sel}}}", "tenant", "backend", "type")
        served = pdelta(f'gateway_requests_total{{{sel},status="200"}}', "tenant", "backend")
        fb = pdelta(f"gateway_fallbacks_total{{{sel}}}", "tenant")
        rt = pdelta(f"gateway_retries_total{{{sel}}}", "tenant")
        source = "prometheus" if tok else "ledger_snapshot"

        gw_provider_tokens = 0.0
        for t, quota in quotas.items():
            lt = ledger["tenants"].get(t, {})
            if source == "prometheus":
                inp = sum(v for (tt, _, ty), v in tok.items() if tt == t and ty == "input")
                out = sum(v for (tt, _, ty), v in tok.items() if tt == t and ty == "output")
                by_backend = {b: v for (tt, b), v in served.items() if tt == t}
                fallbacks, retries = fb.get((t,), 0.0), rt.get((t,), 0.0)
                gw_provider_tokens += sum(v for (tt, b, _), v in tok.items() if tt == t and b.startswith("provider-"))
            else:
                inp, out = lt.get("input_tokens", 0), lt.get("output_tokens", 0)
                by_backend = lt.get("by_backend", {})
                fallbacks, retries = lt.get("fallbacks", 0), lt.get("retries", 0)
                gw_provider_tokens += sum(v for b, v in lt.get("tokens_by_backend", {}).items() if b.startswith("provider-"))

            sent = k6_value(k6, f"tenant_requests{{tenant:{t}}}")
            ok = k6_value(k6, f"tenant_ok{{tenant:{t}}}")
            r429 = k6_value(k6, f"tenant_429{{tenant:{t}}}")
            errs = k6_value(k6, f"tenant_errors{{tenant:{t}}}")
            ttft95 = k6_value(k6, f"ttft_ms{{tenant:{t}}}", "p(95)")
            served_ok = sum(by_backend.values())
            local_pct = 100.0 * by_backend.get(LOCAL, 0) / served_ok if served_ok else 0.0
            budget = quota * max(1, math.ceil(dur / int(ledger.get("window_s", 3600))))
            consumed = inp + out
            overrun = max(0.0, (consumed - budget) / budget * 100.0)
            allowed_requests = req_limit * dur / 60.0
            admitted = sent - r429
            rows.append([cfg, run, t, int(sent), int(inp), int(out), int(r429), fmt(overrun, 2), int(fallbacks),
                         fmt(ttft95, 1), fmt(local_pct, 2)])
            extra.append([cfg, run, t, int(ok), int(errs), int(retries), int(by_backend.get("provider-a", 0)),
                          int(by_backend.get("provider-b", 0)), int(by_backend.get(LOCAL, 0)),
                          int(lt.get("estimated_usage", 0)), int(budget), int(consumed),
                          fmt(100.0 * admitted / allowed_requests if allowed_requests else 0, 1),
                          str(admitted <= allowed_requests * 1.02).lower(), source])

        billed = 0.0
        for p in ("provider-a", "provider-b"):
            f = os.path.join(raw, f"mock_{p}_{cfg}_run{run}.json")
            if os.path.exists(f):
                m = load(f)
                billed += m["billed_prompt_tokens"] + m["billed_completion_tokens"]
        dup = max(0.0, billed - gw_provider_tokens)
        envq = lambda q: prom_sum(prom_query(a.prometheus, q, at)).get((), 0.0)  # noqa: E731
        oc = 'envoy_cluster_name="local_ollama"'
        runs.append([cfg, run, int(dur), int(billed), int(gw_provider_tokens), int(dup),
                     fmt(100.0 * dup / billed if billed else 0, 2),
                     int(envq(f"max(max_over_time(envoy_cluster_upstream_rq_active{{{oc}}}[{window}s]))")),
                     int(envq(f"max(max_over_time(envoy_cluster_upstream_rq_pending_active{{{oc}}}[{window}s]))")),
                     int(envq(f"max(max_over_time(envoy_cluster_upstream_rq_pending_overflow{{{oc}}}[{window}s]))")),
                     int(envq(f"max(max_over_time(envoy_cluster_upstream_rq_total{{{oc}}}[{window}s]))"))])

        for name in sorted({re.sub(r".*\{phase:(.*)\}", r"\1", k) for k in k6 if k.startswith("ttft_ms{phase:")}):
            phases.append([cfg, run, name, int(k6_value(k6, f"tenant_requests{{phase:{name}}}")),
                           int(k6_value(k6, f"tenant_ok{{phase:{name}}}")),
                           fmt(k6_value(k6, f"ttft_ms{{phase:{name}}}", "med")),
                           fmt(k6_value(k6, f"ttft_ms{{phase:{name}}}", "p(95)"))])

    def write(name: str, header: list, data: list) -> None:
        with open(os.path.join(a.results, name), "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(data)
    write("gateway.csv", HEADER, rows)
    write("gateway_extra.csv", EXTRA_HEADER, extra)
    write("runs.csv", RUNS_HEADER, runs)
    write("phases.csv", PHASE_HEADER, phases)

    # ---- summary ----------------------------------------------------------
    md = ["### Results (auto-generated by `scripts/generate_report.py` — do not edit by hand)", "",
          f"Runs: {len(metas)} · source: `results/gateway.csv`, `results/gateway_extra.csv`, "
          "`results/runs.csv`, `results/phases.csv` · hardware: `results/environment.txt`", "",
          "**Per tenant (mean ± sd across runs)**", "",
          "| config | tenant | requests | input_tokens | output_tokens | rejected_429 | quota_overrun_pct | naive request-budget used % | fallbacks | ttft_p95_ms | served_by_local_pct |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    groups: dict = {}
    for r, e in zip(rows, extra):
        groups.setdefault((r[0], r[2]), []).append((r, e))
    for (cfg, t), items in sorted(groups.items()):
        col = lambda i: [float(x[0][i]) for x in items]  # noqa: E731
        md.append(f"| {cfg} | {t} | {mean_sd(col(3))} | {mean_sd(col(4))} | {mean_sd(col(5))} | {mean_sd(col(6))} | "
                  f"{mean_sd(col(7))} | {mean_sd([float(x[1][12]) for x in items])} | {mean_sd(col(8))} | "
                  f"{mean_sd(col(9))} | {mean_sd(col(10))} |")
    md += ["", "**Per run: duplicate spend and local backstop saturation**", "",
           "| config | run | provider-billed tokens | gateway-metered provider tokens | duplicate spend (tokens) | duplicate % | local in-flight max | local pending max | local overflow (503) | local requests |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    md += [f"| {' | '.join(map(str, r[:2] + r[3:]))} |" for r in runs]
    md += ["", "**TTFT by fault phase (ms, all tenants)**", "", "| config | run | phase | requests | ok | p50 | p95 |",
           "|---|---|---|---|---|---|---|"]
    md += [f"| {' | '.join(map(str, p))} |" for p in phases]
    text = "\n".join(md) + "\n"
    with open(os.path.join(a.results, "summary.md"), "w", encoding="utf-8") as fh:
        fh.write(text)
    if os.path.exists(a.readme):
        readme = open(a.readme, encoding="utf-8").read()
        new = re.sub(r"(<!-- RESULTS:START -->\n).*?(<!-- RESULTS:END -->)", lambda m: m.group(1) + text + m.group(2),
                     readme, flags=re.S)
        open(a.readme, "w", encoding="utf-8").write(new)
    print(f"wrote {len(rows)} rows to {a.results}/gateway.csv (token source: {rows and extra[0][-1]})")


if __name__ == "__main__":
    main()
