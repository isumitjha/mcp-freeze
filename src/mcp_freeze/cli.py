"""Freeze MCP servers launched with npx or uvx into installs with a committed lockfile."""

import argparse
import contextlib
import os
import re
import signal
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any

from mcp_freeze.config import (
    NPM_NAME,
    Config,
    ConfigError,
    Launcher,
    load,
    one_line,
    parse,
    save,
    servers,
)
from mcp_freeze.install import (
    LOCKFILE,
    FreezeError,
    Install,
    check_folder,
    cutoff,
    diff,
    find,
    foreign,
    freeze,
    installed_command,
    lost,
    read_marker,
    reinstall,
    resolve,
    versions,
)

COMMANDS = ("plan", "apply", "update", "check", "restore")
# Each server is installed into a folder named after it, so the name must be a plain file name.
FOLDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def printable(text: str) -> str:
    """Drop non-printable characters except newlines, so text from a config, a lockfile or npm
    and uv cannot send escape sequences or bidi overrides to the terminal."""
    return "".join(char for char in text if char.isprintable() or char == "\n")


def count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def say(text: str = "", error: bool = False) -> None:
    print(printable(text), file=sys.stderr if error else sys.stdout, flush=True)


def table(title: str, rows: list[tuple[str, str]]) -> None:
    if rows:
        width = max(len(one_line(name)) for name, _ in rows)
        say(f"{title}:")
        for name, text in rows:
            say(f"  {one_line(name):<{width}}  {text}")


@dataclass
class Survey:
    # section, name, how it is launched, and whether a finished install of it is there already
    freeze: list[tuple[str, str, Launcher, bool]] = field(default_factory=list)
    frozen: list[tuple[str, Install]] = field(default_factory=list)
    alone: list[tuple[str, str]] = field(default_factory=list)  # name, reason


def frozen_install(entry: Any) -> Install | None:
    command = entry.get("command") if isinstance(entry, dict) else None
    return find(command) if isinstance(command, str) else None


def occupied(path: Path, server: str, launcher: Launcher) -> str | None:
    """Why `path` cannot take the install of `server`, if it cannot."""
    if not os.path.lexists(path):
        return None
    marker = read_marker(path)
    if marker is None:
        return f"{path} exists and was not made by mcp-freeze"
    if marker["server"] != server:  # the same folder on a case-insensitive file system
        return f"{path} holds the install of server {one_line(marker['server'])}"
    if tuple(marker["launcher"]) != launcher.prefix:  # another config, or a changed command
        old = one_line(" ".join(marker["launcher"]))
        return f"{path} holds this server as launched with {old}; remove it to freeze this one"
    if extra := foreign(path, marker["kind"]):
        return f"{path} holds files mcp-freeze did not make: {one_line(', '.join(extra))}"
    return None


def finished(path: Path) -> bool:
    marker = read_marker(path)
    return bool(marker and marker["complete"])


def survey(config: Config, directory: Path, only: tuple[str, ...]) -> Survey:
    """What plan and apply would do with each server, or with those in `only` if it is given."""
    names = {name for _, name, _ in servers(config.data)}
    if missing := [one_line(name) for name in only if name not in names]:
        raise FreezeError(f"{config.path} has no server named {', '.join(missing)}")
    found = Survey()
    for section, name, entry in servers(config.data):
        if only and name not in only:
            continue
        command = entry.get("command") if isinstance(entry, dict) else None
        gone = lost(command) if isinstance(command, str) else None
        launcher = parse(entry)
        if install := frozen_install(entry):
            found.frozen.append((name, install))
        elif gone:
            found.alone.append((name, f"{gone} no longer exists"))
        elif isinstance(launcher, str):
            found.alone.append((name, launcher))
        elif not FOLDER_NAME.fullmatch(name):
            found.alone.append((name, "only letters, digits, '.', '_' and '-' work as folder name"))
        elif problem := occupied(directory / name, name, launcher):
            found.alone.append((name, problem))
        else:
            found.freeze.append((section, name, launcher, finished(directory / name)))
    folded = Counter(item[1].casefold() for item in found.freeze)
    for item in [item for item in found.freeze if folded[item[1].casefold()] > 1]:
        found.freeze.remove(item)
        found.alone.append((item[1], "another server would share its folder"))
    return found


def plan(config: Config, directory: Path, only: tuple[str, ...]) -> int:
    found = survey(config, directory, only)
    rows = [
        (name, f"{how.kind:<3}  {', '.join(how.requirements)}{' (installed there)' * done}")
        for _, name, how, done in found.freeze
    ]
    table(f"Would freeze into {directory}", rows)
    frozen = [(name, f"from {one_line(' '.join(i.launcher))}") for name, i in found.frozen]
    table("Already frozen", frozen)
    table("Left alone", found.alone)
    if not (found.freeze or found.frozen or found.alone):
        say(f"{config.path} lists no servers.")
    return 1 if found.freeze else 0


