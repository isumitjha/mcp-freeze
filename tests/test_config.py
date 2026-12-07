import contextlib
import json
import os
import stat

import pytest

from mcp_freeze.config import ConfigError, Launcher, load, parse, save


def launcher(command, *args):
    found = parse({"command": command, "args": list(args)})
    assert isinstance(found, Launcher), found
    return found


@pytest.mark.parametrize(
    ("args", "requirement", "command", "kept"),
    [
        (["-y", "@modelcontextprotocol/server-memory"], "@modelcontextprotocol/server-memory@latest", None, []),
        (["--yes", "server-x@1.2.3", "--port", "3000"], "server-x@1.2.3", None, ["--port", "3000"]),
        (["-y", "@scope/server@^2.1", "-y"], "@scope/server@^2.1", None, ["-y"]),
        (["server-x@next"], "server-x@next", None, []),
        (["-y", "--", "server-x@1.0.0", "/data"], "server-x@1.0.0", None, ["/data"]),
        (["-y", "-p", "server-x@1.0.0", "server-x-stdio", "a"], "server-x@1.0.0", "server-x-stdio", ["a"]),
        (["--package=server-x@~1.0", "-y", "x-cli"], "server-x@~1.0", "x-cli", []),
    ],
)  # fmt: skip
def test_npx_forms(args, requirement, command, kept):
    found = launcher("npx", *args)
    assert (found.kind, found.requirements, found.command) == ("npm", (requirement,), command)
    assert found.args == tuple(kept)
    assert found.prefix == ("npx", *args[: len(args) - len(kept)])


@pytest.mark.parametrize(
    ("args", "requirements", "command", "python", "kept"),
    [
        (["mcp-server-fetch"], ["mcp-server-fetch"], "mcp-server-fetch", None, []),
        (["mcp-server-fetch==2025.4.7", "--ignore-robots-txt"], ["mcp-server-fetch==2025.4.7"], "mcp-server-fetch", None, ["--ignore-robots-txt"]),
        (["server-x@1.4", "a"], ["server-x==1.4"], "server-x", None, ["a"]),
        (["server-x@latest"], ["server-x"], "server-x", None, []),
        (["--from", "server-x[cli]>=1.2,<2", "x-stdio"], ["server-x[cli]>=1.2,<2"], "x-stdio", None, []),
        (["--from=server-x", "x-stdio", "--flag"], ["server-x"], "x-stdio", None, ["--flag"]),
        (["--python", "3.12", "--with", "httpx<1", "server-x"], ["server-x", "httpx<1"], "server-x", "3.12", []),
        (["-p", "3.13.1", "server-x==2"], ["server-x==2"], "server-x", "3.13.1", []),
    ],
)  # fmt: skip
def test_uvx_forms(args, requirements, command, python, kept):
    found = launcher("uvx", *args)
    assert (found.kind, found.command, found.python) == ("uv", command, python)
    assert found.requirements == tuple(requirements)
    assert found.args == tuple(kept)


