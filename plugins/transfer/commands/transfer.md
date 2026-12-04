---
description: Sync this project's Claude chats, memory and files with your private vault, to back up here and continue on any computer
argument-hint: "[everything | status | pull | config auto-sync on]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/transfer.py:*)
---

Arguments: "$ARGUMENTS"

## With the argument `everything`

Do the sync below, adding `--files everything` right after `sync`. From then on, this project's files sync 1:1 on every computer: caches, `node_modules`, build folders, everything. `/transfer default-files` switches back: add `--files default` instead.

## With other arguments

Run this from the project root, exactly as written:

python3 ${CLAUDE_PLUGIN_ROOT}/scripts/transfer.py $ARGUMENTS

Then summarize the output in a few lines.

## Without arguments: sync

1. Write a handoff note from this conversation, then run the sync from the project root (the folder Claude was started in) with the note on stdin, exactly in this form:

   python3 ${CLAUDE_PLUGIN_ROOT}/scripts/transfer.py sync --handoff - <<'HANDOFF'
   (handoff note)
   HANDOFF

   Keep the handoff note under 40 lines, using these sections:
   - **Goal**
   - **State**: what is done and what is in progress, with files and branches
   - **Next steps**
   - **Decisions and gotchas**
   - **Run / test**

2. Report from the output in six lines or fewer:
   - chats sent and received
   - files
   - any notes
   - the one-liner for setting up other computers

   If a chat was kept as a separate copy because it was continued on two computers, say so: both versions show up in /resume.

## Exit codes

- **7, no vault yet** (first time only): ask the user which they want:
  - (a) create a new private GitHub repo named `claude-vault` (recommended): run `transfer.py init --create claude-vault`
  - (b) use an existing empty private repo: ask for its owner/name, then run `transfer.py init <owner/name>`

  Then run the sync again.

- **8, GitHub sign-in needed**: run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/transfer.py login` as a background command. It installs the GitHub CLI if needed.
  1. Read its output for the one-time code.
  2. Show the user that code and https://github.com/login/device, and ask them to approve it in their browser.
  3. When the command finishes, run the sync again.

- **4, possible secrets** (only when the user set `config secrets ask`): show the findings and ask whether to:
  - sync them as they are: `transfer.py config secrets allow` (the default)
  - mask them in chats: `transfer.py config secrets redact`

  Then run the sync again. Never choose for the user.

- **5, public vault**: stop. Explain that the vault holds full chat history, so it must be a private repo.