def apply(
    config: Config,
    directory: Path,
    only: tuple[str, ...],
    cooldown: int,
    allowed: tuple[str, ...],
) -> int:
    found = survey(config, directory, only)
    table("Left alone", found.alone)
    if not found.freeze:
        say("Nothing to freeze.")
        return 0
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    check_folder(directory)
    before = cutoff(cooldown)
    say(f"Using versions published before {before}." if before else "No cooldown.")
    failed = 0
    for section, name, launcher, done in found.freeze:
        path, label, command = directory / name, one_line(name), None
        if done:  # keep its lockfile: versions only change through update
            with contextlib.suppress(FreezeError, OSError):
                command = installed_command(launcher, path)
        try:
            if command:
                say(f"{label}: using the finished install in {path}")
            else:
                say(f"{label}: installing {', '.join(launcher.requirements)} with {launcher.kind}")
                command = freeze(launcher, name, path, before, allowed)
            packages = len(versions(launcher.kind, path))
            marker = read_marker(path)
            if marker and marker.get("scripts"):
                say(f"{label}: ran the install scripts of {', '.join(marker['scripts'])}")
        except (FreezeError, OSError) as exc:
            say(f"{label}: not frozen: {exc}", error=True)
            failed += 1
            continue
        say(f"{label}: {count(packages, 'package')} locked in {path / LOCKFILE[launcher.kind]}")
        entry = config.data[section][name]
        entry["command"], entry["args"] = str(command), list(launcher.args)
    if failed < len(found.freeze):
        try:
            backup = save(config, config.data)
        except ConfigError as exc:
            raise ConfigError(
                f"{exc}; the installs in {directory} are kept, run apply again"
            ) from exc
        frozen = len(found.freeze) - failed
        say(f"Froze {frozen} of {count(len(found.freeze), 'server')} in {config.path}.")
        say(f"Backup of the previous file: {backup}")
    return 1 if failed else 0


def confirm(question: str) -> bool:
    if sys.stdin is None:  # closed, as with `<&-`: no answer is never a yes
        return False
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:  # end of input, as in a script without --yes: never take that as a yes
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def update(config: Config, name: str, cooldown: int, yes: bool, allowed: tuple[str, ...]) -> int:
    label = one_line(name)
    entry = next((entry for _, server, entry in servers(config.data) if server == name), None)
    if entry is None:
        raise FreezeError(f"{config.path} has no server named {label}")
    install = frozen_install(entry)
    if not install:
        raise FreezeError(f"{label} is not frozen by mcp-freeze; see mcp-freeze plan")
    if allowed and install.kind != "npm":
        raise FreezeError("--allow-scripts only applies to servers installed with npm")
    check_folder(install.path.parent)
    if extra := foreign(install.path, install.kind):
        names = one_line(", ".join(extra))
        raise FreezeError(f"{install.path} holds files mcp-freeze did not make: {names}")
    command = entry["command"]
    with tempfile.TemporaryDirectory(prefix="mcp-freeze-") as workdir:
        fresh = resolve(install, cutoff(cooldown), Path(workdir))
        resolved = versions(install.kind, fresh)
        changes = diff(versions(install.kind, install.path), resolved)
        new = sorted((set(allowed) & resolved.keys()) - set(install.scripts))
        if changes:
            say(f"{label}: {count(len(changes), 'change')}")
            for line in changes:
                say(f"  {line}")
        elif new:
            say(f"{label}: the install scripts of {', '.join(new)} have not run in it yet")
        elif install.complete and os.path.exists(command):
            say(f"{label} is up to date.")
            return 0
        else:
            problem = f"has no {Path(command).name}" if install.complete else "did not finish"
            say(f"{label}: the lockfile is current, but the install {problem}")
        if not yes and not confirm("Install them?" if changes else "Reinstall it?"):
            say("Nothing changed.")
            return 1
        try:
            reinstall(install, fresh, command, tuple({*install.scripts, *allowed}))
        except (FreezeError, OSError) as exc:
            message = f"{label} was not updated, the previous install is unchanged: {exc}"
            raise FreezeError(message) from exc
    say(f"{label}: installed. Restart the client to run the new versions.")
    return 0


def check(config: Config, cooldown: int) -> int:
    targets, status = [], 0
    for _, name, entry in servers(config.data):
        command = entry.get("command") if isinstance(entry, dict) else None
        if isinstance(command, str) and (install := find(command)):
            targets.append((one_line(name), command, install))
        elif isinstance(command, str) and (gone := lost(command)):
            say(f"{one_line(name)}: {gone} no longer exists")
            status = 1
    if not targets and not status:
        say(f"No server in {config.path} is frozen by mcp-freeze.")
    before = cutoff(cooldown)
    with tempfile.TemporaryDirectory(prefix="mcp-freeze-") as workdir:
        for label, command, install in targets:
            try:
                fresh = resolve(install, before, Path(tempfile.mkdtemp(dir=workdir)))
                locked = versions(install.kind, install.path)
                changes = diff(locked, versions(install.kind, fresh))
            except (FreezeError, OSError) as exc:
                say(f"{label}: cannot check: {exc}", error=True)
                status = 2
                continue
            broken = not install.complete or not os.path.exists(command)
            if broken:
                problem = "has no " + Path(command).name if install.complete else "did not finish"
                say(f"{label}: the install {problem}; mcp-freeze update reinstalls it")
            if changes:
                say(f"{label}: a fresh resolve gives {count(len(changes), 'change')}")
                for line in changes:
                    say(f"  {line}")
            elif not broken:
                say(f"{label}: up to date ({count(len(locked), 'package')})")
            if (changes or broken) and status == 0:
                status = 1
    return status


