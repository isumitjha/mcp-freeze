import io
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mcp_freeze import cli
from mcp_freeze.cli import main

# Stands for an API key in the config. It must never reach the output, the stand-ins or an install.
SECRET = "do-not-print-3f9c1e7a"

SERVERS = {
    "memory": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-memory@2025.4.25"],
        "env": {"MEMORY_FILE_PATH": "/data/memory.json"},
    },
    "github": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github", "--toolsets", "repos"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": SECRET},
    },
    "fetch": {"command": "uvx", "args": ["mcp-server-fetch==2025.4.7", "--ignore-robots-txt"]},
    "postgres": {
        "command": "docker",
        "args": ["run", "-i", "--rm", "mcp/postgres", f"postgresql://app:{SECRET}@db/app"],
    },
    "remote": {"type": "http", "url": "https://example.com/mcp"},
}


def write_config(tmp_path, servers=SERVERS, **extra):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": servers, **extra}, indent=2) + "\n")
    return path


def entries(config):
    return json.loads(config.read_text())["mcpServers"]


def run(*args):
    return main([str(arg) for arg in args])


@pytest.fixture
def config(tmp_path):
    return write_config(tmp_path)


@pytest.fixture
def frozen(tmp_path, config, calls):
    """The config after a successful apply into tmp_path/frozen."""
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    return config


def test_plan_lists_changes_and_writes_nothing(tmp_path, config, calls, capsys):
    before = config.read_bytes()
    assert run("plan", config, "--dir", tmp_path / "frozen") == 1
    out = capsys.readouterr().out
    assert out.splitlines() == [
        f"Would freeze into {tmp_path / 'frozen'}:",
        "  memory  npm  @modelcontextprotocol/server-memory@2025.4.25",
        "  github  npm  @modelcontextprotocol/server-github@latest",
        "  fetch   uv   mcp-server-fetch==2025.4.7",
        "Left alone:",
        "  postgres  launched with docker, not npx or uvx",
        "  remote    no command: not a local server",
    ]
    assert config.read_bytes() == before
    assert not (tmp_path / "frozen").exists()
    assert calls() == []


def test_plan_is_the_default_command(tmp_path, config, calls, capsys):
    assert run(config, "--dir", tmp_path / "frozen") == 1
    assert capsys.readouterr().out.startswith("Would freeze into")


def test_apply_freezes_npx_and_uvx_servers(tmp_path, config, calls, capsys):
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    frozen = tmp_path / "frozen"
    servers = entries(config)
    assert servers["memory"] == {
        "command": str(frozen / "memory/node_modules/.bin/server-memory"),
        "args": [],
        "env": {"MEMORY_FILE_PATH": "/data/memory.json"},
    }
    assert servers["github"]["command"] == str(frozen / "github/node_modules/.bin/server-github")
    assert servers["github"]["args"] == ["--toolsets", "repos"]
    assert servers["github"]["env"] == {"GITHUB_PERSONAL_ACCESS_TOKEN": SECRET}
    assert servers["fetch"] == {
        "command": str(frozen / "fetch/.venv/bin/mcp-server-fetch"),
        "args": ["--ignore-robots-txt"],
    }
    assert json.loads((frozen / "github/package.json").read_text()) == {
        "private": True,
        "dependencies": {"@modelcontextprotocol/server-github": "latest"},
    }
    pyproject = (frozen / "fetch/pyproject.toml").read_text()
    assert 'requires-python = "==3.13.*"' in pyproject
    assert 'dependencies = ["mcp-server-fetch==2025.4.7"]' in pyproject
    assert json.loads((frozen / "memory/mcp-freeze.json").read_text()) == {
        "kind": "npm",
        "server": "memory",
        "launcher": ["npx", "-y", "@modelcontextprotocol/server-memory@2025.4.25"],
        "complete": True,
        "scripts": [],
    }
    out = capsys.readouterr().out
    assert f"memory: 2 packages locked in {frozen / 'memory/package-lock.json'}" in out
    assert "Froze 3 of 3 servers" in out


def test_apply_installs_without_scripts_or_builds_and_with_a_cooldown(tmp_path, config, calls):
    assert run("apply", config, "--dir", tmp_path / "frozen", "--cooldown", "10") == 0
    commands = [(call["tool"], *call["args"]) for call in calls()]
    stamp = commands[0][-1].removeprefix("--before=")
    published = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert abs(datetime.now(UTC) - timedelta(days=10) - published) < timedelta(minutes=1)
    flags = ["--ignore-scripts", "--no-audit", "--no-fund"]
    npm = [
        ("npm", "install", "--package-lock-only", *flags, f"--before={stamp}"),
        ("npm", "ci", *flags),
    ]
    uv = [
        ("uv", "venv", "--no-project", "--quiet", ".venv"),
        ("uv", "lock", "--no-build", "--exclude-newer", stamp),
        ("uv", "sync", "--frozen", "--no-build"),
    ]
    assert commands == npm + npm + uv
    assert [call["cwd"] for call in calls()][::2] == [
        str(tmp_path / "frozen" / name) for name in ("memory", "github", "fetch", "fetch")
    ]


def test_cooldown_zero_resolves_without_a_date(tmp_path, config, calls):
    assert run("apply", config, "--dir", tmp_path / "frozen", "--cooldown", "0") == 0
    assert not [
        arg for call in calls() for arg in call["args"] if re.search(r"before|exclude", arg)
    ]


