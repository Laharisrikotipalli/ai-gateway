"""Unit tests for the tenant token ledger (requirement: tenant-token-quotas)."""
from fastapi.testclient import TestClient

from quota_service.app import QuotaLedger, create_app, load_tenants


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def ledger(mode="token"):
    clk = Clock()
    lg = QuotaLedger({"normal-tenant": 50_000, "heavy-tenant": 200_000}, window_s=3600, clock=clk)
    lg.start_run("token", "1", mode)
    return lg, clk


def test_contract_quotas():
    q = load_tenants("inputs/tenants.json")
    assert q["heavy-tenant"] == 200_000 and q["normal-tenant"] == 50_000 and q["bursty-tenant"] == 50_000


def test_rejects_once_quota_would_be_exceeded():
    lg, _ = ledger()
    n = 0
    while True:
        status, _ = lg.check("normal-tenant", 4_100, f"r{n}")
        if status == 429:
            break
        lg.record(f"r{n}", "normal-tenant", "provider-a", 200, 1, 2_100, 2_000, False)
        n += 1
    st = lg.stats()["tenants"]["normal-tenant"]
    assert n == 12 and st["input_tokens"] + st["output_tokens"] == 12 * 4_100 <= 50_000
    assert st["rejected_quota"] == 1


def test_reservations_bound_inflight_overrun():
    lg, _ = ledger()
    admitted = sum(lg.check("normal-tenant", 4_000, f"r{i}")[0] == 200 for i in range(30))
    assert admitted == 12  # 12 * 4000 = 48k reserved; the 13th would exceed 50k


def test_request_mode_never_rejects_but_still_meters():
    lg, _ = ledger("request")
    for i in range(100):
        assert lg.check("normal-tenant", 5_000, f"r{i}")[0] == 200
        lg.record(f"r{i}", "normal-tenant", "provider-b", 200, 2, 3_000, 2_000, False)
    st = lg.stats()["tenants"]["normal-tenant"]
    assert st["input_tokens"] + st["output_tokens"] == 500_000
    assert st["fallbacks"] == 100 and st["retries"] == 100


def test_window_rolls_and_reservation_ttl():
    lg, clk = ledger()
    lg.check("normal-tenant", 49_000, "a")
    lg.record("a", "normal-tenant", "provider-a", 200, 1, 49_000, 0, False)
    assert lg.check("normal-tenant", 2_000, "b")[0] == 429
    clk.t += 3600
    assert lg.check("normal-tenant", 2_000, "c")[0] == 200
    clk.t += 601  # never settled -> reservation expires
    assert lg.reserved("normal-tenant") == 0


def test_unknown_tenant_forbidden_and_failures_release():
    lg, _ = ledger()
    assert lg.check("nobody", 1, "x")[0] == 403
    lg.check("normal-tenant", 40_000, "y")
    lg.record("y", "normal-tenant", "none", 503, 3, 0, 0, False)
    assert lg.reserved("normal-tenant") == 0 and lg.stats()["tenants"]["normal-tenant"]["errors"] == 1


def test_http_api_and_labelled_metrics():
    lg, _ = ledger()
    c = TestClient(create_app(lg))
    assert c.post("/admin/run", json={"config": "token", "run": "2", "mode": "token"}).status_code == 200
    assert c.post("/v1/check", params={"tenant": "normal-tenant", "est": 100, "rid": "q"}).status_code == 200
    c.post("/v1/record", json={"rid": "q", "tenant": "normal-tenant", "backend": "local-ollama", "status": 200,
                               "attempts": 3, "prompt_tokens": 60, "completion_tokens": 40})
    r = c.post("/v1/check", params={"tenant": "normal-tenant", "est": 60_000, "rid": "z"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    m = c.get("/metrics").text
    assert 'gateway_tokens_total{backend="local-ollama",config="token",run="2",tenant="normal-tenant",type="input"} 60.0' in m
    assert 'gateway_fallbacks_total{config="token",run="2",tenant="normal-tenant"} 1.0' in m
    assert 'gateway_quota_rejections_total{config="token",run="2",tenant="normal-tenant"} 1.0' in m
