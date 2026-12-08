# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `restore NAME` launches a frozen server with its original npx or uvx command again, keeps its current arguments and `env`, and backs up the config first. The install folder stays, so `apply` can reuse it.
- `--allow-scripts PACKAGE` (repeatable) for `apply` and `update` runs the install scripts of the named npm packages, such as native addons, after the locked install and only for packages in the lockfile. The names are recorded in the install, and `update` runs them again.
- `--only NAME` (repeatable) limits `plan` and `apply` to the named servers. An unknown name is an error before anything is installed.

## [0.1.0]

### Added

- `plan` (the default) lists the servers in an MCP client config that are launched with `npx` or `uvx` and would be frozen, those already frozen, and those left alone with the reason. It changes nothing.
- `apply` installs each of them into `DIR/NAME` from a new lockfile: `package-lock.json` installed with `npm ci --ignore-scripts`, or a uv project with `uv.lock` installed with `uv sync --frozen --no-build`. It then points the server's `command` at the installed executable, keeps its arguments, `env` and every other key, and first saves a timestamped backup of the config in a private folder under `~/.local/state/mcp-freeze/`. A finished install of the same launch command is reused rather than resolved again.
- `update NAME` resolves one frozen server again, prints the added, removed and changed package versions, and installs them after a y/N prompt (`--yes` skips it). A failed install keeps the previous one.
- `check` compares every frozen server's lockfile with a fresh resolve and exits 1 on changes, an unfinished install or a missing one.
- `--cooldown DAYS` (default 7) only uses versions published at least that many days ago, through npm's `--before` and uv's `--exclude-newer`.
- Never prints, logs or copies `env` values or server arguments. Only understood launch commands with plain registry package names are changed, and not when the server's `env` configures npm or uv or it sets `cwd`. Install folder names cannot leave `DIR`, which must not be changeable by other users; existing folders are only replaced if `mcp-freeze` made them for the same launch command and they hold nothing else. Interrupted installs roll back. The config is checked to round-trip before anything is installed, written atomically, and refused if it changed meanwhile.
