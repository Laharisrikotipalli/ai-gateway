#!/usr/bin/env python3
"""Regenerate the fixed prompt fixtures deterministically and refresh inputs/SHA256SUMS.

Prompt sizes (approx. tokens at chars/4): heavy ~2000, normal ~300, bursty ~600.
"""
import hashlib
import json
import pathlib
import random

ROOT = pathlib.Path(__file__).resolve().parent.parent
VOCAB = ("the gateway routes each request to the primary provider and falls back to the secondary "
         "when throttled while the local model absorbs overflow under outage conditions tokens "
         "quota tenant budget latency observability cluster priority retry circuit breaker window "
         "summarize analyze explain compare the following incident report deployment log metrics").split()
SIZES = {"heavy": 8000, "normal": 1200, "bursty": 2400}
TASKS = {"heavy": "Summarize the following operations log in five bullet points:\n",
         "normal": "Answer briefly:\n",
         "bursty": "Classify the following alert and suggest one next step:\n"}


def make(cls: str, rng: random.Random) -> str:
    words, size = [], 0
    while size < SIZES[cls]:
        w = rng.choice(VOCAB)
        words.append(w)
        size += len(w) + 1
    return TASKS[cls] + " ".join(words)


def main() -> None:
    rng = random.Random(20261010)
    prompts = {cls: [make(cls, rng) for _ in range(20)] for cls in SIZES}
    out = ROOT / "inputs" / "prompts.json"
    out.write_text(json.dumps(prompts, indent=1) + "\n", encoding="utf-8")
    lines = []
    for name in ("prompts.json", "tenants.json", "fault_schedules.json"):
        digest = hashlib.sha256((ROOT / "inputs" / name).read_bytes()).hexdigest()
        lines.append(f"{digest}  {name}")
    (ROOT / "inputs" / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
