"""Stands in for npm and uv in the tests: records every call and fakes just enough of each
command for mcp-freeze to work with, without the network.

FAKE_VERSION      version given to every resolved package (default 1.0.0)
FAKE_FAIL         "TOOL COMMAND" that exits 1, such as "npm ci"
FAKE_FAIL_PACKAGE resolving fails when this package is a dependency
FAKE_BIN          JSON for the `bin` field of the top-level npm packages
FAKE_SCRIPTS      extra executables, comma-separated, that `uv sync` installs
FAKE_TERMINATE    "TOOL COMMAND" that sends SIGTERM to the process that ran it, then hangs
FAKE_KILL         the same with SIGKILL
"""

import json
import os
import re
import signal
import sys
import time
import tomllib
from pathlib import Path

tool, command, *rest = sys.argv[1:]
cwd = Path.cwd()
version = os.environ.get("FAKE_VERSION", "1.0.0")
with open(os.environ["MCP_FREEZE_LOG"], "a", encoding="utf-8") as log:
    stdin = os.path.samestat(os.fstat(0), os.stat(os.devnull))
    call = {"tool": tool, "args": [command, *rest], "cwd": str(cwd), "env": dict(os.environ)}
    log.write(json.dumps({**call, "stdin_is_devnull": stdin}) + "\n")
if os.environ.get("FAKE_FAIL") == f"{tool} {command}":
    sys.exit(f"{tool} error: fake failure")
for name, number in (("FAKE_TERMINATE", signal.SIGTERM), ("FAKE_KILL", signal.SIGKILL)):
    if os.environ.get(name) == f"{tool} {command}":
        os.kill(os.getppid(), number)
        time.sleep(30)


def resolvable(names):
    if os.environ.get("FAKE_FAIL_PACKAGE") in names:
        sys.exit(f"{tool} error: no matching version for {os.environ['FAKE_FAIL_PACKAGE']}")


if (tool, command) == ("npm", "install"):
    dependencies = json.loads((cwd / "package.json").read_text())["dependencies"]
    resolvable(dependencies)
    packages = {"": {"dependencies": dependencies}}
    for name in [*dependencies, "fake-transitive"]:
        packages[f"node_modules/{name}"] = {"version": version}
    lock = {"name": cwd.name, "lockfileVersion": 3, "packages": packages}
    (cwd / "package-lock.json").write_text(json.dumps(lock, indent=2))
elif (tool, command) == ("npm", "ci"):
    packages = json.loads((cwd / "package-lock.json").read_text())["packages"]
    for key, entry in packages.items():
        if not key:
            continue
        name = key.removeprefix("node_modules/")
        bins = {}
        if name in packages[""]["dependencies"]:
            bins = json.loads(os.environ.get("FAKE_BIN", "null")) or {name.split("/")[-1]: "cli.js"}
        (cwd / key).mkdir(parents=True)
        manifest = {"name": name, "version": entry["version"], "bin": bins}
        (cwd / key / "package.json").write_text(json.dumps(manifest))
        for bin_name, target in (
            {name.split("/")[-1]: bins} if isinstance(bins, str) else bins
        ).items():
            (cwd / key / target).write_text("#!/usr/bin/env node\n")
            (cwd / "node_modules" / ".bin").mkdir(exist_ok=True)
            link = cwd / "node_modules" / ".bin" / bin_name
            link.symlink_to(f"../{name}/{target}")
elif (tool, command) == ("npm", "rebuild"):
    for name in [arg for arg in rest if not arg.startswith("-")]:
        (cwd / "node_modules" / name / "built.txt").write_text("ran its install script")
elif (tool, command) == ("uv", "venv"):
    (cwd / rest[-1]).mkdir()
    (cwd / rest[-1] / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = 3.13\n")
elif (tool, command) == ("uv", "lock"):
    requirements = tomllib.loads((cwd / "pyproject.toml").read_text())["project"]["dependencies"]
    names = [re.split(r"[\[=<>!~]", requirement)[0] for requirement in requirements]
    resolvable(names)
    entries = ['name = "frozen-mcp-server"\nversion = "0"\nsource = { virtual = "." }']
    for name in [*names, "fake-transitive"]:
        source = 'source = { registry = "https://pypi.org/simple" }'
        entries.append(f'name = "{name}"\nversion = "{version}"\n{source}')
    (cwd / "uv.lock").write_text(
        "version = 1\n" + "".join(f"\n[[package]]\n{e}\n" for e in entries)
    )
elif (tool, command) == ("uv", "sync"):
    scripts = cwd / ".venv" / "bin"
    scripts.mkdir(parents=True, exist_ok=True)
    packages = tomllib.loads((cwd / "uv.lock").read_text())["package"]
    extra = os.environ.get("FAKE_SCRIPTS", "").split(",")
    for name in [p["name"] for p in packages if "virtual" not in p["source"]] + extra:
        if name:
            (scripts / name).write_text("#!/bin/sh\n")
else:
    sys.exit(f"unexpected call: {tool} {command}")
