# claude-transfer

**One command, `/transfer`, and your Claude Code project continues on any computer as if it never moved:**
same chats, same memory, same files, same place.

## Use it

**On the computer you're working on**, inside Claude Code:

```
/transfer
```

The first time, it creates your private vault repo on GitHub, signing you in if needed. After that, every `/transfer`:
- backs up this project's chats, memory and working files
- brings in whatever your other computers synced

**On any other computer**, one line in a terminal:

```
curl -fsSL https://raw.githubusercontent.com/myrosama/claude-transfer/main/install.sh | sh -s -- myrosama/claude-vault
```

That line:
1. signs you in to GitHub
2. installs Claude Code and the `/transfer` plugin if they're missing
3. puts every project back where it was (cloning each project's own repo, with your uncommitted and unpushed work on top)
4. restores every chat
5. offers to reopen the latest one

**Then keep going.** Run `/transfer` before you switch computers. It merges both ways, so every computer ends up identical. Or let it run by itself:

```
/transfer config auto-sync on      # pull when a session starts, sync when it ends
```

## Two repos, never mixed

```
  your project repo (can be public, open source)       your vault repo (PRIVATE)
  ───────────────────────────────────────────────      ──────────────────────────────────────
  github.com/you/my-app                                github.com/you/claude-vault
    code only; claude-transfer never commits,            projects/my-app-1a2b3c/
    pushes or adds files here                              sessions/*.jsonl   every chat
                                                           memory/            Claude's memory
                                                           files/             uncommitted changes,
                                                                              new files, unpushed commits
                                                           HANDOFF.md         where the work stands
                                                         projects/notes-4d5e6f/ …
```

One vault holds all your projects. The vault refuses to sync if the repo is public.

## What carries over

| | |
|---|---|
| Chats | every conversation, subagent runs, tool results; `/resume` lists them all on every computer |
| Memory | Claude's per-project auto-memory |
| Prompt history | up-arrow history for the project |
| Settings | local MCP servers (secrets stripped unless you allow them), allowed tools, `.claude/settings.local.json`, `CLAUDE.local.md` |
| Files, git projects | branch, commit, uncommitted changes, new untracked files, unpushed commits. The code itself comes from the project's own remote. |
| Files, plain folders | the whole folder, without `node_modules`, virtualenvs or build output |
| Handoff note | `/transfer` has Claude write where things stand; a fresh session on the other computer is shown it |

## Chats are never lost

Chats merge by message, not by file date:

- **Continued on one computer**: the longer version wins everywhere.
- **A chat that ran `/transfer`** and the restored chats sit side by side in `/resume`. This includes a new chat on a new computer.
- **Continued on both computers**: you keep your version, and the other one is added as a separate chat, "*title (from laptop-2)*". Both appear in `/resume`, and the next sync on each side makes all computers the same.
- **A chat synced from inside itself** (the chat running `/transfer`): the in-flight tool call is closed cleanly in the copy, so it resumes without errors.
- **Anything replaced** is first copied to `~/.claude-transfer/backups/`.

File changes follow the same rule. Incoming files are applied only when that loses nothing: the folder is missing, it is unchanged since this computer last synced, or it is a clean git checkout that is behind. If both sides changed, yours are kept and theirs are saved in the vault under `conflicts/`.

## How it stays faithful

- Claude Code stores chats under `~/.claude/projects/<encoded path>`. The encoding (and the hash for long paths) matches Claude Code 2.1.x and was checked against its own code.
- Every machine-specific path in a chat (project folder, home folder, Claude folder) is stored in the vault as a placeholder. On each computer it becomes that computer's real path. A chat synced from two laptops therefore produces identical lines, and git keeps only what changed.
- Claude's thinking blocks are signed, and editing a single character makes the API reject the conversation. They are copied byte for byte.
- Big chats are split into parts under GitHub's file limit. A 53 MB chat with 87 screenshots synced in about 11 s, and an unchanged re-sync commits nothing.

## Terminal commands

The plugin runs these for you. Without the plugin, use `python3 ~/.claude-transfer/transfer.py <command>`:

| Command | What it does |
|---|---|
| `sync` | merge this project both ways and push (what `/transfer` runs) |
| `pull` | bring in the vault's chats and files without pushing |
| `setup <owner/vault>` | set up a computer: every project, chat and the plugin (what the one-liner runs) |
| `status` | chats and files here versus in the vault |
| `init --create claude-vault` / `init <owner/repo>` | first-time vault |
| `login` | GitHub sign-in in the browser (downloads the GitHub CLI if missing) |
| `config auto-sync on\|off`, `config secrets ask\|redact\|allow` | preferences |

Setup options:
- `--root ~/Code`: put projects there instead of their original locations
- `--only <name>`: set up one project only
- `--no-files`: chats and memory only

## Secrets

Chats contain whatever passed through them. Before anything is pushed, `/transfer` scans for API keys, tokens and private keys. The first time it finds one, it asks you to choose once:
- `redact`: mask them in chats. Recommended.
- `allow`: sync them as-is, since the vault is private.

GitHub passwords and Claude logins are never copied. Sign in on each computer.

## Install only the plugin

```
/plugin marketplace add myrosama/claude-transfer
/plugin install transfer@claude-transfer
```

## Limits

- Built and tested on macOS. Linux should work. On Windows, use WSL.
- Claude Code's internal file format can change between versions. Newer Claude Code reads older chats.
- Files over 45 MB in plain folders are skipped. Keep big assets in git LFS or elsewhere.

## Tests

```
python3 -m unittest discover -s tests -v
```

The tests simulate two computers, each with its own home folder and username. The vault and the project's own repo are local git repos.

They cover:
- the project repo staying untouched
- a full new-computer setup
- two-way sync
- a chat continued on both computers
- new-computer chats
- plain-folder conflicts
- the secret policy
- the startup hook
