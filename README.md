# claude-transfer

**One command, `/transfer`, and your Claude Code project continues on any computer as if it never moved:**
same chats, same memory, same files (down to `.env`), same place, same Claude setup.

## Use it

**On the computer you're working on**, inside Claude Code:

```
/transfer
```

The first time, it creates your private vault repo on GitHub, signing you in if needed. After that, every `/transfer`:
- backs up this project's chats, memory and files
- brings in whatever your other computers synced

**On any other computer**, one line in a terminal:

```
curl -fsSL https://raw.githubusercontent.com/myrosama/claude-transfer/main/install.sh | sh -s -- myrosama/claude-vault
```

That line:
1. signs you in to GitHub
2. installs Claude Code, the `/transfer` plugin and your other plugins if missing
3. restores your global Claude setup
4. asks which projects you want
5. puts each one back where it was, **identical file for file**
6. restores every chat
7. offers to reopen the latest one

To set up just one project, add `--only <part of its name>`. Your vault's README on GitHub lists every project with its own ready-made command.

**Then keep going.** Run `/transfer` before you switch computers. It merges both ways, so every computer ends up identical.

| | |
|---|---|
| `/transfer` | sync this project, both ways |
| `/transfer everything` | sync this project 1:1 from now on, including caches, `node_modules` and build folders, on every computer |
| `/transfer status` | what's here versus what's in the vault |
| `/transfer config auto-sync on` | pull when a session starts, sync when it ends |

## Two repos, never mixed

```
  your project repo (can be public, open source)       your vault repo (PRIVATE)
  ───────────────────────────────────────────────      ──────────────────────────────────────
  github.com/you/my-app                                github.com/you/claude-vault
    code only; claude-transfer never commits,            README.md          index: projects, dates,
    pushes or adds files here                                               restore command for each
                                                         projects/my-app-1a2b3c/
                                                           sessions/*.jsonl   every chat
                                                           memory/            Claude's memory
                                                           files/             .env, uncommitted changes,
                                                                              unpushed commits, everything
                                                                              that isn't in git
                                                           HANDOFF.md         where the work stands
                                                         user/              your global Claude setup
```

**The vault refuses to sync to a public repo**, because it contains your keys.

## What carries over

| | |
|---|---|
| **Chats** | every conversation, subagent runs, tool results; `/resume` lists them all on every computer |
| **Memory and history** | Claude's per-project memory and your up-arrow prompt history |
| **Project files** | identical file for file: names, contents, executable bits, timestamps, symlinks, empty folders. Big files are split into parts. |
| … git projects | the code comes from your project's own repo at the same branch and commit. The vault adds uncommitted changes, unpushed commits, and every file git doesn't track, **including git-ignored ones like `.env`**, local configs and build output. Nothing is pushed to your project's repo. |
| … plain folders | the whole folder |
| **Left out by default** | rebuildable dependency and cache folders (`node_modules`, `.venv`, `__pycache__`, Xcode `DerivedData`, …) and `.DS_Store`. `/transfer everything` includes them too, 1:1. |
| **Secrets** | synced as they are: `.env` files, keys in chats, MCP server keys |
| **Project settings** | local MCP servers, allowed tools, `.claude/settings.local.json`, `CLAUDE.local.md` |
| **Global Claude setup** | `~/.claude/CLAUDE.md`, `settings.json`, keybindings, agents, commands, skills, output styles, hook/statusline scripts, user-level MCP servers, and your installed plugins (reinstalled automatically) |
| **Handoff note** | `/transfer` has Claude write where things stand; a fresh session on the other computer is shown it |

## Nothing is lost

- **Chats merge by message, not by file date.** A chat continued on one computer: the longer version wins everywhere.
- **A chat continued on both computers:** you keep yours, and the other one is added next to it as "*title (from laptop-2)*". Both appear in `/resume`.
- **New chats** started on any computer show up everywhere.
- **Files, first restore on a computer:** the folder is made identical to the vault's copy. Whatever was there before is kept in `~/.claude-transfer/backups/`, and for git projects also in a `git stash` and a `claude-transfer-backup-*` branch. Use `--keep-local` to skip this.
- **Files, after the first restore:** incoming files are applied only when that loses nothing: the folder is unchanged since this computer last synced, or it's a clean git checkout that's behind. If both sides changed, this computer's files are kept and the other version is saved in the vault under `conflicts/`.
- **Global settings** (`settings.json` and other JSON settings) merge key by key, so a computer's own settings, plugins and hooks are never dropped. A setting changed on two computers goes to the newer edit. On a computer's first sync, the global `CLAUDE.md` keeps the lines of both.
- **Anything replaced** is copied to `~/.claude-transfer/backups/` first.

## How it stays faithful

- Claude Code stores chats under `~/.claude/projects/<encoded path>`. The encoding (and the hash for long paths) matches Claude Code 2.1.x and was checked against its own code.
- Every machine-specific path in a chat or setting (project folder, home folder, Claude folder) is stored in the vault as a placeholder. On each computer it becomes that computer's real path. A chat synced from two laptops therefore produces identical lines, and git keeps only what changed.
- Claude's thinking blocks are signed, and editing a single character makes the API reject the conversation. They are copied byte for byte.
- A 53 MB chat with 87 screenshots synced in about 11 s, and an unchanged re-sync commits nothing.

## Terminal commands

The plugin runs these for you. Without the plugin, use `python3 ~/.claude-transfer/transfer.py <command>`:

| Command | What it does |
|---|---|
| `sync [--files everything\|default]` | merge this project both ways and push (what `/transfer` runs) |
| `pull` | bring in the vault's chats and files without pushing |
| `setup <owner/vault> [--only NAMES]` | set up a computer (what the one-liner runs) |
| `list` | the projects in your vault |
| `status` | chats and files here versus in the vault |
| `init --create claude-vault` / `init <owner/repo>` | first-time vault |
| `login` | GitHub sign-in in the browser (downloads the GitHub CLI if missing) |
| `config auto-sync on\|off` | sync automatically at session start and end |
| `config secrets allow\|ask\|redact` | `allow` is the default; `ask` stops when keys are found; `redact` masks keys in chats |
| `config files everything\|default` | file rule for projects you sync for the first time |
| `config skip-dirs a,b\|none` | which folders to leave out |

Setup options:
- `--root ~/Code`: put projects there instead of their original locations
- `--keep-local`: never replace files already here
- `--no-files`: chats only
- `--no-global`: skip your global Claude setup

## Install only the plugin

```
/plugin marketplace add myrosama/claude-transfer
/plugin install transfer@claude-transfer
```

## Limits

- Tested on macOS and Linux: the test suite passes on both, and a real chat was restored from a Mac onto a Linux laptop. Native Windows isn't supported yet; use WSL.
- Your global setup is shared as-is. A hook or status line script that only works on one operating system will be there on the other too.
- Claude Code's internal file format can change between versions. Newer Claude Code reads older chats.
- GitHub limits a single push to 2 GB, and huge 1:1 projects make the vault grow. Each sync stores only changed files.
- GitHub passwords and Claude logins are never copied. Sign in on each computer.

## Tests

```
python3 -m unittest discover -s tests -v
```

The tests simulate two computers, each with its own home folder and username. The vault and the project's own repo are local git repos.

They cover:
- 1:1 files, including `.env`, symlinks, empty folders, executable bits and a big file split into parts
- `/transfer everything`
- first restore over an existing folder, with backups
- the project repo staying untouched
- two-way sync
- a chat continued on both computers
- new-computer chats
- plain-folder conflicts
- secrets synced and the optional policies
- global setup sync
- project selection
- the startup hook
