"""Runs the Lua token meter against a fake Envoy stream handle (needs lua5.1 or luajit)."""
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
LUA = shutil.which("luajit") or shutil.which("lua5.1") or shutil.which("lua")


@pytest.mark.skipif(not LUA, reason="no Lua interpreter installed")
def test_token_meter_with_fake_handle():
    out = subprocess.run([LUA, str(ROOT / "tests/lua/token_meter_harness.lua"), str(ROOT / "envoy/lua/token_meter.lua")],
                         capture_output=True, text=True, check=True).stdout
    assert "all lua checks passed" in out
    assert '"prompt_tokens":1010,"completion_tokens":256,"estimated":false' in out
