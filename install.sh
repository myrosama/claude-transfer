#!/bin/sh
# claude-transfer installer: set this computer up from your private vault and reopen your last chat.
#
#   curl -fsSL https://raw.githubusercontent.com/myrosama/claude-transfer/main/install.sh | sh -s -- <you>/claude-vault
#
# It signs you in to GitHub if needed, installs Claude Code and the /transfer plugin if missing,
# clones your vault, puts every project back where it was (cloning each project's own repo),
# restores every chat, and offers to reopen the latest one.
set -eu
PLUGIN_REPO="${CLAUDE_TRANSFER_REPO:-myrosama/claude-transfer}"
DIR="${CLAUDE_TRANSFER_HOME:-$HOME/.claude-transfer}"

if [ "$(uname)" = "Darwin" ] && ! xcode-select -p >/dev/null 2>&1; then
  echo "Installing Apple's command line tools (git, python3)…"
  xcode-select --install 2>/dev/null || true
  echo "When that install finishes, run this command again."
  exit 1
fi
for tool in git python3 curl; do
  command -v "$tool" >/dev/null 2>&1 || { echo "Please install $tool first (e.g. sudo apt install $tool)."; exit 1; }
done

mkdir -p "$DIR"
# Download the tool at the latest commit (a fixed address, so GitHub's CDN never serves a stale copy).
REF=$(curl -fsSL "https://api.github.com/repos/$PLUGIN_REPO/commits/main" 2>/dev/null | sed -n 's/^  "sha": "\([0-9a-f]*\)".*/\1/p' | head -n 1)
[ -n "$REF" ] || REF=main
curl -fsSL "https://raw.githubusercontent.com/$PLUGIN_REPO/$REF/plugins/transfer/scripts/transfer.py" -o "$DIR/transfer.py.new"
mv "$DIR/transfer.py.new" "$DIR/transfer.py"

if [ -t 1 ] && [ -r /dev/tty ]; then
  exec python3 "$DIR/transfer.py" setup "$@" --plugin-repo "$PLUGIN_REPO" </dev/tty
else
  exec python3 "$DIR/transfer.py" setup "$@" --plugin-repo "$PLUGIN_REPO" --yes
fi
