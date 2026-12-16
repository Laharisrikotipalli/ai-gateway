"""Secret scan gate + offline end-to-end test of the report pipeline."""
import csv
import importlib.util
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repository_has_no_secrets():
    assert load("scan_secrets").scan() == []


def test_scanner_catches_a_planted_key(tmp_path):
    (tmp_path / "leak.py").write_text('KEY = "gsk_' + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4" + '"\n')
    assert load("scan_secrets").scan(tmp_path)


def _write_run(raw, cfg, run, heavy_tokens):
    tenants = {}
    for t, tok in [("heavy-tenant", heavy_tokens), ("normal-tenant", 20_000), ("bursty-tenant", 40_000)]:
        tenants[t] = {"input_tokens": int(tok * 0.9), "output_tokens": int(tok * 0.1), "by_backend":
                      {"provider-a": 80, "provider-b": 15, "local-ollama": 5}, "fallbacks": 20, "retries": 22,
                      "estimated_usage": 1, "tokens_by_backend": {"provider-a": tok * 0.8, "provider-b": tok * 0.15,
                                                                  "local-ollama": tok * 0.05}}
    (raw / f"ledger_{cfg}_run{run}.json").write_text(json.dumps({"window_s": 3600, "tenants": tenants}))
    metrics = {}
    for t in tenants:
        for m, v in [("tenant_requests", 120), ("tenant_ok", 100), ("tenant_429", 20), ("tenant_errors", 0)]:
            metrics[f"{m}{{tenant:{t}}}"] = {"values": {"count": v}}
        metrics[f"ttft_ms{{tenant:{t}}}"] = {"values": {"p(95)": 900.0, "med": 150.0}}
    for p in ["baseline", "outage"]:
        metrics[f"ttft_ms{{phase:{p}}}"] = {"values": {"p(95)": 1500.0, "med": 200.0}}
        metrics[f"tenant_ok{{phase:{p}}}"] = {"values": {"count": 50}}
        metrics[f"tenant_requests{{phase:{p}}}"] = {"values": {"count": 60}}
    (raw / f"k6_{cfg}_run{run}.json").write_text(json.dumps({"metrics": metrics}))
    for p, billed in [("provider-a", 0.82), ("provider-b", 0.15)]:
        (raw / f"mock_{p}_{cfg}_run{run}.json").write_text(json.dumps(
            {"billed_prompt_tokens": int(heavy_tokens * billed), "billed_completion_tokens": 0}))
    (raw / f"meta_{cfg}_run{run}.json").write_text(json.dumps(
        {"config": cfg, "run": run, "start": 0, "end": 600, "run_minutes": 10}))


def test_report_end_to_end_offline(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    _write_run(raw, "request", 1, 1_000_000)
    _write_run(raw, "token", 1, 199_000)
    readme = tmp_path / "README.md"
    readme.write_text("x\n<!-- RESULTS:START -->\nold\n<!-- RESULTS:END -->\ny\n")
    subprocess.run([sys.executable, str(ROOT / "scripts/generate_report.py"), "--results", str(tmp_path),
                    "--prometheus", "http://127.0.0.1:9", "--readme", str(readme)], check=True, cwd=ROOT)
    rows = list(csv.DictReader(open(tmp_path / "gateway.csv")))
    assert len(rows) == 6 and list(rows[0].keys()) == load("generate_report").HEADER
    heavy = {r["config"]: r for r in rows if r["tenant"] == "heavy-tenant"}
    assert float(heavy["request"]["quota_overrun_pct"]) == 400.0
    assert float(heavy["token"]["quota_overrun_pct"]) == 0.0
    assert float(heavy["token"]["served_by_local_pct"]) == 5.0
    for r in rows:
        for k in load("generate_report").HEADER[3:]:
            float(r[k])
    assert "old" not in readme.read_text() and "quota_overrun_pct" in readme.read_text()
    assert (tmp_path / "runs.csv").exists() and (tmp_path / "phases.csv").exists()
