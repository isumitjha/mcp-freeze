"""Install servers from lockfiles with npm or uv, and compare those lockfiles."""

import json
import os
import secrets
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mcp_freeze.config import Launcher

MARKER = "mcp-freeze.json"
MANIFEST = {"npm": "package.json", "uv": "pyproject.toml"}
LOCKFILE = {"npm": "package-lock.json", "uv": "uv.lock"}
BIN = {"npm": ("node_modules", ".bin"), "uv": (".venv", "bin")}
# Everything mcp-freeze puts into an install folder. A folder with anything else is not replaced.
MANAGED = {kind: {MARKER, MANIFEST[kind], LOCKFILE[kind], BIN[kind][0]} for kind in MANIFEST}
TIMEOUT = 600  # seconds, for each npm or uv command


class FreezeError(Exception):
    pass


@dataclass(frozen=True)
class Install:
    """A directory that mcp-freeze installed a server into."""

    path: Path
    kind: str
    server: str
    launcher: tuple[str, ...]  # what the server was launched with before
    complete: bool  # False if an install stopped before it finished
    scripts: tuple[str, ...]  # npm packages whose install scripts were allowed to run


def read_marker(path: Path) -> dict[str, Any] | None:
    """The marker of the install at `path`, or None if mcp-freeze did not make it."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return None
        if not stat.S_ISREG(os.lstat(path / MARKER).st_mode):
            return None
        marker = json.loads((path / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    valid = (
        isinstance(marker, dict)
        and marker.get("kind") in MANIFEST
        and isinstance(marker.get("server"), str)
        and isinstance(marker.get("launcher"), list)
        and all(isinstance(arg, str) for arg in marker["launcher"])
        and isinstance(marker.get("complete"), bool)
        and isinstance(marker.get("scripts", []), list)
        and all(isinstance(name, str) for name in marker.get("scripts", []))
    )
    return marker if valid else None


def find(command: str) -> Install | None:
    """The install that a server's `command` runs from, if mcp-freeze made it."""
    path = Path(command)
    if not path.is_absolute() or len(path.parts) < 4:
        return None
    marker = read_marker(path.parents[2])
    if not marker or path.parts[-3:-1] != BIN[marker["kind"]]:
        return None
    return Install(
        path=path.parents[2],
        kind=marker["kind"],
        server=marker["server"],
        launcher=tuple(marker["launcher"]),
        complete=marker["complete"],
        scripts=tuple(marker.get("scripts", [])),  # absent in installs made by 0.1.0
    )


def lost(command: str) -> Path | None:
    """The folder that `command` would run from, if it looks like an install that is gone."""
    path = Path(command)
    if not path.is_absolute() or len(path.parts) < 4 or path.parts[-3:-1] not in BIN.values():
        return None
    return None if os.path.lexists(path.parents[2]) else path.parents[2]


def foreign(path: Path, kind: str) -> list[str]:
    """What the install folder at `path` holds that mcp-freeze did not put there."""
    return sorted(set(os.listdir(path)) - MANAGED[kind])


