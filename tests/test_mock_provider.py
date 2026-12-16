"""Contract tests for the OpenAI-compatible mock providers (requirement: mock-provider-apis)."""
import json

import pytest
from fastapi.testclient import TestClient

from mock_provider.app import Settings, count_prompt_tokens, create_app

KEY = "test-key"
AUTH = {"authorization": f"Bearer {KEY}"}
BODY = {"model": "gateway-chat", "messages": [{"role": "user", "content": "x" * 400}], "max_tokens": 20}


@pytest.fixture
def client():
    app = create_app(Settings(name="provider-a", expected_api_key=KEY, ttft_ms=0, token_latency_ms=0))
    return TestClient(app)


def test_requires_edge_injected_key(client):
    assert client.post("/v1/chat/completions", json=BODY).status_code == 401
    assert client.post("/v1/chat/completions", json=BODY, headers={"authorization": "Bearer nope"}).status_code == 401


def test_openai_schema_and_usage(client):
    r = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    assert r.status_code == 200
    d = r.json()
    assert d["object"] == "chat.completion" and d["choices"][0]["message"]["role"] == "assistant"
    u = d["usage"]
    assert u["prompt_tokens"] == count_prompt_tokens(BODY["messages"]) == 104
    assert u["completion_tokens"] == 20
    assert u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]
    assert list(d.keys())[-1] == "usage"  # metered from the body tail by the gateway


def test_streaming_includes_usage_when_requested(client):
    body = {**BODY, "stream": True, "stream_options": {"include_usage": True}}
    r = client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = [l[6:] for l in r.text.splitlines() if l.startswith("data: ")]
    assert events[-1] == "[DONE]"
    usage = json.loads(events[-2])["usage"]
    assert usage["completion_tokens"] == 20
    text = "".join(json.loads(e)["choices"][0]["delta"].get("content", "") for e in events[:-2])
    assert len(text.split()) == 20


def test_rejects_bad_payload(client):
    assert client.post("/v1/chat/completions", json={"model": "m"}, headers=AUTH).status_code == 400
    assert client.post("/v1/chat/completions", content=b"{", headers=AUTH).status_code == 400


def test_fault_state_transitions(client):
    for mode, status in [("throttle", 429), ("outage", 503), ("normal", 200)]:
        assert client.post("/admin/fault", json={"mode": mode}).status_code == 200
        r = client.post("/v1/chat/completions", json=BODY, headers=AUTH)
        assert r.status_code == status, mode
        if mode == "throttle":
            assert int(r.headers["retry-after"]) > 0
    assert client.post("/admin/fault", json={"mode": "bogus"}).status_code == 400
    s = client.get("/admin/stats").json()
    assert s["throttled"] == 1 and s["outage"] == 1 and s["ok"] == 1
    # throttled / outage requests are never billed
    assert s["billed_prompt_tokens"] == 104 and s["billed_completion_tokens"] == 20


def test_rpm_limit_throttles_secondary():
    c = TestClient(create_app(Settings(name="provider-b", ttft_ms=0, token_latency_ms=0, rpm_limit=3)))
    codes = [c.post("/v1/chat/completions", json=BODY).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_stall_bills_prompt_but_sends_nothing():
    c = TestClient(create_app(Settings(ttft_ms=0, token_latency_ms=0, stall_seconds=0.01)))
    c.post("/admin/fault", json={"mode": "stall"})
    r = c.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 504
    s = c.get("/admin/stats").json()
    assert s["billed_prompt_tokens"] == 104 and s["billed_completion_tokens"] == 0


def test_metrics_exposed(client):
    client.post("/v1/chat/completions", json=BODY, headers=AUTH)
    m = client.get("/metrics").text
    assert 'mock_billed_tokens_total{provider="provider-a",type="prompt"} 104.0' in m
