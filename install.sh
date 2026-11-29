#!/bin/sh
# Installs the `agent-bridge` command and links this folder as a skill for
# every agent whose skills directory already exists. Safe to run again.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
chmod +x "$here/scripts/bridge.py"

mkdir -p "$HOME/.local/bin"
ln -sfn "$here/scripts/bridge.py" "$HOME/.local/bin/agent-bridge"
echo "command: $HOME/.local/bin/agent-bridge"

for d in .claude/skills .codex/skills .agents/skills .cursor/skills .gemini/skills .qwen/skills; do
  [ -d "$HOME/$d" ] || continue
  target="$HOME/$d/agent-bridge"
  if [ "$target" -ef "$here" ]; then
    echo "skill:   $target (already this folder)"
  elif [ -e "$target" ] && [ ! -L "$target" ]; then
    echo "skill:   $target exists and is not a link, left alone"
  else
    ln -sfn "$here" "$target"
    echo "skill:   $target"
  fi
done

case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) echo "note: add $HOME/.local/bin to your PATH" ;;
esac
