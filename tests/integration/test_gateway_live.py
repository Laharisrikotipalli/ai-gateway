"""Live checks against the running stack: `GATEWAY_URL=http://localhost:10000 pytest -m live`."""
import json
import os
import urllib.error
import urllib.request

import pytest

GW = os.getenv("GATEWAY_URL")
pytestmark = [pytest.mark.live, pytest.mark.skipif(not GW, reason="GATEWAY_URL not set")]


def post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def fault(port, mode):
    post(f"http://localhost:{port}/admin/fault", {"mode": mode})


BODY = {"model": "gateway-chat", "messages": [{"role": "user", "content": "Say OK"}], "max_tokens": 8}


@pytest.fixture(autouse=True)
def reset():
    post("http://localhost:8000/admin/run", {"config": "live-test", "run": "0", "mode": "token"})
    fault(8081, "normal"); fault(8082, "normal")
    yield
    fault(8081, "normal"); fault(8082, "normal")


def test_primary_route():
    s, h, _ = post(f"{GW}/v1/chat/completions", BODY, {"x-tenant-id": "normal-tenant"})
    assert s == 200 and h.get("x-served-by") == "provider-a"


@pytest.mark.parametrize("mode", ["throttle", "outage"])
def test_fallback_to_b(mode):
    fault(8081, mode)
    s, h, _ = post(f"{GW}/v1/chat/completions", BODY, {"x-tenant-id": "normal-tenant"})
    assert s == 200 and h.get("x-served-by") == "provider-b"


def test_fallback_to_local():
    fault(8081, "outage"); fault(8082, "outage")
    s, h, _ = post(f"{GW}/v1/chat/completions", BODY, {"x-tenant-id": "normal-tenant"})
    assert s == 200 and h.get("x-served-by") == "local-ollama"


def test_normal_tenant_quota():
    big = {**BODY, "messages": [{"role": "user", "content": "w " * 8000}], "max_tokens": 2000}
    codes = [post(f"{GW}/v1/chat/completions", big, {"x-tenant-id": "normal-tenant"})[0] for _ in range(20)]
    assert 429 in codes and codes.index(429) <= 12
