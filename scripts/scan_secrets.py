#!/usr/bin/env python3
"""Fail if the repository contains likely secrets (CI gate + `make scan`).

Checks known provider key formats and high-entropy tokens. `.env` and the raw
results directory are skipped (git-ignored). Add `scan:allow` on a line to
whitelist a deliberate non-secret.
"""
import math
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules", "raw"}
SKIP_FILES = {".env", "prompts.json", "SHA256SUMS"}
TEXT_EXT = {".py", ".js", ".sh", ".yml", ".yaml", ".json", ".md", ".txt", ".lua", ".example", ".csv", "", ".toml", ".cfg"}
PATTERNS = {
    "openai": re.compile(r"sk-(?:proj-)?[A-Za-z0-9_\-]{20,}"),
    "anthropic": re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    "groq": re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    "aws_access_key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "github": re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    "bearer_literal": re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{24,}"),
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----"),
}
CANDIDATE = re.compile(r"[A-Za-z0-9+/_\-]{32,}")


def entropy(s: str) -> float:
    return -sum((s.count(c) / len(s)) * math.log2(s.count(c) / len(s)) for c in set(s))


def scan(root: pathlib.Path = ROOT) -> list[str]:
    findings = []
    for path in root.rglob("*"):
        if not path.is_file() or path.name in SKIP_FILES or SKIP_DIRS & set(path.relative_to(root).parts):
            continue
        if path.suffix not in TEXT_EXT:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(lines, 1):
            if "scan:allow" in line:
                continue
            for name, pat in PATTERNS.items():
                if pat.search(line):
                    findings.append(f"{path.relative_to(root)}:{n}: {name}")
            for tok in CANDIDATE.findall(line):
                if entropy(tok) > 4.5 and not re.fullmatch(r"[0-9a-f]+", tok) and not tok.startswith(("type.googleapis", "envoy")):
                    findings.append(f"{path.relative_to(root)}:{n}: high-entropy string")
    return findings


if __name__ == "__main__":
    found = scan()
    for f in found:
        print(f)
    print(f"{len(found)} potential secret(s)")
    sys.exit(1 if found else 0)
