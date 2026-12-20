"""The fast-tier guard refuses to launch the real ngspice or Magic binaries."""

import shutil
import subprocess

import pytest


def test_fast_tier_guard_blocks_explicit_and_path_tool_spawns(monkeypatch):
    monkeypatch.setenv("LONGHAUL_FAST_TIER", "1")
    for tool in ("ngspice", "magic"):
        with pytest.raises(AssertionError, match="fast-tier guard.*" + tool):
            subprocess.Popen([f"/nonexistent/{tool}", "--version"])

    # A bare command name resolves through PATH; a real/non-temp resolution is refused.
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(AssertionError, match="fast-tier guard.*ngspice"):
        subprocess.Popen(["ngspice", "--version"])
    with pytest.raises(AssertionError, match="fast-tier guard.*magic"):
        subprocess.Popen(["magic", "-dnull"])
