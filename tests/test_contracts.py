"""Static contract checks a reviewer/evaluator would run against the repo."""
import json
import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC_HEADER = ("config,run,tenant,requests,input_tokens,output_tokens,rejected_429,quota_overrun_pct,"
               "fallbacks,ttft_p95_ms,served_by_local_pct")


def envoy(name):
    return yaml.safe_load((ROOT / "envoy" / name).read_text())


def http_filters(cfg):
    hcm = cfg["static_resources"]["listeners"][0]["filter_chains"][0]["filters"][0]["typed_config"]
    return [f["name"] for f in hcm["http_filters"]], hcm


def clusters(cfg):
    return {c["name"]: c for c in cfg["static_resources"]["clusters"]}


def test_compose_services_and_healthchecks():
    dc = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    svcs = dc["services"]
    for s in ["envoy", "mock-provider-a", "mock-provider-b", "ollama", "prometheus", "k6", "grafana", "quota"]:
        assert s in svcs, s
        assert "healthcheck" in svcs[s], f"{s} has no healthcheck"


def test_gateway_port_route_and_pool_priority():
    cfg = envoy("envoy_token_quotas.yaml")
    lst = cfg["static_resources"]["listeners"][0]
    assert lst["address"]["socket_address"]["port_value"] == 10000
    _, hcm = http_filters(cfg)
    routes = hcm["route_config"]["virtual_hosts"][0]["routes"]
    chat = next(r for r in routes if r["name"] == "chat_completions")
    assert chat["match"]["path"] == "/v1/chat/completions" and chat["route"]["cluster"] == "llm_pool"
    pool = clusters(cfg)["llm_pool"]["cluster_type"]["typed_config"]["clusters"]
    assert pool == ["provider_a", "provider_b", "local_ollama"]
    rp = chat["route"]["retry_policy"]
    assert "5xx" in rp["retry_on"] and "retriable-status-codes" in rp["retry_on"] and 429 in rp["retriable_status_codes"]
    assert rp["num_retries"] >= 2 and "previous_priorities" in rp["retry_priority"]["name"]


def test_edge_credentials_are_placeholders_not_literals():
    for name in ["envoy_token_quotas.yaml", "envoy_request_limits.yaml"]:
        text = (ROOT / "envoy" / name).read_text()
        bearer = re.findall(r'Bearer ([^"]+)"', text)
        assert bearer and all(b.startswith("${") for b in bearer), bearer
        assert "${PROVIDER_A_API_KEY}" in text and "${PROVIDER_B_API_KEY}" in text
    ex = (ROOT / ".env.example").read_text()
    assert "PROVIDER_A_API_KEY=" in ex and ".env" in (ROOT / ".gitignore").read_text().splitlines()


def test_token_arm_uses_token_meter_not_request_limits():
    names, _ = http_filters(envoy("envoy_token_quotas.yaml"))
    assert "envoy.filters.http.lua" in names and "envoy.filters.http.local_ratelimit" not in names
    assert "/v1/check" in (ROOT / "envoy/lua/token_meter.lua").read_text()


def test_request_arm_limits_by_request_count_50_per_min():
    cfg = envoy("envoy_request_limits.yaml")
    names, hcm = http_filters(cfg)
    assert names[0] == "envoy.filters.http.local_ratelimit"
    rl = hcm["http_filters"][0]["typed_config"]
    tenants = {d["entries"][0]["value"]: d["token_bucket"] for d in rl["descriptors"]}
    for t in ["heavy-tenant", "normal-tenant", "bursty-tenant"]:
        assert tenants[t]["max_tokens"] == 50 and tenants[t]["fill_interval"] == "60s"
    chat = next(r for r in hcm["route_config"]["virtual_hosts"][0]["routes"] if r["name"] == "chat_completions")
    assert chat["route"]["rate_limits"][0]["actions"][0]["request_headers"]["header_name"] == "x-tenant-id"


def test_arms_differ_only_in_admission_control():
    a, b = envoy("envoy_token_quotas.yaml"), envoy("envoy_request_limits.yaml")
    assert clusters(a) == clusters(b)
    _, ha = http_filters(a)
    _, hb = http_filters(b)
    ra = ha["route_config"]["virtual_hosts"][0]["routes"]
    rb = hb["route_config"]["virtual_hosts"][0]["routes"]
    for x, y in zip(ra, rb):
        y = json.loads(json.dumps(y))
        y.get("route", {}).pop("rate_limits", None)
        assert x == y


def test_csv_header_matches_spec_exactly():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gr", ROOT / "scripts/generate_report.py")
    gr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gr)
    assert ",".join(gr.HEADER) == SPEC_HEADER and len(gr.HEADER) == 11


def test_k6_script_defines_three_tenant_scenarios_and_faults():
    js = (ROOT / "load_test.js").read_text()
    t = json.loads((ROOT / "inputs/tenants.json").read_text())["tenants"]
    assert {k for k, v in t.items() if v["load_profile"]} == {"heavy-tenant", "normal-tenant", "bursty-tenant"}
    assert "faultController" in js and "/v1/chat/completions" in js and "x-tenant-id" in js
    s = json.loads((ROOT / "inputs/fault_schedules.json").read_text())["10"]
    assert [(p["start_s"], p["end_s"], p["mode"]) for p in s] == [
        (0, 120, "normal"), (120, 300, "throttle"), (300, 480, "outage"), (480, 600, "normal")]


def test_inputs_hashes_match():
    import hashlib
    for line in (ROOT / "inputs/SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        assert hashlib.sha256((ROOT / "inputs" / name).read_bytes()).hexdigest() == digest, name