def restore(config: Config, name: str) -> int:
    label = one_line(name)
    entry = next((entry for _, server, entry in servers(config.data) if server == name), None)
    if entry is None:
        raise FreezeError(f"{config.path} has no server named {label}")
    install = frozen_install(entry)
    if not install:
        raise FreezeError(f"{label} is not frozen by mcp-freeze")
    args = entry.get("args", [])
    if not isinstance(args, list):
        raise FreezeError(f"the args of {label} are not a list")
    entry["command"], entry["args"] = install.launcher[0], [*install.launcher[1:], *args]
    backup = save(config, config.data)
    say(f"{label}: launched with {one_line(' '.join(install.launcher))} again.")
    say(f"Its install stays in {install.path}; apply uses it again for the same command.")
    say(f"Backup of the previous file: {backup}")
    return 0


def npm_package(value: str) -> str:
    if not re.fullmatch(NPM_NAME, value):
        raise argparse.ArgumentTypeError("must be an npm package name, such as better-sqlite3")
    return value


def days(value: str) -> int:
    if not (value.isascii() and value.isdigit()) or int(value) > 3650:
        raise argparse.ArgumentTypeError("must be a whole number of days from 0 to 3650")
    return int(value)


def interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt  # so that an install in progress is rolled back


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] not in (*COMMANDS, "-h", "--help", "--version"):
        argv = ["plan", *argv]
    parser = argparse.ArgumentParser(
        prog="mcp-freeze",
        description="Install MCP servers that a client launches with npx or uvx into folders "
        "with a lockfile, and point the client's config at them, so their dependencies stop "
        "changing on every start. Without a command, runs plan, which changes nothing.",
        epilog="Exit status: 0 when nothing is left to do, 1 when something is (servers to "
        "freeze, changes in check, a declined update, a server that failed), 2 on errors.",
    )
    parser.add_argument("--version", action="version", version=version("isumitjha-mcp-freeze"))
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    cooldown = argparse.ArgumentParser(add_help=False)
    cooldown.add_argument(
        "--cooldown",
        type=days,
        default=7,
        metavar="DAYS",
        help="only use versions published at least DAYS days ago (default: 7, 0 turns it off)",
    )
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument("config", help="the client's MCP config file (JSON)")
    directory = argparse.ArgumentParser(add_help=False)
    directory.add_argument(
        "--dir", required=True, type=Path, help="where to install the servers, one folder each"
    )
    directory.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="NAME",
        help="only this server, as named in the config (repeatable)",
    )
    scripts = argparse.ArgumentParser(add_help=False)
    scripts.add_argument(
        "--allow-scripts",
        action="append",
        default=[],
        type=npm_package,
        metavar="PACKAGE",
        help="run the install scripts of this npm package, such as a native addon (repeatable)",
    )
    parents = [target, directory]
    commands.add_parser("plan", parents=parents, help="show what apply would change")
    commands.add_parser("apply", parents=[*parents, cooldown, scripts], help="freeze the servers")
    updater = commands.add_parser(
        "update",
        parents=[target, cooldown, scripts],
        help="re-resolve one server and install the result",
    )
    updater.add_argument("name", help="the server's name in the config")
    updater.add_argument("--yes", action="store_true", help="install without asking")
    commands.add_parser(
        "check", parents=[target, cooldown], help="compare each lockfile with a fresh resolve"
    )
    restorer = commands.add_parser(
        "restore", parents=[target], help="launch one server with npx or uvx again"
    )
    restorer.add_argument("name", help="the server's name in the config")
    args = parser.parse_args(argv)
    # Closing the terminal or a plain kill should roll back like Ctrl-C does.
    previous = {
        number: signal.signal(number, interrupt) for number in (signal.SIGHUP, signal.SIGTERM)
    }
    try:
        config = load(args.config)
        if args.command == "plan":
            return plan(config, args.dir.resolve(), tuple(args.only))
        if args.command == "apply":
            only, allowed = tuple(args.only), tuple(args.allow_scripts)
            return apply(config, args.dir.resolve(), only, args.cooldown, allowed)
        if args.command == "update":
            return update(config, args.name, args.cooldown, args.yes, tuple(args.allow_scripts))
        if args.command == "restore":
            return restore(config, args.name)
        return check(config, args.cooldown)
    except (ConfigError, FreezeError, OSError) as exc:
        parser.exit(2, printable(f"mcp-freeze: {exc}\n"))
    except KeyboardInterrupt:
        parser.exit(130, "mcp-freeze: interrupted; an install in progress was rolled back\n")
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