@pytest.mark.parametrize("value", ["-1", "3651", "seven", "1.5"])
def test_cooldown_must_be_a_number_of_days(tmp_path, config, value, capsys):
    with pytest.raises(SystemExit) as exc:
        run("apply", config, "--dir", tmp_path / "frozen", "--cooldown", value)
    assert exc.value.code == 2
    assert "whole number of days" in capsys.readouterr().err


def test_uvx_python_version_is_passed_on(tmp_path, calls):
    servers = {"x": {"command": "uvx", "args": ["--python", "3.12", "--with", "httpx", "x"]}}
    assert run("apply", write_config(tmp_path, servers), "--dir", tmp_path / "f") == 0
    assert calls()[0]["args"] == ["venv", "--no-project", "--quiet", "--python", "3.12", ".venv"]
    assert 'dependencies = ["x", "httpx"]' in (tmp_path / "f/x/pyproject.toml").read_text()


def test_unknown_servers_are_untouched(tmp_path, config, frozen):
    servers = entries(frozen)
    assert servers["postgres"] == SERVERS["postgres"]
    assert servers["remote"] == SERVERS["remote"]
    assert list(servers) == list(SERVERS)


def test_apply_keeps_a_backup_and_the_rest_of_the_file(tmp_path, calls, state, capsys):
    config = write_config(tmp_path, SERVERS, theme="dark", projects={"a": {"mcpServers": {}}})
    original = config.read_bytes()
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    (backup,) = state.iterdir()
    assert backup.name.startswith(f"{tmp_path.name}-mcp.json.")
    assert backup.read_bytes() == original
    assert f"Backup of the previous file: {backup}" in capsys.readouterr().out
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".bak"] == []
    data = json.loads(config.read_text())
    assert (data["theme"], data["projects"]) == ("dark", {"a": {"mcpServers": {}}})


def test_apply_twice_changes_nothing_the_second_time(tmp_path, frozen, calls, state, capsys):
    after_first, count = frozen.read_bytes(), len(calls())
    capsys.readouterr()
    assert run("apply", frozen, "--dir", tmp_path / "frozen") == 0
    assert "Nothing to freeze." in capsys.readouterr().out
    assert frozen.read_bytes() == after_first
    assert len(calls()) == count
    assert len(list(state.iterdir())) == 1
    assert run("plan", frozen, "--dir", tmp_path / "frozen") == 0
    out = capsys.readouterr().out
    assert (
        "Already frozen:\n  memory  from npx -y @modelcontextprotocol/server-memory@2025.4.25"
        in out
    )


def test_secrets_in_env_and_args_go_nowhere(tmp_path, config, calls, monkeypatch, capsys):
    assert run("plan", config, "--dir", tmp_path / "frozen") == 1
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert run("check", config) == 0
    monkeypatch.setenv("FAKE_VERSION", "2.0.0")
    assert run("update", config, "github", "--yes") == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert SECRET not in json.dumps(calls())
    for path in (tmp_path / "frozen").rglob("*"):
        assert path.is_dir() or path.is_symlink() or SECRET not in path.read_text()
    assert entries(config)["github"]["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"] == SECRET


