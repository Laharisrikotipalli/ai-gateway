#!/usr/bin/env python3
"""Manual fault control for the mocks (the benchmark drives faults from k6).

  scripts/fault_inject.py set a throttle        # provider-a -> 429
  scripts/fault_inject.py set b outage          # provider-b -> 503
  scripts/fault_inject.py status
  scripts/fault_inject.py replay --minutes 10   # replay inputs/fault_schedules.json on provider-a
"""
import argparse
import json
import time
import urllib.request

PORTS = {"a": 8081, "b": 8082}


def call(port: int, path: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(f"http://localhost:{port}{path}",
                                 data=json.dumps(payload).encode() if payload is not None else None,
                                 headers={"content-type": "application/json"},
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set"); s.add_argument("provider", choices=PORTS); s.add_argument("mode", choices=["normal", "throttle", "outage", "stall"])
    sub.add_parser("status")
    r = sub.add_parser("replay"); r.add_argument("--minutes", default="10")
    a = ap.parse_args()
    if a.cmd == "set":
        print(call(PORTS[a.provider], "/admin/fault", {"mode": a.mode}))
    elif a.cmd == "status":
        for p, port in PORTS.items():
            print(p, call(port, "/admin/fault"))
    else:
        sched = json.load(open("inputs/fault_schedules.json"))[a.minutes]
        t0 = time.time()
        for phase in sched:
            time.sleep(max(0.0, phase["start_s"] - (time.time() - t0)))
            print(f"t={time.time()-t0:5.0f}s", call(PORTS["a"], "/admin/fault", {"mode": phase["mode"]}))
        time.sleep(max(0.0, sched[-1]["end_s"] - (time.time() - t0)))
        print(call(PORTS["a"], "/admin/fault", {"mode": "normal"}))


if __name__ == "__main__":
    main()