def check_folder(directory: Path) -> None:
    """Refuse a folder for installs that another user could change, directly or by renaming
    it through a parent folder, since they could swap in their own code for a server to run."""
    for path in (directory, *directory.parents):
        info = path.stat()
        shared = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        if path == directory and (info.st_uid != os.getuid() or shared):
            raise FreezeError(f"{path} must be yours and not writable by others (chmod go-w)")
        sticky = info.st_mode & stat.S_ISVTX
        if path != directory and (info.st_uid not in (0, os.getuid()) or shared and not sticky):
            raise FreezeError(f"other users can replace {directory} through {path}")


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def run(tool: str, *args: str, cwd: Path) -> None:
    # Only absolute PATH entries: a relative one such as "." could run a planted npm or uv.
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    executable = shutil.which(tool, path=os.pathsep.join(filter(os.path.isabs, entries)))
    if not executable:
        raise FreezeError(f"{tool} was not found on PATH")
    # uv would install into an active virtual environment instead of the one in `cwd`.
    unset = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    env = {key: value for key, value in os.environ.items() if key not in unset}
    try:
        result = subprocess.run(
            [executable, *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FreezeError(f"{tool} {args[0]} did not finish within {TIMEOUT} seconds") from exc
    except OSError as exc:
        raise FreezeError(f"cannot run {tool}: {exc.strerror or exc}") from exc
    if result.returncode != 0:
        output = (result.stderr.strip() or result.stdout.strip()).splitlines()[-20:]
        heading = f"{tool} {args[0]} failed with exit status {result.returncode}"
        raise FreezeError("\n".join([heading, *(f"  {line}" for line in output)]))


def cutoff(days: int) -> str | None:
    """The latest publication time a version may have, or None without a cooldown."""
    return f"{datetime.now(UTC) - timedelta(days=days):%Y-%m-%dT%H:%M:%SZ}" if days else None


def lock(kind: str, path: Path, before: str | None) -> None:
    """Resolve the manifest in `path` into a new lockfile, using only versions up to `before`."""
    try:
        if kind == "npm":
            cooldown = [f"--before={before}"] if before else []
            flags = ["--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"]
            run("npm", "install", *flags, *cooldown, cwd=path)
        else:
            cooldown = ["--exclude-newer", before] if before else []
            run("uv", "lock", "--no-build", *cooldown, cwd=path)
    except FreezeError as exc:
        if not before:
            raise
        hint = f"versions published after {before} were left out; --cooldown 0 allows them"
        raise FreezeError(f"{exc}\n  ({hint})") from exc


def sync(kind: str, path: Path) -> None:
    """Install exactly what the lockfile lists, without install scripts or source builds."""
    if kind == "npm":
        run("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=path)
    else:
        run("uv", "sync", "--frozen", "--no-build", cwd=path)


def versions(kind: str, path: Path) -> dict[str, set[str]]:
    """The versions that the lockfile in `path` holds of each package."""
    lockfile = path / LOCKFILE[kind]
    try:
        text = lockfile.read_text(encoding="utf-8")
        if kind == "npm":
            pairs = [
                (key.rpartition("node_modules/")[2], entry.get("version", "?"))
                for key, entry in json.loads(text)["packages"].items()
                if key and not entry.get("link")
            ]
        else:
            pairs = [
                (package["name"], package.get("version", "?"))
                for package in tomllib.loads(text)["package"]
                if "virtual" not in package.get("source", {})
            ]
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
        raise FreezeError(f"cannot read the packages in {lockfile}") from exc
    found: dict[str, set[str]] = {}
    for name, version in pairs:
        found.setdefault(str(name), set()).add(str(version))
    return found


def diff(old: dict[str, set[str]], new: dict[str, set[str]]) -> list[str]:
    """One line per package whose versions differ: `+` added, `-` removed, `~` changed."""
    lines = []
    for name in sorted(old.keys() | new.keys()):
        before = ", ".join(sorted(old.get(name, ())))
        after = ", ".join(sorted(new.get(name, ())))
        if not before:
            lines.append(f"+ {name} {after}")
        elif not after:
            lines.append(f"- {name} {before}")
        elif before != after:
            lines.append(f"~ {name} {before} -> {after}")
    return lines


def npm_bin(path: Path, package: str) -> str:
    """The executable npx runs for `package`: its only one, or the one named after it."""
    manifest = path / "node_modules" / package / "package.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FreezeError(f"cannot read {manifest}") from exc
    unscoped = package.rpartition("/")[2]
    bins = data.get("bin") if isinstance(data, dict) else None
    if isinstance(bins, str):
        bins = {unscoped: bins}
    if not isinstance(bins, dict) or not bins:
        raise FreezeError(f"{package} has no executable to run")
    if len({str(target) for target in bins.values()}) == 1:
        return str(next(iter(bins)))
    if unscoped in bins:
        return unscoped
    raise FreezeError(
        f"{package} has several executables and none is named {unscoped}; "
        f"choose one with npx --package {package} NAME"
    )


def executable(kind: str, path: Path, name: str) -> Path:
    command = path.joinpath(*BIN[kind], name)
    if name in ("", ".", "..") or Path(name).name != name or not os.path.exists(command):
        raise FreezeError(f"the install has no executable named {name}")
    return command


def build[T](path: Path, populate: Callable[[Path], T]) -> T:
    """Create the install directory `path` with `populate`. An earlier install there is moved
    aside first, put back if anything fails, and removed once the new one is complete."""
    aside = None
    if os.path.lexists(path):
        marker = read_marker(path)
        if not marker or foreign(path, marker["kind"]):
            raise FreezeError(f"{path} holds files mcp-freeze did not make; it was left as it is")
        aside = path.with_name(f".{path.name}.old-{secrets.token_hex(4)}")
        os.rename(path, aside)
    try:
        os.mkdir(path, 0o755)
    except OSError:
        if aside:
            os.rename(aside, path)
        raise
    try:
        result = populate(path)
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        if aside:
            os.rename(aside, path)
        raise
    if aside:
        shutil.rmtree(aside, ignore_errors=True)
    return result


def write_marker(
    path: Path,
    kind: str,
    server: str,
    launcher: tuple[str, ...],
    complete: bool,
    scripts: tuple[str, ...] = (),
) -> None:
    marker = {"kind": kind, "server": server, "launcher": list(launcher), "complete": complete}
    write_json(path / MARKER, {**marker, "scripts": list(scripts)})


def run_scripts(path: Path, allowed: tuple[str, ...]) -> tuple[str, ...]:
    """Run the install scripts of the `allowed` npm packages that the install at `path` has, and
    of no other package; return their names. npm rebuild skips names that are not installed
    without a word, so only those in the lockfile are named."""
    present = tuple(sorted(set(allowed) & versions("npm", path).keys()))
    if present:
        run("npm", "rebuild", "--ignore-scripts=false", *present, cwd=path)
    return present


def installed_command(launcher: Launcher, path: Path) -> Path:
    """The executable that starts `launcher`'s server from the install at `path`."""
    if launcher.command:
        return executable(launcher.kind, path, launcher.command)
    package = launcher.requirements[0].rpartition("@")[0]
    return executable("npm", path, npm_bin(path, package))


def python_version(venv: Path) -> str:
    """The X.Y version of the Python in `venv`, from its pyvenv.cfg."""
    for line in (venv / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        parts = value.strip().split(".")
        if key.strip() in ("version_info", "version") and all(p.isdigit() for p in parts[:2]):
            return ".".join(parts[:2])
    raise FreezeError(f"cannot tell which Python {venv} uses")


def pyproject(requirements: tuple[str, ...], python: str) -> str:
    # A virtual project: uv installs its dependencies but never builds the project itself.
    dependencies = ", ".join(json.dumps(requirement) for requirement in requirements)
    return (
        '[project]\nname = "frozen-mcp-server"\nversion = "0"\n'
        f'requires-python = "=={python}.*"\ndependencies = [{dependencies}]\n\n'
        "[tool.uv]\npackage = false\n"
    )


def freeze(
    launcher: Launcher, server: str, path: Path, before: str | None, allowed: tuple[str, ...] = ()
) -> Path:
    """Install `launcher`'s packages into `path`; return the command that starts the server.
    Only the install scripts of `allowed` npm packages run."""

    def populate(path: Path) -> Path:
        # The marker comes first, so a later run knows that an unfinished install is its own.
        write_marker(path, launcher.kind, server, launcher.prefix, complete=False)
        if launcher.kind == "npm":
            name, _, version = launcher.requirements[0].rpartition("@")
            write_json(path / "package.json", {"private": True, "dependencies": {name: version}})
        else:
            # Lock for the minor version of the Python that runs the server, as uvx does,
            # rather than for every version the packages support.
            python = ["--python", launcher.python] if launcher.python else []
            run("uv", "venv", "--no-project", "--quiet", *python, ".venv", cwd=path)
            version = python_version(path / ".venv")
            (path / "pyproject.toml").write_text(pyproject(launcher.requirements, version))
        lock(launcher.kind, path, before)
        sync(launcher.kind, path)
        scripts = run_scripts(path, allowed) if launcher.kind == "npm" else ()
        command = installed_command(launcher, path)
        write_marker(path, launcher.kind, server, launcher.prefix, complete=True, scripts=scripts)
        return command

    return build(path, populate)


def resolve(install: Install, before: str | None, workdir: Path) -> Path:
    """A new folder in `workdir` with `install`'s manifest and a fresh lockfile for it."""
    fresh = workdir / install.path.name
    fresh.mkdir()
    manifest = MANIFEST[install.kind]
    shutil.copyfile(install.path / manifest, fresh / manifest)
    lock(install.kind, fresh, before)
    return fresh


def reinstall(install: Install, fresh: Path, command: str, allowed: tuple[str, ...]) -> None:
    """Replace `install` with the lockfile in `fresh`; keep the old one if anything fails. Only
    the install scripts of `allowed` npm packages run."""

    def populate(path: Path) -> None:
        write_marker(path, install.kind, install.server, install.launcher, complete=False)
        for name in (MANIFEST[install.kind], LOCKFILE[install.kind]):
            shutil.copyfile(fresh / name, path / name)
        sync(install.kind, path)
        scripts = run_scripts(path, allowed) if install.kind == "npm" else ()
        if not os.path.exists(command):
            raise FreezeError(f"the new install has no {Path(command).name}")
        marker = (install.kind, install.server, install.launcher)
        write_marker(path, *marker, complete=True, scripts=scripts)

    build(install.path, populate)
