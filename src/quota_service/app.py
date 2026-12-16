"""Per-tenant token ledger used by the Envoy Lua token meter.

Envoy's Lua filter calls:
  POST /v1/check?tenant=..&est=..&rid=..   before routing (reserve estimated tokens)
  POST /v1/record  {json}                  after the response (settle actual usage)

Modes:
  token   -> enforce hourly token quotas (reject with 429 when used+reserved+est > quota)
  request -> never reject here (request-count limits live in Envoy local_ratelimit);
             still meters tokens so the overrun can be measured.

Every metric carries config/run labels so Prometheus can answer per-run questions
exactly without counter-reset arithmetic.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, generate_latest

MODES = ("token", "request")
PRIMARY_BACKEND = "provider-a"


def load_tenants(path: str) -> dict[str, int]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return {name: int(cfg["token_quota_per_hour"]) for name, cfg in data["tenants"].items()}


@dataclass
class TenantStats:
    input_tokens: int = 0
    output_tokens: int = 0
    window_used: int = 0
    checked: int = 0
    rejected_quota: int = 0
    ok: int = 0
    errors: int = 0
    fallbacks: int = 0
    retries: int = 0
    estimated_usage: int = 0
    by_backend: dict = field(default_factory=dict)
    tokens_by_backend: dict = field(default_factory=dict)


class QuotaLedger:
    def __init__(self, quotas: dict[str, int], window_s: int = 3600, reservation_ttl_s: int = 600,
                 clock=time.time) -> None:
        self.quotas, self.window_s, self.ttl, self.clock = quotas, window_s, reservation_ttl_s, clock
        self.lock = threading.Lock()
        self.start_run("default", "0", "token")

    def start_run(self, config: str, run: str, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        with self.lock:
            self.config, self.run, self.mode = config, str(run), mode
            self.run_started = self.window_start = self.clock()
            self.tenants = {t: TenantStats() for t in self.quotas}
            self.reservations: dict[str, tuple[str, int, float]] = {}

    def _roll(self, now: float) -> None:
        if now - self.window_start >= self.window_s:
            elapsed_windows = math.floor((now - self.window_start) / self.window_s)
            self.window_start += elapsed_windows * self.window_s
            for st in self.tenants.values():
                st.window_used = 0
        for rid, (_, _, ts) in list(self.reservations.items()):
            if now - ts > self.ttl:
                del self.reservations[rid]

    def reserved(self, tenant: str) -> int:
        now = self.clock()
        return sum(est for t, est, ts in self.reservations.values() if t == tenant and now - ts <= self.ttl)

    def check(self, tenant: str, est: int, rid: str) -> tuple[int, dict]:
        now = self.clock()
        with self.lock:
            if tenant not in self.quotas:
                return 403, {"error": {"message": f"unknown tenant '{tenant}'", "type": "permission_error"}}
            self._roll(now)
            st = self.tenants[tenant]
            st.checked += 1
            quota, used, held = self.quotas[tenant], st.window_used, self.reserved(tenant)
            if self.mode == "token" and used + held + est > quota:
                st.rejected_quota += 1
                retry_after = max(1, math.ceil(self.window_start + self.window_s - now))
                return 429, {"error": {"message": f"token quota exhausted for {tenant}: used={used} "
                                                  f"reserved={held} est={est} quota={quota}",
                                       "type": "rate_limit_error", "code": "token_quota_exceeded"},
                             "retry_after": retry_after}
            if rid:
                self.reservations[rid] = (tenant, max(0, est), now)
            return 200, {"allowed": True, "used": used, "reserved": held + est, "quota": quota}

    def record(self, rid: str, tenant: str, backend: str, status: int, attempts: int,
               prompt_tokens: int, completion_tokens: int, estimated: bool) -> dict:
        with self.lock:
            self.reservations.pop(rid, None)
            if tenant not in self.tenants:
                return {"recorded": False}
            self._roll(self.clock())
            st = self.tenants[tenant]
            retries = max(0, attempts - 1)
            st.retries += retries
            if status == 200:
                st.ok += 1
                st.input_tokens += prompt_tokens
                st.output_tokens += completion_tokens
                st.window_used += prompt_tokens + completion_tokens
                st.by_backend[backend] = st.by_backend.get(backend, 0) + 1
                st.tokens_by_backend[backend] = st.tokens_by_backend.get(backend, 0) + prompt_tokens + completion_tokens
                if backend != PRIMARY_BACKEND:
                    st.fallbacks += 1
                if estimated:
                    st.estimated_usage += 1
            else:
                st.errors += 1
            return {"recorded": True, "retries": retries}

    def stats(self) -> dict:
        with self.lock:
            return {"config": self.config, "run": self.run, "mode": self.mode,
                    "run_started": self.run_started, "window_start": self.window_start,
                    "window_s": self.window_s,
                    "tenants": {t: {**vars(st), "quota": self.quotas[t], "reserved": self.reserved(t)}
                                for t, st in self.tenants.items()}}


def create_app(ledger: QuotaLedger | None = None) -> FastAPI:
    if ledger is None:
        ledger = QuotaLedger(load_tenants(os.getenv("TENANTS_FILE", "inputs/tenants.json")),
                             window_s=int(os.getenv("QUOTA_WINDOW_S", "3600")))
        ledger.start_run(os.getenv("GATEWAY_CONFIG", "token"), "0", os.getenv("QUOTA_MODE", "token"))
    app = FastAPI(title="tenant-token-ledger")
    reg = CollectorRegistry()
    lbl = ["config", "run", "tenant"]
    tokens = Counter("gateway_tokens_total", "Tokens served per tenant/backend", lbl + ["backend", "type"], registry=reg)
    reqs = Counter("gateway_requests_total", "Finished requests", lbl + ["backend", "status"], registry=reg)
    fallbacks = Counter("gateway_fallbacks_total", "Successful requests not served by the primary", lbl, registry=reg)
    retries = Counter("gateway_retries_total", "Upstream retries (attempts-1)", lbl, registry=reg)
    rejects = Counter("gateway_quota_rejections_total", "Token-quota 429s", lbl, registry=reg)
    used_g = Gauge("gateway_tenant_window_tokens", "Tokens used in current quota window", ["tenant"], registry=reg)
    quota_g = Gauge("gateway_tenant_quota_tokens", "Hourly token quota", ["tenant"], registry=reg)
    for t, q in ledger.quotas.items():
        quota_g.labels(t).set(q)
    app.state.ledger = ledger

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "mode": ledger.mode, "config": ledger.config, "run": ledger.run}

    @app.post("/v1/check")
    async def check(tenant: str, est: int = 0, rid: str = ""):
        status, body = ledger.check(tenant, est, rid)
        if status == 429:
            rejects.labels(ledger.config, ledger.run, tenant).inc()
            return JSONResponse(status_code=429, content=body, headers={"retry-after": str(body["retry_after"])})
        return JSONResponse(status_code=status, content=body)

    @app.post("/v1/record")
    async def record(request: Request):
        b = await request.json()
        tenant, backend, status = str(b.get("tenant", "")), str(b.get("backend", "none")), int(b.get("status", 0))
        p, c, attempts = int(b.get("prompt_tokens", 0)), int(b.get("completion_tokens", 0)), int(b.get("attempts", 1))
        res = ledger.record(str(b.get("rid", "")), tenant, backend, status, attempts, p, c, bool(b.get("estimated")))
        if res["recorded"]:
            cfg, run = ledger.config, ledger.run
            reqs.labels(cfg, run, tenant, backend, str(status)).inc()
            retries.labels(cfg, run, tenant).inc(res["retries"])
            if status == 200:
                tokens.labels(cfg, run, tenant, backend, "input").inc(p)
                tokens.labels(cfg, run, tenant, backend, "output").inc(c)
                if backend != PRIMARY_BACKEND:
                    fallbacks.labels(cfg, run, tenant).inc()
            used_g.labels(tenant).set(ledger.tenants[tenant].window_used)
        return res

    @app.post("/admin/run")
    async def admin_run(request: Request):
        b = await request.json()
        try:
            ledger.start_run(str(b["config"]), str(b["run"]), str(b.get("mode", "token")))
        except (KeyError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        for t in ledger.quotas:
            used_g.labels(t).set(0)
        return ledger.stats()

    @app.get("/v1/stats")
    async def stats():
        return ledger.stats()

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(reg), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app() if os.getenv("QUOTA_AUTOSTART", "1") == "1" else None