def test_absolute_launcher_paths_are_understood():
    assert launcher("/opt/homebrew/bin/npx", "-y", "server-x").prefix[0] == "/opt/homebrew/bin/npx"
    assert launcher("/usr/local/bin/uvx", "server-x").kind == "uv"


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ({"type": "http", "url": "https://example.com/mcp"}, "no command"),
        ({"command": "node", "args": ["server.js"]}, "launched with node"),
        ({"command": "docker", "args": ["run", "-i", "mcp/x"]}, "launched with docker"),
        ({"command": "", "args": []}, "an empty command"),
        ({"command": "npx", "args": "-y server-x"}, "not a list of strings"),
        ({"command": "npx", "args": ["-y", 3]}, "not a list of strings"),
        ({"command": "npx", "args": ["-y"]}, "no package to run"),
        (
            {"command": "npx", "args": ["-y", "github:owner/repo"]},
            "not a name from the npm registry",
        ),
        ({"command": "npx", "args": ["-y", "./server"]}, "not a name from the npm registry"),
        (
            {"command": "npx", "args": ["-y", "https://host/x.tgz"]},
            "not a name from the npm registry",
        ),
        (
            {"command": "npx", "args": ["-y", "alias@npm:server-x"]},
            "not a name from the npm registry",
        ),
        (
            {"command": "npx", "args": ["-y", "server-x@1; touch /tmp/pwned"]},
            "not a name from the npm registry",
        ),
        ({"command": "npx", "args": ["--registry=https://r.example", "x"]}, "option --registry"),
        ({"command": "npx", "args": ["-c", "echo hi"]}, "option -c"),
        ({"command": "npx", "args": ["-p", "a", "-p", "b", "a"]}, "more than one --package"),
        ({"command": "npx", "args": ["-p", "a", "../bin"]}, "not a plain name"),
        ({"command": "npx", "args": ["-y", "--package"]}, "--package needs a value"),
        (
            {"command": "uvx", "args": ["--from", "git+https://host/repo", "x"]},
            "not a name from PyPI",
        ),
        ({"command": "uvx", "args": ["--from", "./server", "x"]}, "not a name from PyPI"),
        ({"command": "uvx", "args": ["server-x>=1 ; python_version<'4'"]}, "not a name from PyPI"),
        ({"command": "uvx", "args": ["--with", "a,b", "x"]}, "several packages in one value"),
        ({"command": "uvx", "args": ["--python", "pypy", "x"]}, "version such as 3.12"),
        ({"command": "uvx", "args": ["--from", "a", "--from", "b", "x"]}, "given twice"),
        (
            {"command": "uvx", "args": ["--index-url", "https://i.example", "x"]},
            "option --index-url",
        ),
        ({"command": "uvx", "args": ["--from", "a", "bin/x"]}, "not a plain name"),
        (
            {"command": "npx", "args": ["-y", "x"], "env": {"NPM_CONFIG_REGISTRY": "u"}},
            "NPM_CONFIG_REGISTRY",
        ),
        (
            {"command": "npx", "args": ["-y", "x"], "env": {"npm_config_before": "u"}},
            "npm_config_before",
        ),
        (
            {"command": "uvx", "args": ["x"], "env": {"UV_INDEX_URL": "u"}},
            "UV_INDEX_URL, which can change",
        ),
        ({"command": "uvx", "args": ["x"], "cwd": "/srv/project"}, "it sets cwd"),
    ],
)
def test_servers_it_does_not_understand(entry, reason):
    found = parse(entry)
    assert isinstance(found, str)
    assert reason in found


def test_reasons_never_repeat_values():
    # A URL can carry a token, and a short option its value.
    for args in (["-y", "https://user:hunter2@host/x.tgz"], ["-khunter2", "x"]):
        found = parse({"command": "npx", "args": args})
        assert isinstance(found, str)
        assert "hunter2" not in found
    found = parse({"command": "npx", "args": ["x"], "env": {"npm_config_token": "hunter2"}})
    assert isinstance(found, str)
    assert "hunter2" not in found


def test_other_env_and_keys_do_not_matter():
    entry = {"command": "npx", "args": ["-y", "x"], "env": {"API_KEY": "1"}, "type": "stdio"}
    assert isinstance(parse(entry), Launcher)


