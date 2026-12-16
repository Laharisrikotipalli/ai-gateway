"""OpenAI-compatible mock LLM provider with stateful fault injection.

Serves POST /v1/chat/completions (stream and non-stream) and returns a valid
ChatCompletion including the `usage` object. Fault modes (switchable at runtime
via POST /admin/fault or at boot via FAULT_MODE):

  normal   -> 200 with deterministic usage (output tokens == max_tokens, capped)
  throttle -> 429 + Retry-After (no tokens billed)
  outage   -> 503 immediately (no tokens billed; never hangs worker threads)
  stall    -> provider bills the prompt, then never sends headers
              ("stream idle before first token"); the gateway must time out and
              fall back, which is where duplicate spend comes from.

An optional RPM_LIMIT models a free-tier secondary that throttles on its own.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import time
import uuid
from collections import deque
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, generate_latest

VALID_MODES = ("normal", "throttle", "outage", "stall")
WORDS = ("gateway quota token envoy tenant fallback latency budget cluster retry "
         "priority backend provider metric window bucket stream chunk usage model").split()


@dataclass
class Settings:
    name: str = "provider-a"
    expected_api_key: str = ""
    ttft_ms: float = 120.0
    token_latency_ms: float = 0.5
    rpm_limit: int = 0
    default_max_tokens: int = 128
    max_output_tokens: int = 4096
    stall_seconds: float = 120.0
    retry_after_s: int = 30
    fault_mode: str = "normal"
    seed: int = 42

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.getenv
        return cls(
            name=e("PROVIDER_NAME", "provider-a"),
            expected_api_key=e("EXPECTED_API_KEY", ""),
            ttft_ms=float(e("TTFT_MS", "120")),
            token_latency_ms=float(e("TOKEN_LATENCY_MS", "0.5")),
            rpm_limit=int(e("RPM_LIMIT", "0")),
            default_max_tokens=int(e("DEFAULT_MAX_TOKENS", "128")),
            max_output_tokens=int(e("MAX_OUTPUT_TOKENS", "4096")),
            stall_seconds=float(e("STALL_SECONDS", "120")),
            retry_after_s=int(e("RETRY_AFTER_S", "30")),
            fault_mode=e("FAULT_MODE", "normal"),
            seed=int(e("SEED", "42")),
        )

    def __post_init__(self) -> None:
        if self.fault_mode not in VALID_MODES:
            raise ValueError(f"fault_mode must be one of {VALID_MODES}")
        if self.ttft_ms < 0 or self.token_latency_ms < 0 or self.max_output_tokens <= 0:
            raise ValueError("latencies must be >= 0 and max_output_tokens > 0")


def count_prompt_tokens(messages: list) -> int:
    """Approximate tokenizer: ceil(chars/4) per message + 4 tokens of framing."""
    total = 0
    for m in messages:
        content = m.get("content", "") if isinstance(m, dict) else ""
        if isinstance(content, list):  # multi-part content
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        total += math.ceil(len(str(content)) / 4) + 4
    return total


def _error(status: int, message: str, etype: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, headers=headers or {},
                        content={"error": {"message": message, "type": etype, "code": status}})


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or Settings.from_env()
    app = FastAPI(title=f"mock-{s.name}")
    reg = CollectorRegistry()
    m_req = Counter("mock_requests_total", "Requests by outcome", ["provider", "outcome"], registry=reg)
    m_tok = Counter("mock_billed_tokens_total", "Tokens the provider would bill", ["provider", "type"], registry=reg)
    m_mode = Gauge("mock_fault_mode", "1 for the active fault mode", ["provider", "mode"], registry=reg)
    rng = random.Random(s.seed)

    state = {"mode": s.fault_mode, "retry_after": s.retry_after_s, "accepted": deque(),
             "stats": {}, "since": time.time()}

    def reset_stats() -> None:
        state["stats"] = {"requests": 0, "ok": 0, "throttled": 0, "outage": 0, "stalled": 0,
                          "rpm_limited": 0, "unauthorized": 0, "bad_request": 0,
                          "billed_prompt_tokens": 0, "billed_completion_tokens": 0}
        state["since"] = time.time()

    def set_mode(mode: str) -> None:
        state["mode"] = mode
        for mm in VALID_MODES:
            m_mode.labels(s.name, mm).set(1 if mm == mode else 0)

    reset_stats()
    set_mode(s.fault_mode)
    app.state.settings, app.state.fault = s, state

    def bump(outcome: str) -> None:
        state["stats"][outcome] += 1
        m_req.labels(s.name, outcome).inc()

    def bill(prompt: int, completion: int) -> None:
        state["stats"]["billed_prompt_tokens"] += prompt
        state["stats"]["billed_completion_tokens"] += completion
        m_tok.labels(s.name, "prompt").inc(prompt)
        m_tok.labels(s.name, "completion").inc(completion)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "provider": s.name, "mode": state["mode"]}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(reg), media_type=CONTENT_TYPE_LATEST)

    @app.get("/admin/fault")
    async def get_fault():
        return {"provider": s.name, "mode": state["mode"], "retry_after": state["retry_after"]}

    @app.post("/admin/fault")
    async def post_fault(request: Request):
        body = await request.json()
        mode = body.get("mode")
        if mode not in VALID_MODES:
            return _error(400, f"mode must be one of {VALID_MODES}", "invalid_request_error")
        if "retry_after" in body:
            state["retry_after"] = int(body["retry_after"])
        set_mode(mode)
        return {"provider": s.name, "mode": mode, "retry_after": state["retry_after"]}

    @app.get("/admin/stats")
    async def stats():
        return {"provider": s.name, "mode": state["mode"], "since": state["since"], **state["stats"]}

    @app.post("/admin/reset")
    async def reset():
        reset_stats()
        state["accepted"].clear()
        set_mode("normal")
        return {"provider": s.name, "reset": True}

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "gateway-chat", "object": "model", "owned_by": s.name}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        state["stats"]["requests"] += 1
        if s.expected_api_key and request.headers.get("authorization") != f"Bearer {s.expected_api_key}":
            print("AUTHFAIL prefix=%r got_len=%d want_len=%d" % (request.headers.get("authorization", "")[:7], len(request.headers.get("authorization", "")), len(s.expected_api_key) + 7), flush=True); bump("unauthorized")
            return _error(401, "invalid or missing API key", "authentication_error")
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            bump("bad_request")
            return _error(400, "body must be JSON", "invalid_request_error")
        messages = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(payload.get("model") if isinstance(payload, dict) else None, str) \
                or not isinstance(messages, list) or not messages:
            bump("bad_request")
            return _error(400, "'model' (string) and non-empty 'messages' are required", "invalid_request_error")

        mode = state["mode"]
        if mode == "outage":
            bump("outage")
            return _error(503, f"{s.name} is unavailable", "server_error")
        if mode == "throttle":
            bump("throttled")
            return _error(429, f"{s.name} rate limit exceeded", "rate_limit_error",
                          {"Retry-After": str(state["retry_after"]),
                           "x-ratelimit-remaining-requests": "0"})
        if s.rpm_limit > 0:
            now, window = time.monotonic(), state["accepted"]
            while window and now - window[0] >= 60:
                window.popleft()
            if len(window) >= s.rpm_limit:
                bump("rpm_limited")
                retry = max(1, math.ceil(60 - (now - window[0])))
                return _error(429, f"{s.name} requests-per-minute limit reached", "rate_limit_error",
                              {"Retry-After": str(retry), "x-ratelimit-limit-requests": str(s.rpm_limit),
                               "x-ratelimit-remaining-requests": "0"})
            window.append(now)

        prompt_tokens = count_prompt_tokens(messages)
        try:
            requested = int(payload.get("max_tokens") or payload.get("max_completion_tokens") or s.default_max_tokens)
        except (TypeError, ValueError):
            requested = s.default_max_tokens
        completion_tokens = max(1, min(requested, s.max_output_tokens))

        if mode == "stall":
            # Provider accepted and billed the prompt but never sends a first byte.
            bump("stalled")
            bill(prompt_tokens, 0)
            await asyncio.sleep(s.stall_seconds)
            return _error(504, "stalled", "server_error")

        bump("ok")
        bill(prompt_tokens, completion_tokens)
        rid, created, model = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time()), payload["model"]
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                 "total_tokens": prompt_tokens + completion_tokens}
        rl_headers = {"x-ratelimit-limit-requests": str(s.rpm_limit or 10000), "x-provider": s.name}
        words = [WORDS[rng.randrange(len(WORDS))] for _ in range(completion_tokens)]
        jitter = rng.uniform(0.9, 1.1)
        await asyncio.sleep(s.ttft_ms * jitter / 1000.0)  # headers leave only after the first token

        if payload.get("stream"):
            include_usage = bool((payload.get("stream_options") or {}).get("include_usage"))

            async def gen():
                def chunk(delta: dict, finish=None) -> bytes:
                    body = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model,
                            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    return f"data: {json.dumps(body)}\n\n".encode()
                yield chunk({"role": "assistant", "content": ""})
                for i in range(0, len(words), 8):
                    group = words[i:i + 8]
                    yield chunk({"content": " " + " ".join(group)})
                    if s.token_latency_ms:
                        await asyncio.sleep(s.token_latency_ms * len(group) / 1000.0)
                yield chunk({}, "length" if completion_tokens >= requested else "stop")
                if include_usage:
                    body = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model,
                            "choices": [], "usage": usage}
                    yield f"data: {json.dumps(body)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream", headers=rl_headers)

        if s.token_latency_ms:
            await asyncio.sleep(s.token_latency_ms * completion_tokens / 1000.0)
        return JSONResponse(headers=rl_headers, content={
            "id": rid, "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": " ".join(words)},
                         "finish_reason": "length" if completion_tokens >= requested else "stop"}],
            "usage": usage,  # last key on purpose: the gateway meters from the tail of the body
        })

    return app


app = create_app()