def test_a_failed_server_is_left_as_it_was(tmp_path, config, calls, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_FAIL_PACKAGE", "@modelcontextprotocol/server-github")
    assert run("apply", config, "--dir", tmp_path / "frozen") == 1
    captured = capsys.readouterr()
    assert "github: not frozen: npm install failed with exit status 1" in captured.err
    assert "no matching version for @modelcontextprotocol/server-github" in captured.err
    assert "Froze 2 of 3 servers" in captured.out
    assert entries(config)["github"] == SERVERS["github"]
    assert entries(config)["memory"]["command"].endswith("/.bin/server-memory")
    assert sorted(p.name for p in (tmp_path / "frozen").iterdir()) == ["fetch", "memory"]


def test_when_every_server_fails_the_config_is_not_written(tmp_path, calls, state, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "npm ci")
    servers = {name: SERVERS[name] for name in ("memory", "github")}
    config = write_config(tmp_path, servers)
    before = config.read_bytes()
    assert run("apply", config, "--dir", tmp_path / "frozen") == 1
    assert config.read_bytes() == before
    assert not state.exists()
    assert list((tmp_path / "frozen").iterdir()) == []


def test_missing_npm_fails_the_server_not_the_run(tmp_path, config, monkeypatch, calls, capsys):
    (tmp_path / "bin" / "npm").unlink()
    assert run("apply", config, "--dir", tmp_path / "frozen") == 1
    assert "memory: not frozen: npm was not found on PATH" in capsys.readouterr().err
    assert entries(config)["fetch"]["command"].endswith("/.venv/bin/mcp-server-fetch")


def test_npm_and_uv_from_relative_path_entries_are_never_run(tmp_path, config, monkeypatch, capsys):
    planted = tmp_path / "bin"
    planted.mkdir()
    (planted / "npm").write_text("#!/bin/sh\ntouch ran\n")
    (planted / "npm").chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    assert run("apply", config, "--dir", tmp_path / "frozen") == 1
    assert "npm was not found on PATH" in capsys.readouterr().err
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("name", ["../escape", "a/b", ".hidden", "", "x" * 101, "名前"])
def test_names_that_are_not_folder_names_are_left_alone(tmp_path, calls, name, capsys):
    config = write_config(tmp_path, {name: SERVERS["memory"]})
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert "work as folder name" in capsys.readouterr().out
    assert entries(config) == {name: SERVERS["memory"]}
    assert calls() == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bin", "calls.jsonl", "mcp.json"]


def test_names_that_differ_only_in_case_are_left_alone(tmp_path, calls, capsys):
    config = write_config(tmp_path, {"Memory": SERVERS["memory"], "memory": SERVERS["memory"]})
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert capsys.readouterr().out.count("another server would share its folder") == 2
    assert calls() == []


def test_folders_it_did_not_make_are_never_touched(tmp_path, config, calls, capsys):
    frozen = tmp_path / "frozen"
    (frozen / "memory").mkdir(parents=True)
    (frozen / "memory" / "notes.txt").write_text("mine")
    (frozen / "github").symlink_to(tmp_path)
    assert run("apply", config, "--dir", frozen) == 0
    out = capsys.readouterr().out
    assert f"{frozen / 'memory'} exists and was not made by mcp-freeze" in out
    assert f"{frozen / 'github'} exists and was not made by mcp-freeze" in out
    assert (frozen / "memory" / "notes.txt").read_text() == "mine"
    assert (frozen / "github").is_symlink()
    assert entries(config)["memory"] == SERVERS["memory"]


def test_an_unfinished_install_of_its_own_is_replaced(tmp_path, config, calls, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "uv sync")
    servers = {"fetch": SERVERS["fetch"]}
    config = write_config(tmp_path, servers)
    assert run("apply", config, "--dir", tmp_path / "frozen") == 1
    # As if the process had been killed during the install: the marker is written first.
    (tmp_path / "frozen" / "fetch").mkdir()
    launcher = ["uvx", "mcp-server-fetch==2025.4.7"]
    marker = {"kind": "uv", "server": "fetch", "launcher": launcher, "complete": False}
    (tmp_path / "frozen" / "fetch" / "mcp-freeze.json").write_text(json.dumps(marker))
    monkeypatch.delenv("FAKE_FAIL")
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert entries(config)["fetch"]["command"] == str(
        tmp_path / "frozen/fetch/.venv/bin/mcp-server-fetch"
    )
    assert [p.name for p in (tmp_path / "frozen").iterdir()] == ["fetch"]


@pytest.mark.parametrize(
    ("mode", "folder", "message"),
    [
        (0o777, "shared", "must be yours and not writable by others"),
        (0o775, "shared", "must be yours and not writable by others"),
        (0o777, "shared/frozen", "other users can replace"),
        (0o1777, "shared/frozen", None),  # sticky, as /tmp: others cannot rename what is yours
    ],
)
def test_install_dir_others_could_change_is_refused(tmp_path, config, calls, mode, folder, message, capsys):  # fmt: skip
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared").chmod(mode)
    if message is None:
        assert run("apply", config, "--dir", tmp_path / folder) == 0
        return
    with pytest.raises(SystemExit) as exc:
        run("apply", config, "--dir", tmp_path / folder)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert calls() == []


def test_npx_picks_the_executable_named_after_the_package(tmp_path, calls, monkeypatch):
    monkeypatch.setenv("FAKE_BIN", json.dumps({"helper": "h.js", "server-x": "cli.js"}))
    config = write_config(tmp_path, {"x": {"command": "npx", "args": ["-y", "@s/server-x"]}})
    assert run("apply", config, "--dir", tmp_path / "f") == 0
    assert entries(config)["x"]["command"] == str(tmp_path / "f/x/node_modules/.bin/server-x")


def test_npx_with_several_executables_and_no_match_is_not_frozen(tmp_path, calls, monkeypatch):
    monkeypatch.setenv("FAKE_BIN", json.dumps({"one": "1.js", "two": "2.js"}))
    servers = {"x": {"command": "npx", "args": ["-y", "server-x"]}}
    config = write_config(tmp_path, servers)
    assert run("apply", config, "--dir", tmp_path / "f") == 1
    assert entries(config) == servers
    assert list((tmp_path / "f").iterdir()) == []


def test_npx_package_option_runs_the_named_executable(tmp_path, calls, monkeypatch):
    monkeypatch.setenv("FAKE_BIN", json.dumps({"x-stdio": "s.js", "x-http": "h.js"}))
    args = ["-y", "-p", "server-x@1.0.0", "x-stdio", "--verbose"]
    config = write_config(tmp_path, {"x": {"command": "npx", "args": args}})
    assert run("apply", config, "--dir", tmp_path / "f") == 0
    assert entries(config)["x"] == {
        "command": str(tmp_path / "f/x/node_modules/.bin/x-stdio"),
        "args": ["--verbose"],
    }


def test_uvx_from_needs_the_named_executable(tmp_path, calls, monkeypatch, capsys):
    args = ["--from", "server-x", "x-stdio"]
    config = write_config(tmp_path, {"x": {"command": "uvx", "args": args}})
    assert run("apply", config, "--dir", tmp_path / "f") == 1
    assert "the install has no executable named x-stdio" in capsys.readouterr().err
    monkeypatch.setenv("FAKE_SCRIPTS", "x-stdio")
    assert run("apply", config, "--dir", tmp_path / "f") == 0
    assert entries(config)["x"]["command"] == str(tmp_path / "f/x/.venv/bin/x-stdio")


def test_apply_refuses_to_overwrite_a_config_changed_meanwhile(
    tmp_path, config, calls, monkeypatch
):
    real = cli.freeze

    def freeze_and_edit(*args):
        config.write_text(config.read_text().replace("remote", "added-by-the-client"))
        return real(*args)

    monkeypatch.setattr("mcp_freeze.cli.freeze", freeze_and_edit)
    with pytest.raises(SystemExit) as exc:
        run("apply", config, "--dir", tmp_path / "frozen")
    assert exc.value.code == 2
    assert "added-by-the-client" in config.read_text()
    assert "npx" in config.read_text()
    assert list(tmp_path.glob("*.bak")) == []


def test_update_prints_the_diff_and_asks_first(tmp_path, frozen, calls, monkeypatch, capsys):
    lock = tmp_path / "frozen/github/package-lock.json"
    before = lock.read_text()
    monkeypatch.setenv("FAKE_VERSION", "1.1.0")
    monkeypatch.setattr("sys.stdin", io.StringIO("n\n"))
    capsys.readouterr()
    assert run("update", frozen, "github") == 1
    out = capsys.readouterr().out
    assert out.splitlines()[:3] == [
        "github: 2 changes",
        "  ~ @modelcontextprotocol/server-github 1.0.0 -> 1.1.0",
        "  ~ fake-transitive 1.0.0 -> 1.1.0",
    ]
    assert "Install them? [y/N]" in out
    assert lock.read_text() == before
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert run("update", frozen, "github") == 0
    assert '"version": "1.1.0"' in lock.read_text()
    assert (tmp_path / "frozen/github/node_modules/.bin/server-github").resolve().is_file()
    assert [p.name for p in (tmp_path / "frozen").iterdir() if p.name.startswith(".")] == []


def test_update_reports_added_and_removed_packages(tmp_path, frozen, calls, capsys):
    lock = tmp_path / "frozen/fetch/uv.lock"
    lock.write_text(lock.read_text().replace("fake-transitive", "old-dependency"))
    capsys.readouterr()
    assert run("update", frozen, "fetch", "--yes") == 0
    out = capsys.readouterr().out
    assert "  + fake-transitive 1.0.0\n  - old-dependency 1.0.0\n" in out
    assert "old-dependency" not in lock.read_text()


def test_update_without_changes_does_not_reinstall(tmp_path, frozen, calls, capsys):
    count = len(calls())
    assert run("update", frozen, "fetch") == 0
    assert "fetch is up to date." in capsys.readouterr().out
    assert [call["args"][0] for call in calls()[count:]] == ["lock"]


def test_update_reinstalls_a_missing_install_after_asking(tmp_path, frozen, calls, monkeypatch, capsys):  # fmt: skip
    command = Path(entries(frozen)["memory"]["command"])
    command.unlink()
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert run("update", frozen, "memory") == 1
    out = capsys.readouterr().out
    assert "the lockfile is current, but the install has no server-memory" in out
    assert "Reinstall it? [y/N]" in out
    assert not command.is_symlink()
    assert run("update", frozen, "memory", "--yes") == 0
    assert command.is_symlink()


def test_failed_update_keeps_the_previous_install(tmp_path, frozen, calls, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_VERSION", "2.0.0")
    monkeypatch.setenv("FAKE_FAIL", "npm ci")
    with pytest.raises(SystemExit) as exc:
        run("update", frozen, "memory", "--yes")
    assert exc.value.code == 2
    assert "memory was not updated, the previous install is unchanged" in capsys.readouterr().err
    install = tmp_path / "frozen/memory"
    assert '"version": "1.0.0"' in (install / "package-lock.json").read_text()
    assert Path(entries(frozen)["memory"]["command"]).is_symlink()
    assert sorted(p.name for p in (tmp_path / "frozen").iterdir()) == ["fetch", "github", "memory"]


@pytest.mark.parametrize(
    ("name", "message"), [("nope", "no server named nope"), ("postgres", "postgres is not frozen")]
)
def test_update_needs_a_frozen_server(tmp_path, frozen, calls, name, message, capsys):  # fmt: skip
    with pytest.raises(SystemExit) as exc:
        run("update", frozen, name)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_check_reports_drift(tmp_path, frozen, calls, monkeypatch, capsys):
    capsys.readouterr()
    assert run("check", frozen, "--cooldown", "0") == 0
    assert capsys.readouterr().out.splitlines() == [
        "memory: up to date (2 packages)",
        "github: up to date (2 packages)",
        "fetch: up to date (2 packages)",
    ]
    monkeypatch.setenv("FAKE_VERSION", "1.0.1")
    before = (tmp_path / "frozen/fetch/uv.lock").read_text()
    assert run("check", frozen) == 1
    out = capsys.readouterr().out
    assert "fetch: a fresh resolve gives 2 changes\n  ~ fake-transitive 1.0.0 -> 1.0.1\n" in out
    assert (tmp_path / "frozen/fetch/uv.lock").read_text() == before
    assert all(call["cwd"] != str(tmp_path / "frozen/fetch") for call in calls()[-3:])


def test_check_reports_a_missing_install(tmp_path, frozen, calls, capsys):
    Path(entries(frozen)["fetch"]["command"]).unlink()
    assert run("check", frozen) == 1
    assert "mcp-freeze update reinstalls it" in capsys.readouterr().out


def test_check_without_frozen_servers(tmp_path, config, calls, capsys):
    assert run("check", config) == 0
    assert "No server in" in capsys.readouterr().out


def test_check_keeps_going_when_a_resolve_fails(tmp_path, frozen, calls, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_FAIL", "uv lock")
    assert run("check", frozen) == 2
    captured = capsys.readouterr()
    assert "fetch: cannot check: uv lock failed" in captured.err
    assert "github: up to date" in captured.out


def test_invalid_config_exits_two(tmp_path, calls, capsys):
    config = tmp_path / "mcp.json"
    config.write_text('{"mcpServers": {"a": {}, "a": {}}}')
    with pytest.raises(SystemExit) as exc:
        run("apply", config, "--dir", tmp_path / "frozen")
    assert exc.value.code == 2
    assert 'has the key "a" more than once' in capsys.readouterr().err
    assert not (tmp_path / "frozen").exists()


def test_control_characters_are_never_printed(tmp_path, calls, capsys):
    servers = {"evil\x1b]0;title\x07": {"command": "node\x1b[31m", "args": []}}
    assert run("plan", write_config(tmp_path, servers), "--dir", tmp_path / "f") == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "evil]0;title" in out


def test_runs_as_a_module(tmp_path, config):
    result = subprocess.run(
        [sys.executable, "-m", "mcp_freeze.cli", "plan", str(config), "--dir", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Would freeze into" in result.stdout


def test_install_folders_with_other_files_are_never_replaced(tmp_path, frozen, calls, monkeypatch, capsys):  # fmt: skip
    install = tmp_path / "frozen" / "memory"
    (install / ".git").mkdir()
    (install / "notes.md").write_text("mine")
    monkeypatch.setenv("FAKE_VERSION", "2.0.0")
    with pytest.raises(SystemExit) as exc:
        run("update", frozen, "memory", "--yes")
    assert exc.value.code == 2
    assert "holds files mcp-freeze did not make: .git, notes.md" in capsys.readouterr().err
    # The config is put back on npx, as a restored backup would be; apply leaves the folder too.
    data = json.loads(frozen.read_text())
    data["mcpServers"]["memory"] = SERVERS["memory"]
    frozen.write_text(json.dumps(data))
    assert run("apply", frozen, "--dir", tmp_path / "frozen") == 0
    assert "holds files mcp-freeze did not make: .git, notes.md" in capsys.readouterr().out
    assert (install / "notes.md").read_text() == "mine"
    assert '"version": "1.0.0"' in (install / "package-lock.json").read_text()


def test_build_itself_refuses_folders_it_does_not_own(tmp_path):
    from mcp_freeze.install import FreezeError, build, write_marker

    folder = tmp_path / "x"
    folder.mkdir()
    (folder / "keep").write_text("mine")
    with pytest.raises(FreezeError, match="did not make"):
        build(folder, lambda path: None)
    write_marker(folder, "npm", "x", ("npx", "x"), complete=True)
    with pytest.raises(FreezeError, match="did not make"):
        build(folder, lambda path: None)
    assert (folder / "keep").read_text() == "mine"


def test_reapply_reuses_a_finished_install_of_the_same_command(tmp_path, frozen, calls, capsys):
    backup = json.loads(frozen.read_text())
    backup["mcpServers"]["memory"] = SERVERS["memory"]  # as after restoring the backup
    frozen.write_text(json.dumps(backup))
    lock = (tmp_path / "frozen/memory/package-lock.json").read_text()
    count = len(calls())
    capsys.readouterr()
    assert run("plan", frozen, "--dir", tmp_path / "frozen") == 1
    assert (
        "@modelcontextprotocol/server-memory@2025.4.25 (installed there)" in capsys.readouterr().out
    )
    assert run("apply", frozen, "--dir", tmp_path / "frozen") == 0
    assert "memory: using the finished install in" in capsys.readouterr().out
    assert len(calls()) == count
    assert (tmp_path / "frozen/memory/package-lock.json").read_text() == lock
    assert entries(frozen)["memory"]["command"].endswith("memory/node_modules/.bin/server-memory")


def test_an_install_for_another_command_is_left_alone(tmp_path, frozen, calls, capsys):
    # Another config, or an edited one, with the same server name and another package.
    other = {"memory": {"command": "npx", "args": ["-y", "other-memory@3.0.0"]}}
    config = write_config(tmp_path / "frozen", other)
    lock = (tmp_path / "frozen/memory/package-lock.json").read_text()
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    out = capsys.readouterr().out
    assert (
        "holds this server as launched with npx -y @modelcontextprotocol/server-memory@2025.4.25"
        in out
    )
    assert (tmp_path / "frozen/memory/package-lock.json").read_text() == lock


def test_an_install_of_another_server_is_left_alone(tmp_path, frozen, calls, capsys):
    marker = tmp_path / "frozen/memory/mcp-freeze.json"
    marker.write_text(marker.read_text().replace('"memory"', '"other"'))
    config = write_config(tmp_path / "elsewhere", {"memory": SERVERS["memory"]})
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert "holds the install of server other" in capsys.readouterr().out


def test_a_symlink_to_an_install_is_not_an_install(tmp_path, frozen, calls, capsys):
    real = tmp_path / "frozen" / "memory"
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "memory").symlink_to(real)
    config = write_config(tmp_path / "elsewhere", {"memory": SERVERS["memory"]})
    assert run("apply", config, "--dir", tmp_path / "other") == 0
    assert "exists and was not made by mcp-freeze" in capsys.readouterr().out
    servers = {
        "memory": {"command": str(tmp_path / "other/memory/node_modules/.bin/server-memory")}
    }
    assert run("check", write_config(tmp_path / "elsewhere", servers)) == 0


def test_only_the_install_layout_counts_as_frozen(tmp_path, frozen, calls, capsys):
    command = str(tmp_path / "frozen/memory/lib/tools/server-memory")
    config = write_config(tmp_path / "elsewhere", {"memory": {"command": command}})
    assert run("plan", config, "--dir", tmp_path / "frozen") == 0
    assert "launched with server-memory, not npx or uvx" in capsys.readouterr().out


def test_an_unfinished_install_is_reported_and_reinstalled_after_asking(tmp_path, frozen, calls, monkeypatch, capsys):  # fmt: skip
    marker = tmp_path / "frozen/fetch/mcp-freeze.json"
    marker.write_text(marker.read_text().replace('"complete": true', '"complete": false'))
    capsys.readouterr()
    assert run("check", frozen) == 1
    assert (
        "fetch: the install did not finish; mcp-freeze update reinstalls it"
        in capsys.readouterr().out
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert run("update", frozen, "fetch") == 0
    assert "Reinstall it? [y/N]" in capsys.readouterr().out
    assert '"complete": true' in marker.read_text()
    assert run("check", frozen) == 0


@pytest.mark.parametrize("answer", ["n\n", "\n", "maybe\n", "", None])
def test_update_installs_nothing_unless_confirmed(tmp_path, frozen, calls, monkeypatch, answer, capsys):  # fmt: skip
    lock = (tmp_path / "frozen/github/package-lock.json").read_text()
    monkeypatch.setenv("FAKE_VERSION", "1.1.0")
    # None is a closed stdin, as with `mcp-freeze update ... <&-`.
    monkeypatch.setattr("sys.stdin", None if answer is None else io.StringIO(answer))
    assert run("update", frozen, "github") == 1
    assert "Nothing changed." in capsys.readouterr().out
    assert (tmp_path / "frozen/github/package-lock.json").read_text() == lock


def test_every_resolve_uses_the_cooldown(tmp_path, config, calls):
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert run("check", config) == 0
    assert run("update", config, "fetch") == 0
    resolves = [call for call in calls() if call["args"][0] in ("install", "lock")]
    assert len(resolves) == 3 + 3 + 1
    week_ago = datetime.now(UTC) - timedelta(days=7)
    for call in resolves:
        stamp = re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", " ".join(call["args"]))
        assert stamp, call["args"]
        published = datetime.strptime(stamp.group(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        assert abs(published - week_ago) < timedelta(minutes=1)


def test_npm_and_uv_run_in_the_install_without_stdin_or_another_venv(tmp_path, config, calls, monkeypatch):  # fmt: skip
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "active"))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "elsewhere"))
    # Give this process a stdin that is not /dev/null, as a terminal would be.
    reader, writer = os.pipe()
    saved = os.dup(0)
    os.dup2(reader, 0)
    try:
        assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    finally:
        os.dup2(saved, 0)
        for fd in (saved, reader, writer):
            os.close(fd)
    for call in calls():
        assert call["stdin_is_devnull"]
        assert "VIRTUAL_ENV" not in call["env"] and "UV_PROJECT_ENVIRONMENT" not in call["env"]


def test_secrets_in_npx_and_uvx_arguments_go_nowhere(tmp_path, calls, capsys):
    servers = {
        "db": {"command": "npx", "args": ["-y", "server-db", f"postgresql://app:{SECRET}@db/app"]},
        "api": {"command": "uvx", "args": ["server-api", "--token", SECRET]},
    }
    config = write_config(tmp_path, servers)
    assert run("plan", config, "--dir", tmp_path / "frozen") == 1
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert run("plan", config, "--dir", tmp_path / "frozen") == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert SECRET not in json.dumps(calls())
    for path in (tmp_path / "frozen").rglob("*"):
        assert path.is_dir() or path.is_symlink() or SECRET not in path.read_text()
    assert entries(config)["api"]["args"] == ["--token", SECRET]


@pytest.mark.parametrize("name", ["../escape", "..", ".", "", "a/b"])
def test_an_executable_name_from_package_metadata_cannot_leave_the_install(tmp_path, name):
    from mcp_freeze.install import FreezeError, executable

    (tmp_path / "node_modules/.bin/a").mkdir(parents=True)
    (tmp_path / "node_modules/.bin/a/b").write_text("")
    (tmp_path / "node_modules/escape").write_text("")
    with pytest.raises(FreezeError, match="no executable named"):
        executable("npm", tmp_path, name)


def test_update_keeps_the_old_install_if_the_new_one_lacks_the_command(tmp_path, frozen, calls, monkeypatch, capsys):  # fmt: skip
    monkeypatch.setenv("FAKE_VERSION", "2.0.0")
    monkeypatch.setenv("FAKE_BIN", json.dumps({"renamed": "cli.js"}))
    with pytest.raises(SystemExit) as exc:
        run("update", frozen, "memory", "--yes")
    assert exc.value.code == 2
    assert "the new install has no server-memory" in capsys.readouterr().err
    assert Path(entries(frozen)["memory"]["command"]).is_symlink()
    assert '"version": "1.0.0"' in (tmp_path / "frozen/memory/package-lock.json").read_text()


def test_terminating_an_update_rolls_it_back(tmp_path, frozen, calls):
    env = {**os.environ, "FAKE_VERSION": "2.0.0", "FAKE_TERMINATE": "npm ci"}
    command = [sys.executable, "-m", "mcp_freeze.cli", "update", str(frozen), "memory", "--yes"]
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 130
    assert "interrupted; an install in progress was rolled back" in result.stderr
    install = tmp_path / "frozen" / "memory"
    assert '"version": "1.0.0"' in (install / "package-lock.json").read_text()
    assert '"complete": true' in (install / "mcp-freeze.json").read_text()
    assert sorted(p.name for p in (tmp_path / "frozen").iterdir()) == ["fetch", "github", "memory"]


def test_a_killed_update_is_reported_and_repaired(tmp_path, frozen, calls, monkeypatch, capsys):
    # SIGKILL cannot be caught: the old install stays aside and the new one is unfinished.
    env = {**os.environ, "FAKE_VERSION": "2.0.0", "FAKE_KILL": "npm ci"}
    command = [sys.executable, "-m", "mcp_freeze.cli", "update", str(frozen), "memory", "--yes"]
    result = subprocess.run(command, env=env, capture_output=True, timeout=60, check=False)
    assert result.returncode == -9
    install = tmp_path / "frozen" / "memory"
    assert json.loads((install / "mcp-freeze.json").read_text())["complete"] is False
    capsys.readouterr()
    assert run("check", frozen) == 1
    assert "memory: the install did not finish" in capsys.readouterr().out
    monkeypatch.setenv("FAKE_VERSION", "2.0.0")
    assert run("update", frozen, "memory", "--yes") == 0
    capsys.readouterr()
    run("check", frozen)  # the other servers now drift to 2.0.0
    assert "memory: up to date (2 packages)" in capsys.readouterr().out


def test_a_killed_apply_is_not_taken_for_a_finished_install(tmp_path, calls, capsys):
    config = write_config(tmp_path, {"memory": SERVERS["memory"]})
    env = {**os.environ, "FAKE_KILL": "npm ci"}
    command = [sys.executable, "-m", "mcp_freeze.cli", "apply", str(config), "--dir"]
    result = subprocess.run(
        [*command, str(tmp_path / "frozen")], env=env, capture_output=True, timeout=60, check=False
    )
    assert result.returncode == -9
    assert entries(config) == {"memory": SERVERS["memory"]}
    assert run("plan", config, "--dir", tmp_path / "frozen") == 1
    assert "(installed there)" not in capsys.readouterr().out
    assert run("apply", config, "--dir", tmp_path / "frozen") == 0
    assert entries(config)["memory"]["command"].endswith("/.bin/server-memory")


def test_update_refuses_an_install_folder_others_can_change(tmp_path, frozen, calls, capsys):
    (tmp_path / "frozen").chmod(0o775)
    with pytest.raises(SystemExit) as exc:
        run("update", frozen, "memory", "--yes")
    assert exc.value.code == 2
    assert "must be yours and not writable by others" in capsys.readouterr().err


def test_a_vanished_install_is_reported(tmp_path, frozen, calls, capsys):
    os.rename(tmp_path / "frozen" / "fetch", tmp_path / "gone")
    capsys.readouterr()
    assert run("check", frozen) == 1
    assert f"fetch: {tmp_path / 'frozen' / 'fetch'} no longer exists" in capsys.readouterr().out
    assert run("plan", frozen, "--dir", tmp_path / "frozen") == 0
    assert f"{tmp_path / 'frozen' / 'fetch'} no longer exists" in capsys.readouterr().out


def test_a_resolve_failure_mentions_the_cooldown(tmp_path, config, calls, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_FAIL", "uv lock")
    assert run("apply", config, "--dir", tmp_path / "frozen") == 1
    assert "were left out; --cooldown 0 allows them" in capsys.readouterr().err
    assert run("apply", config, "--dir", tmp_path / "frozen", "--cooldown", "0") == 1
    assert "--cooldown 0 allows them" not in capsys.readouterr().err


def test_names_cannot_add_lines_to_the_output(tmp_path, calls, capsys):
    servers = {"x\nFroze 9 of 9 servers": {"command": "docker"}}
    assert run("plan", write_config(tmp_path, servers), "--dir", tmp_path / "f") == 0
    assert capsys.readouterr().out.splitlines() == [
        "Left alone:",
        "  xFroze 9 of 9 servers  launched with docker, not npx or uvx",
    ]


def test_error_messages_are_printable(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        run("plan", tmp_path / "missing\x1b[2J.json", "--dir", tmp_path)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "\x1b" not in err and "missing[2J.json" in err


def test_restore_puts_back_the_launch_command(tmp_path, frozen, calls, state, capsys):
    data = json.loads(frozen.read_text())
    data["mcpServers"]["github"]["args"].append("--read-only")
    data["mcpServers"]["github"]["env"]["GITHUB_HOST"] = "github.example.com"
    frozen.write_text(json.dumps(data, indent=2))
    capsys.readouterr()
    assert run("restore", frozen, "github") == 0
    assert entries(frozen)["github"] == {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github", "--toolsets", "repos", "--read-only"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": SECRET, "GITHUB_HOST": "github.example.com"},
    }
    assert entries(frozen)["fetch"]["command"].endswith("/.venv/bin/mcp-server-fetch")
    out = capsys.readouterr().out
    assert "github: launched with npx -y @modelcontextprotocol/server-github again." in out
    assert SECRET not in out
    assert len(list(state.iterdir())) == 2
    assert (tmp_path / "frozen/github/package-lock.json").exists()


def test_freezing_a_restored_server_again_reuses_its_install(tmp_path, frozen, calls, capsys):
    before = entries(frozen)["fetch"]
    assert run("restore", frozen, "fetch") == 0
    assert entries(frozen)["fetch"] == SERVERS["fetch"]
    count = len(calls())
    assert run("apply", frozen, "--dir", tmp_path / "frozen") == 0
    assert entries(frozen)["fetch"] == before
    assert len(calls()) == count


@pytest.mark.parametrize(
    ("name", "message"), [("nope", "no server named nope"), ("postgres", "postgres is not frozen")]
)
def test_restore_needs_a_frozen_server(tmp_path, frozen, calls, state, name, message, capsys):
    before = frozen.read_bytes()
    with pytest.raises(SystemExit) as exc:
        run("restore", frozen, name)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert frozen.read_bytes() == before
    assert len(list(state.iterdir())) == 1


def test_install_scripts_run_only_for_allowed_packages(tmp_path, config, calls, capsys):
    allowed = ["--allow-scripts", "fake-transitive", "--allow-scripts", "not-in-any-lockfile"]
    assert run("apply", config, "--dir", tmp_path / "frozen", *allowed) == 0
    rebuilds = [(call["cwd"], call["args"]) for call in calls() if call["args"][0] == "rebuild"]
    assert rebuilds == [
        (str(tmp_path / f"frozen/{name}"), ["rebuild", "--ignore-scripts=false", "fake-transitive"])
        for name in ("memory", "github")
    ]
    install = tmp_path / "frozen/github"
    assert (install / "node_modules/fake-transitive/built.txt").exists()
    assert not (install / "node_modules/@modelcontextprotocol/server-github/built.txt").exists()
    assert json.loads((install / "mcp-freeze.json").read_text())["scripts"] == ["fake-transitive"]
    assert "github: ran the install scripts of fake-transitive" in capsys.readouterr().out


def test_update_runs_the_allowed_scripts_again(tmp_path, config, calls, monkeypatch):
    allowed = ["--allow-scripts", "fake-transitive"]
    assert run("apply", config, "--dir", tmp_path / "frozen", *allowed) == 0
    monkeypatch.setenv("FAKE_VERSION", "2.0.0")
    count = len(calls())
    assert run("update", config, "memory", "--yes") == 0
    assert ["rebuild", "--ignore-scripts=false", "fake-transitive"] in [
        call["args"] for call in calls()[count:]
    ]
    assert (tmp_path / "frozen/memory/node_modules/fake-transitive/built.txt").exists()


def test_scripts_can_be_allowed_for_a_frozen_server(tmp_path, frozen, calls, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert run("update", frozen, "memory", "--allow-scripts", "fake-transitive") == 0
    out = capsys.readouterr().out
    assert "memory: the install scripts of fake-transitive have not run in it yet" in out
    assert "Reinstall it? [y/N]" in out
    marker = json.loads((tmp_path / "frozen/memory/mcp-freeze.json").read_text())
    assert marker["scripts"] == ["fake-transitive"]
    assert run("update", frozen, "memory", "--allow-scripts", "fake-transitive") == 0
    assert "memory is up to date." in capsys.readouterr().out


def test_a_failed_install_script_leaves_the_server_as_it_was(tmp_path, config, calls, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "npm rebuild")
    servers = {"memory": SERVERS["memory"]}
    config = write_config(tmp_path, servers)
    assert run("apply", config, "--dir", tmp_path / "f", "--allow-scripts", "fake-transitive") == 1
    assert entries(config) == servers
    assert list((tmp_path / "f").iterdir()) == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["update", "{config}", "fetch", "--allow-scripts", "x"], "only applies to servers installed with npm"),
        (["apply", "{config}", "--dir", "{dir}", "--allow-scripts", "../x"], "must be an npm package name"),
        (["apply", "{config}", "--dir", "{dir}", "--allow-scripts", "--ignore-scripts"], "expected one argument"),
    ],
)  # fmt: skip
def test_allow_scripts_takes_npm_package_names(tmp_path, frozen, calls, args, message, capsys):
    count = len(calls())
    values = {"config": frozen, "dir": tmp_path / "frozen"}
    with pytest.raises(SystemExit) as exc:
        run(*[arg.format(**values) for arg in args])
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert len(calls()) == count


def test_only_limits_plan_and_apply_to_named_servers(tmp_path, config, calls, capsys):
    assert run("plan", config, "--dir", tmp_path / "frozen", "--only", "fetch") == 1
    assert capsys.readouterr().out.splitlines() == [
        f"Would freeze into {tmp_path / 'frozen'}:",
        "  fetch  uv   mcp-server-fetch==2025.4.7",
    ]
    assert run("apply", config, "--dir", tmp_path / "frozen", "--only", "fetch") == 0
    assert {call["tool"] for call in calls()} == {"uv"}
    servers = entries(config)
    assert servers["fetch"]["command"].endswith("/.venv/bin/mcp-server-fetch")
    assert {name: servers[name] for name in servers if name != "fetch"} == {
        name: entry for name, entry in SERVERS.items() if name != "fetch"
    }
    assert [p.name for p in (tmp_path / "frozen").iterdir()] == ["fetch"]


def test_only_can_be_repeated_and_shows_why_a_named_server_is_left_alone(tmp_path, config, calls, capsys):  # fmt: skip
    only = ["--only", "memory", "--only", "postgres"]
    assert run("plan", config, "--dir", tmp_path / "frozen", *only) == 1
    out = capsys.readouterr().out
    assert "  memory  npm  @modelcontextprotocol/server-memory@2025.4.25" in out
    assert "postgres  launched with docker, not npx or uvx" in out
    assert "github" not in out and "fetch" not in out


@pytest.mark.parametrize("command", ["plan", "apply"])
def test_only_with_an_unknown_name_changes_nothing(tmp_path, config, calls, command, capsys):
    before = config.read_bytes()
    with pytest.raises(SystemExit) as exc:
        run(command, config, "--dir", tmp_path / "frozen", "--only", "fetch", "--only", "nope")
    assert exc.value.code == 2
    assert "has no server named nope" in capsys.readouterr().err
    assert config.read_bytes() == before
    assert calls() == []
    assert not (tmp_path / "frozen").exists()