def write(tmp_path, text, name="config.json"):
    path = tmp_path / name
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"mcpServers": {}', "not valid JSON"),
        ('{"mcpServers": {}} // comment', "not valid JSON"),
        ("[]", "no mcpServers or servers object"),
        ('{"mcpServers": []}', "no mcpServers or servers object"),
        (
            '{"mcpServers": {"a": {"command": "x"}, "a": {"command": "y"}}}',
            'key "a" more than once',
        ),
        ('{"servers": {"a": {"env": {"K": "1", "K": "2"}}}}', 'key "K" more than once'),
    ],
)
def test_load_refuses_what_it_cannot_write_back(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load(str(write(tmp_path, text)))


def test_load_refuses_missing_files_directories_and_non_utf8(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load(str(tmp_path / "missing.json"))
    with pytest.raises(ConfigError, match="not a regular file"):
        load(str(tmp_path))
    (tmp_path / "latin1.json").write_bytes(b'{"servers": {"caf\xe9": {}}}')
    with pytest.raises(ConfigError, match="not UTF-8"):
        load(str(tmp_path / "latin1.json"))


def test_save_backs_up_first_and_keeps_indentation_and_mode(tmp_path, state):
    original = '{\n\t"mcpServers": {\n\t\t"a": {"command": "npx", "args": ["-y", "x"]}\n\t},\n\t"note": "café"\n}\n'
    path = write(tmp_path, original)
    path.chmod(0o640)
    config = load(str(path))
    config.data["mcpServers"]["a"]["command"] = "/frozen/a/node_modules/.bin/x"
    backup = save(config, config.data)
    assert backup.parent == state and backup.name.startswith(f"{tmp_path.name}-config.json.")
    assert backup.read_text() == original
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    text = path.read_text()
    assert text.startswith('{\n\t"mcpServers": {\n\t\t"a": {\n\t\t\t"command": "/frozen/')
    assert text.endswith('"note": "café"\n}\n')
    assert json.loads(text)["note"] == "café"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_save_twice_in_one_second_keeps_both_backups(tmp_path):
    path = write(tmp_path, '{"servers": {}}')
    first = save(load(str(path)), {"servers": {"a": {}}})
    second = save(load(str(path)), {"servers": {"b": {}}})
    assert first != second
    assert first.read_text() == '{"servers": {}}'
    assert second.read_text() == '{"servers": {"a": {}}}'
    assert path.read_text() == '{"servers": {"b": {}}}'


def test_save_writes_through_a_symlink(tmp_path):
    real = write(tmp_path, '{"servers": {}}\n', "real.json")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    save(load(str(link)), {"servers": {"a": {}}})
    assert link.is_symlink()
    assert json.loads(real.read_text()) == {"servers": {"a": {}}}


def test_save_refuses_a_file_that_changed_after_it_was_read(tmp_path):
    path = write(tmp_path, '{"servers": {}}')
    config = load(str(path))
    path.write_text('{"servers": {"added-meanwhile": {}}}')
    with pytest.raises(ConfigError, match="changed while mcp-freeze was running"):
        save(config, {"servers": {}})
    assert "added-meanwhile" in path.read_text()
    assert len(os.listdir(tmp_path)) == 1


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["-y", "server-x@.."], "not a name from the npm registry"),
        (["-y", "server-x@.evil.tgz"], "not a name from the npm registry"),
        (["-y", "server-x.tgz"], "not a name from the npm registry"),
        (["-y", "server-x@1.0.0.tar.gz"], "not a name from the npm registry"),
        (["-y", "-x"], "option -x"),
        (["-y", "--", "-x"], "not a name from the npm registry"),
    ],
)
def test_npx_specs_npm_would_read_as_paths(args, reason):
    found = parse({"command": "npx", "args": args})
    assert isinstance(found, str)
    assert reason in found


@pytest.mark.parametrize("args", [["server_x.whl"], ["--from", "server_x-1.0.tar.gz", "x"]])
def test_uvx_specs_uv_would_read_as_files(args):
    found = parse({"command": "uvx", "args": args})
    assert found == "a package is not a name from PyPI"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"servers": {"a": {"timeout": 1e400}}}', "number too large"),
        ('{"servers": {"a": {"n": ' + "9" * 5000 + "}}}", "cannot be read"),
        ('{"servers": {"a": "\\ud800"}}', "cannot be written back as UTF-8"),
    ],
)
def test_load_refuses_what_would_not_round_trip(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load(str(write(tmp_path, text)))


def test_duplicate_key_messages_stay_on_one_line(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load(str(write(tmp_path, '{"servers": {"a\\nb": {}, "a\\nb": {}}}')))
    assert "\n" not in str(exc.value)


def test_backups_go_to_the_home_state_folder_without_xdg(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path = write(tmp_path, '{"servers": {}}')
    backup = save(load(str(path)), {"servers": {"a": {}}})
    assert backup.parent == tmp_path / "home/.local/state/mcp-freeze/backups"


def test_deep_nesting_is_read_or_refused_but_never_crashes(tmp_path):
    path = write(tmp_path, '{"servers": {"a": ' + "[" * 100_000 + "]" * 100_000 + "}}")
    with contextlib.suppress(ConfigError):  # Python 3.13 refuses it, 3.14 reads it
        load(str(path))
