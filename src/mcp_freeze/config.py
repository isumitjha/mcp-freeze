"""Read an MCP client config, recognise servers launched with npx or uvx, and write it back."""

import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

# Most clients keep servers under "mcpServers"; VS Code's mcp.json uses "servers".
SECTIONS = ("mcpServers", "servers")

# Only names from the registries, optionally with a version. Git URLs, tarballs, local paths and
# aliases are left alone: a lockfile would not pin them to a published version.
NPM_NAME = r"(?:@[A-Za-z0-9][A-Za-z0-9._~-]*/)?[A-Za-z0-9][A-Za-z0-9._~-]*"
NPM_VERSION = r"[A-Za-z0-9^~<>=*][A-Za-z0-9._+~^<>=*|-]*"  # no leading "." as in "x@.."
NPM_SPEC = re.compile(rf"(?P<name>{NPM_NAME})(?:@(?P<version>{NPM_VERSION}))?")
# npm and uv read a spec that ends like an archive as a local file.
ARCHIVE = re.compile(r"\.(?:tgz|tar|tar\.gz|tar\.bz2|tar\.xz|zip|whl)$", re.IGNORECASE)
PY_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
PY_VERSION = r"[A-Za-z0-9.*+!_-]+"
PY_SPECIFIER = rf"(?:===|==|!=|~=|<=|>=|<|>){PY_VERSION}"
PY_REQUIREMENT = re.compile(
    rf"(?P<name>{PY_NAME})(?P<extras>\[{PY_NAME}(?:,{PY_NAME})*\])?"
    rf"(?:@(?P<version>{PY_VERSION})|(?P<specifiers>{PY_SPECIFIER}(?:,{PY_SPECIFIER})*))?"
)
PYTHON_VERSION = re.compile(r"3\.\d+(?:\.\d+)?")
COMMAND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


class ConfigError(Exception):
    pass


class DuplicateKey(ValueError):
    pass


@dataclass(frozen=True)
class Launcher:
    """A server launched with npx or uvx, split into what it installs and its own arguments."""

    kind: str  # "npm" or "uv"
    requirements: tuple[str, ...]  # npm: "name@version"; uv: PEP 508 requirements
    command: str | None  # the executable to run; None: the one npx would pick from the package
    python: str | None  # uvx --python
    prefix: tuple[str, ...]  # the launch command up to the server's own arguments
    args: tuple[str, ...]  # the server's own arguments, kept as they are


@dataclass(frozen=True)
class Config:
    path: Path  # the file itself, after symlinks
    raw: bytes
    data: dict[str, Any]


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = {}
    for key, value in pairs:
        if key in data:
            raise DuplicateKey(key)
        data[key] = value
    return data


def one_line(text: str) -> str:
    """`text` without control characters, newlines included, for names in messages."""
    return "".join(char for char in text if char.isprintable())


def load(path: str) -> Config:
    real = Path(os.path.realpath(path))
    try:
        if real.exists() and not real.is_file():
            raise ConfigError(f"{path} is not a regular file")
        raw = real.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} is not UTF-8") from exc
    except DuplicateKey as exc:
        # json.loads would keep only the last one, and writing the file back would drop the rest.
        raise ConfigError(f'{path} has the key "{one_line(str(exc))}" more than once') from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON (comments are not supported): {exc}") from exc
    except (ValueError, RecursionError) as exc:  # an integer of thousands of digits, deep nesting
        raise ConfigError(f"{path} cannot be read: {exc}") from exc
    if not isinstance(data, dict) or not any(isinstance(data.get(s), dict) for s in SECTIONS):
        raise ConfigError(f"{path} has no mcpServers or servers object")
    dump(data, raw)  # fail now, not after the installs, if it could not be written back
    return Config(real, raw, data)


def servers(data: dict[str, Any]) -> Iterator[tuple[str, str, Any]]:
    for section in SECTIONS:
        if isinstance(data.get(section), dict):
            for name, entry in data[section].items():
                yield section, name, entry


def options(program: str, args: list[str], known: set[str]) -> tuple[list[tuple[str, str]], int]:
    """The leading `--option value` pairs, and the index of the first other argument."""
    found, i = [], 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--" and program == "npx":
            return found, i + 1
        option, has_value, value = args[i].partition("=")
        i += 1
        if option in ("-y", "--yes") and program == "npx" and not has_value:
            continue
        if option not in known:
            # Only the name: a short option can carry its value, as in -pVALUE.
            shown = option if option.startswith("--") else option[:2]
            raise ValueError(f"{program} option {shown} is not supported")
        if not has_value:
            if i == len(args):
                raise ValueError(f"{program} {option} needs a value")
            value, i = args[i], i + 1
        found.append((option, value))
    return found, i


def parse_npx(command: str, args: list[str]) -> Launcher:
    found, i = options("npx", args, {"-p", "--package"})
    if len(found) > 1:
        raise ValueError("npx with more than one --package is not supported")
    if i == len(args):
        raise ValueError("npx has no package to run")
    package = found[0][1] if found else None
    spec = package if package is not None else args[i]
    match = NPM_SPEC.fullmatch(spec)
    # The spec is not repeated: a URL or path can carry a token or a home directory.
    if not match or ARCHIVE.search(spec):
        raise ValueError("the package is not a name from the npm registry")
    if package is not None and not COMMAND_NAME.fullmatch(args[i]):
        raise ValueError("the command after npx --package is not a plain name")
    return Launcher(
        kind="npm",
        requirements=(f"{match['name']}@{match['version'] or 'latest'}",),
        command=args[i] if package is not None else None,
        python=None,
        prefix=(command, *args[: i + 1]),
        args=tuple(args[i + 1 :]),
    )


