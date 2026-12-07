import json
import sys
from pathlib import Path

import pytest

STANDIN = Path(__file__).with_name("standin.py")


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    """Where backups go, instead of the user's own state folder."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state" / "mcp-freeze" / "backups"


@pytest.fixture
def calls(tmp_path, monkeypatch):
    """Stand-ins for npm and uv as the whole PATH. Returns a function that lists the calls they
    received, each with its arguments, working directory and environment."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("npm", "uv"):
        script = bin_dir / tool
        script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{STANDIN}" {tool} "$@"\n')
        script.chmod(0o755)
    log = tmp_path / "calls.jsonl"
    log.touch()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("MCP_FREEZE_LOG", str(log))
    fakes = ("FAKE_VERSION", "FAKE_FAIL", "FAKE_FAIL_PACKAGE", "FAKE_BIN", "FAKE_SCRIPTS")
    for name in (*fakes, "FAKE_TERMINATE", "FAKE_KILL"):
        monkeypatch.delenv(name, raising=False)

    def read():
        return [json.loads(line) for line in log.read_text().splitlines()]

    return read
