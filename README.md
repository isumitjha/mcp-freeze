# mcp-freeze

[![CI](https://github.com/isumitjha/mcp-freeze/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/mcp-freeze/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

MCP clients usually start local servers with `npx -y package@version` or `uvx package==version`. Pinning that version does not freeze the server: npx and uvx resolve the server's own dependencies again whenever they set up a new environment for it (on another machine, after their cache is cleared, or when `latest` or a range points to a new release), so the same pin can run different code from one week to the next. A [Cloud Security Alliance research note](https://labs.cloudsecurityalliance.org/research/csa-research-note-mcp-server-dependency-drift-20261115-csa-s/) from November 2026 followed one pinned server that ran with 15 different dependency sets in five weeks: "Pinning the top-level version narrows the gap but does not close it."

`mcp-freeze` installs each of those servers once, into a folder you choose, from a lockfile that pins every package, with install scripts off and a cooldown on new releases. Then it points the client's config at that install. From then on a server's dependencies change only when you run `mcp-freeze update` and accept the diff it shows.

## Install

Requires Python 3.13+ on macOS or Linux, npm 7+ for servers started with npx, and [uv](https://docs.astral.sh/uv/) for servers started with uvx.

```sh
uv tool install git+https://github.com/isumitjha/mcp-freeze
```

## Usage

Give it the client's config file and the folder for the installs. `plan` is the default command and changes nothing:

```console
$ mcp-freeze ~/.cursor/mcp.json --dir ~/mcp-servers
Would freeze into /home/me/mcp-servers:
  memory  npm  @modelcontextprotocol/server-memory@latest
  fetch   uv   mcp-server-fetch==2025.4.7
Left alone:
  postgres  launched with docker, not npx or uvx
```

`apply` does it:

```console
$ mcp-freeze apply ~/.cursor/mcp.json --dir ~/mcp-servers
Left alone:
  postgres  launched with docker, not npx or uvx
Using versions published before 2026-11-27T10:15:00Z.
memory: installing @modelcontextprotocol/server-memory@latest with npm
memory: 7 packages locked in /home/me/mcp-servers/memory/package-lock.json
fetch: installing mcp-server-fetch==2025.4.7 with uv
fetch: 33 packages locked in /home/me/mcp-servers/fetch/uv.lock
Froze 2 of 2 servers in /home/me/.cursor/mcp.json.
Backup of the previous file: /home/me/.local/state/mcp-freeze/backups/.cursor-mcp.json.20261204T101500.bak
```

Only `command` and `args` change. This entry:

```json
"memory": {
  "command": "npx",
  "args": ["-y", "@modelcontextprotocol/server-memory"],
  "env": {"MEMORY_FILE_PATH": "/home/me/memory.json"}
}
```

becomes:

```json
"memory": {
  "command": "/home/me/mcp-servers/memory/node_modules/.bin/mcp-server-memory",
  "args": [],
  "env": {"MEMORY_FILE_PATH": "/home/me/memory.json"}
}
```

`--only NAME` (for `plan` and `apply`, repeatable) limits both to the named servers; the others are neither listed nor changed. A name that is not in the config is an error, before anything is installed.

Restart the client to start the frozen servers. Running `apply` again changes nothing: servers that already run from an install made by `mcp-freeze` are listed as frozen. If you restore the config backup and run `apply` again, servers whose finished install is still in `DIR` are pointed back at it, with the same lockfile, instead of being resolved again.

`check` resolves each frozen server again, in a temporary folder, and compares the result with its lockfile. `update NAME` shows the same diff for one server and, once you confirm, installs it:

```console
$ mcp-freeze check ~/.cursor/mcp.json
memory: up to date (7 packages)
fetch: a fresh resolve gives 2 changes
  ~ idna 3.20 -> 3.21
  ~ uvicorn 0.54.0 -> 0.55.0
$ mcp-freeze update ~/.cursor/mcp.json fetch
fetch: 2 changes
  ~ idna 3.20 -> 3.21
  ~ uvicorn 0.54.0 -> 0.55.0
Install them? [y/N] y
fetch: installed. Restart the client to run the new versions.
```

`+` marks an added package, `-` a removed one and `~` a changed version. `update --yes` installs without asking. Both resolve the version the server was launched with, such as `latest` or `==2025.4.7`; to move a pinned server to a new release, edit the version in its `package.json` or `pyproject.toml` in the install folder, then run `update`.

`restore NAME` undoes freezing one server: it is launched with the command it had before again, followed by its current arguments, and its `env` and the rest of its entry stay as they are. The config is backed up first. The install folder stays, so a later `apply` points the server at it again without resolving anything.

```console
$ mcp-freeze restore ~/.cursor/mcp.json memory
memory: launched with npx -y @modelcontextprotocol/server-memory again.
Its install stays in /home/me/mcp-servers/memory; apply uses it again for the same command.
Backup of the previous file: /home/me/.local/state/mcp-freeze/backups/.cursor-mcp.json.20261205T091000.bak
```

Some npm packages, such as `better-sqlite3`, build or download a native binary in an install script, which does not run with scripts off. `--allow-scripts PACKAGE` (for `apply` and `update`, repeatable) runs the install scripts of that package after the locked install, with `npm rebuild`, and of no other package. It is recorded in the install, so `update` runs them again. For a server that is already frozen, `update NAME --allow-scripts PACKAGE` reinstalls it with the scripts.

`--cooldown DAYS` (for `apply`, `update` and `check`; default 7) only uses versions published at least that many days ago, which keeps a freshly published malicious release out until it has had time to be noticed and pulled. A server pinned to a newer version fails with npm's or uv's explanation; wait, or pass `--cooldown 0`.

| Exit code | Meaning |
| --------- | ------- |
| 0 | Nothing left to do: nothing to freeze (`plan`), every server was frozen (`apply`), installed or already up to date (`update`), every lockfile matches a fresh resolve (`check`), the server was restored (`restore`) |
| 1 | Something is left: servers to freeze (`plan`), a server could not be frozen (`apply`), the prompt was declined (`update`), changes or an unfinished or missing install (`check`) |
| 2 | Invalid options or config, an unknown or unfrozen server, a failed resolve or install in `update` or `check`, or an install folder that other users can change |
| 130 | Interrupted (Ctrl-C, the terminal closed, or SIGTERM); an install in progress was rolled back |

### Where clients keep their config

| Client | File |
| ------ | ---- |
| Claude Desktop | `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS |
| Claude Code | `.mcp.json` in a project; user-wide servers in `~/.claude.json` |
| Cursor | `~/.cursor/mcp.json`, or `.cursor/mcp.json` in a project |
| VS Code | `.vscode/mcp.json` in a workspace |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` |

Servers are read from the top-level `mcpServers` object, or `servers` as in VS Code. Close the client first: some clients save their config while they run, and `mcp-freeze` refuses to write over a file that changed after it read it.

## How it works

Each server gets its own folder, `DIR/NAME`:

- **npm.** A `package.json` lists the package with the version from the launch command. `npm install --package-lock-only --ignore-scripts --before=DATE` writes `package-lock.json`, then `npm ci --ignore-scripts` installs exactly that lockfile and checks every package against its integrity hash. The new command is the executable that npx would have run, in `node_modules/.bin`.
- **uv.** `uv venv` creates `.venv`, with uvx's `--python` if it had one. A `pyproject.toml` lists the package (`--from`, or the package uvx ran) and any `--with` packages, and limits Python to that interpreter's minor version, so the lock fits the Python that runs the server. `uv lock --no-build --exclude-newer DATE` writes `uv.lock`, and `uv sync --frozen --no-build` installs it. The new command is in `.venv/bin`.
- **`mcp-freeze.json`** marks the folder as made by `mcp-freeze`, records the command the server was launched with, without the server's own arguments, whether the install finished, and which packages' install scripts ran.

Starting a frozen server runs neither npm nor uv: nothing is resolved or downloaded at start. The cooldown is the same cutoff time for both tools, `DAYS` days before now. For npm it is passed as `--before`, which every npm version since 7 understands, so an older npm cannot skip it.

An install folder holds only those files, and `mcp-freeze` refuses to replace one that holds anything else. To keep a history of the lockfiles, make `DIR` itself a git repository whose `.gitignore` lists `node_modules/` and `.venv/`. Running `npm ci --ignore-scripts` or `uv sync --frozen --no-build` in an install folder reinstalls exactly its lockfile.

## Safety

- **Dry run by default.** `plan` only reads the config. `apply` writes it only after the installs succeed, and only the `command` and `args` of the servers it froze.
- **Backup first.** Before writing, `apply` saves the file as it was in `~/.local/state/mcp-freeze/backups/` (or `$XDG_STATE_HOME/mcp-freeze/backups/`), named after its folder and file with a timestamp. The folder and the backups are readable only by you, because a backup holds the same secrets as the config. They are not kept next to the config, where a project's config could carry them into git. The new file is written to a temporary file and renamed into place, with the config's permissions; a symlinked config is written at its target, so the link stays. If the file changed while `mcp-freeze` ran, nothing is written.
- **Unknown servers are untouched.** Anything not started with npx or uvx, an npx or uvx option it does not know, a package that is not a plain registry name (git URLs, tarballs, local paths, aliases), a server whose `env` configures npm (`npm_config_*`) or uv (`UV_*`) or that sets `cwd`, since those can make npx or uvx install from another registry or folder, a config key that cannot be a folder name, or two servers that would share a folder: each is listed with the reason and left as it is.
- **Secrets stay where they are.** `env` values are never printed, logged, copied into an install or passed to npm or uv; npm and uv run with your own environment and configuration. The server's arguments, which can hold a connection string, are never printed either, and neither is a package spec that was refused, since a URL can carry a token.
- **No install scripts, no builds.** `npm --ignore-scripts` and uv's `--no-build` mean no package code runs during the install, except the install scripts of npm packages you name with `--allow-scripts`.
- **Folders.** Each install goes into `DIR/NAME`, where NAME has only letters, digits, `.`, `_` and `-` and does not start with `.`, so it cannot point outside `DIR`. An existing `DIR/NAME` is only replaced if `mcp-freeze` made it for the same server launched the same way and it holds nothing but the install; a symlink, a folder without the marker, another server's install, an install of another launch command or a folder with other files in it is left alone. `DIR` must be yours and not writable by other users, and no folder above it may let another user rename it (sticky folders such as `/tmp` are fine), since they could otherwise swap in their own code.
- **Failures roll back.** A failed install is removed and its server keeps its old command. When `update` (or a repeated `apply`) replaces an install, the old one is moved aside first and put back if the new one fails or the run is interrupted with Ctrl-C, by closing the terminal or with SIGTERM. Only a kill that cannot be caught, such as `kill -9`, can leave the old install aside as `DIR/.NAME.old-*`; the marker then shows the new install as unfinished, `check` reports it and `update` reinstalls it after asking.
- **Fixed programs.** `npm` and `uv` are only run from absolute `PATH` entries, never from `.` or another relative entry, with an argument list instead of a shell, no stdin and a 10-minute timeout per command. Control characters are dropped from everything printed.

## Limits

- **Native addons.** Python packages published only as source cannot be installed without a build, so such a server fails to freeze, with uv's message, and keeps its old command. npm packages that build or download a binary in an install script need `--allow-scripts` (see above).
- **Platforms.** macOS and Linux. Windows configs that start npx through `cmd /c` are left alone.
- **One machine.** The config gets the absolute path of each install, so a config that is shared between machines, or committed in a project for others to use, only works where that path exists. Run `mcp-freeze` on each machine instead.
- **Python.** A uv install uses the interpreter it was created with. If that Python is uninstalled, delete the install's `.venv` and run `update`.
- **Config format.** Comments in JSON are not supported, and only the top-level server objects are read. The file is rewritten with its original indentation, but other formatting, such as an array kept on one line, is not preserved; the backup has the original.
- **What is frozen.** The lockfile pins what is installed, not what a server downloads or runs once it has started.
- **One folder per config.** Two configs can share an install in the same `--dir` only if they launch the server the same way; otherwise the second one's server is left alone. Use a `--dir` per config to avoid that.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

Tests run every command against stand-ins for `npm` and `uv` that record their arguments and fake just enough of their output, so they need no network. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