def parse_uvx(command: str, args: list[str]) -> Launcher:
    found, i = options("uvx", args, {"--from", "--with", "--python", "-p"})
    sources = [value for option, value in found if option == "--from"]
    extra = [value for option, value in found if option == "--with"]
    pythons = [value for option, value in found if option in ("--python", "-p")]
    if len(sources) > 1 or len(pythons) > 1:
        raise ValueError("uvx with --from or --python given twice is not supported")
    if any("," in spec for spec in extra):
        raise ValueError("uvx --with with several packages in one value is not supported")
    if pythons and not PYTHON_VERSION.fullmatch(pythons[0]):
        raise ValueError("uvx --python is only supported with a version such as 3.12")
    if i == len(args):
        raise ValueError("uvx has no package to run")
    if sources and not COMMAND_NAME.fullmatch(args[i]):
        raise ValueError("the command after uvx --from is not a plain name")
    requirements, names = [], []
    for spec in [sources[0] if sources else args[i], *extra]:
        match = PY_REQUIREMENT.fullmatch(spec)
        if not match or ARCHIVE.search(match["name"]):
            raise ValueError("a package is not a name from PyPI")
        # uv's `name@version` is `name==version` in a requirement.
        pin = "" if match["version"] in (None, "latest") else f"=={match['version']}"
        requirements.append(
            f"{match['name']}{match['extras'] or ''}{pin}{match['specifiers'] or ''}"
        )
        names.append(match["name"])
    return Launcher(
        kind="uv",
        requirements=tuple(requirements),
        command=args[i] if sources else names[0],
        python=pythons[0] if pythons else None,
        prefix=(command, *args[: i + 1]),
        args=tuple(args[i + 1 :]),
    )


def parse(entry: Any) -> Launcher | str:
    """How a server entry is launched, or why mcp-freeze leaves the server alone."""
    if not isinstance(entry, dict) or not isinstance(entry.get("command"), str):
        return "no command: not a local server"
    command, args = entry["command"], entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return "args is not a list of strings"
    program = command.rpartition("/")[2]
    if program not in ("npx", "uvx"):
        return f"launched with {program or 'an empty command'}, not npx or uvx"
    # npx and uvx would install from what these say, mcp-freeze from the user's own settings:
    # another registry, or a package in cwd's node_modules, could mean another package.
    if "cwd" in entry:
        return f"it sets cwd, which can change what {program} installs"
    env = entry.get("env")
    prefix = "npm_config_" if program == "npx" else "uv_"
    if isinstance(env, dict) and (
        key := next((k for k in env if k.lower().startswith(prefix)), None)
    ):
        return f"its env sets {one_line(key)}, which can change what {program} installs"
    try:
        return parse_npx(command, args) if program == "npx" else parse_uvx(command, args)
    except ValueError as exc:
        return str(exc)


def dump(data: dict[str, Any], raw: bytes) -> bytes:
    """`data` as JSON, indented like the original file."""
    text = raw.decode("utf-8")
    lines = text.splitlines()
    indents = (line[: len(line) - len(line.lstrip(" \t"))] for line in lines[1:])
    indent = next((i for i in indents if i), "  ") if len(lines) > 1 else None
    try:
        # A number such as 1e400 reads as infinity, which JSON cannot hold.
        out = json.dumps(data, indent=indent, ensure_ascii=False, allow_nan=False)
        return (out + "\n" if text.endswith("\n") else out).encode("utf-8")
    except UnicodeEncodeError as exc:  # a lone surrogate written as \ud800 in the original
        raise ConfigError("the config has a string that cannot be written back as UTF-8") from exc
    except ValueError as exc:
        raise ConfigError("the config has a number too large to write back as JSON") from exc
    except RecursionError as exc:
        raise ConfigError("the config is nested too deeply to write back") from exc


def backup_folder() -> Path:
    # Not next to the config: a project's config sits in a repository, where a copy holding its
    # secrets could be committed.
    state = os.environ.get("XDG_STATE_HOME", "")
    base = Path(state) if os.path.isabs(state) else Path.home() / ".local" / "state"
    folder = base / "mcp-freeze" / "backups"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def backup(config: Config) -> Path:
    """A copy of the config as it was read, readable only by its owner."""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    name = "-".join(filter(None, [config.path.parent.name, config.path.name]))
    try:
        folder = backup_folder()
        for n in range(100):
            target = folder / f"{name}.{stamp}{f'-{n}' if n else ''}.bak"
            try:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as file:
                file.write(config.raw)
                file.flush()
                os.fsync(file.fileno())
            return target
    except OSError as exc:
        raise ConfigError(f"cannot back up {config.path}: {exc}") from exc
    raise ConfigError(f"cannot back up {config.path}: too many backups this second")


def save(config: Config, data: dict[str, Any]) -> Path:
    """Replace the config with `data` after backing it up; return the backup's path."""
    content = dump(data, config.raw)
    try:
        if config.path.read_bytes() != config.raw:
            raise ConfigError(
                f"{config.path} changed while mcp-freeze was running (is the client open?)"
            )
        saved = backup(config)
        mode = stat.S_IMODE(config.path.stat().st_mode)
        fd, temporary = tempfile.mkstemp(dir=config.path.parent, prefix=f".{config.path.name}.")
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, config.path)
        except BaseException:
            os.unlink(temporary)
            raise
    except OSError as exc:
        raise ConfigError(f"cannot write {config.path}: {exc.strerror or exc}") from exc
    return saved
