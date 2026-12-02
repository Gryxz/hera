#!/usr/bin/env bash
# Long-pass loop: runs an AI coding agent one WORK-QUEUE item at a time (docs/dev-notes/AGENT-LOOP.md).
# Usage: scripts/agent-loop.sh codex|claude
# Env: MAX_ITERS (200), STALL_LIMIT (3), PUSH_EVERY (3 commits), HW (mac|wsl|both, optional)
set -uo pipefail

AGENT="${1:-}"
MAX_ITERS="${MAX_ITERS:-200}"
STALL_LIMIT="${STALL_LIMIT:-3}"
PUSH_EVERY="${PUSH_EVERY:-3}"
QUEUE="docs/dev-notes/WORK-QUEUE.md"
PROMPT="Follow docs/dev-notes/AGENT-LOOP.md exactly: do ONE item from docs/dev-notes/WORK-QUEUE.md, commit it, then stop. HW=${HW:-none}."

cd "$(git rev-parse --show-toplevel)" || exit 1
branch="$(git branch --show-current)"
if [ -z "$branch" ] || [ "$branch" = "main" ]; then
  echo "refusing to run on main or a detached HEAD; create a branch first (see AGENT-LOOP.md)" >&2; exit 2
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "working tree has uncommitted changes; commit or stash them first" >&2; exit 2
fi

run_agent() {
  case "$AGENT" in
    # Check flags with `codex exec --help` / `claude --help`; they change between versions.
    codex)  codex exec --full-auto "$PROMPT" ;;
    claude) claude -p "$PROMPT" --permission-mode acceptEdits \
              --allowedTools "Bash Read Edit Write Grep Glob" ;;
    *) echo "usage: scripts/agent-loop.sh codex|claude" >&2; exit 2 ;;
  esac
}

LOGDIR="${TMPDIR:-/tmp}/hera-agent-loop"
mkdir -p "$LOGDIR"
stall=0; since_push=0
for i in $(seq 1 "$MAX_ITERS"); do
  before="$(git rev-parse HEAD)"
  log="$LOGDIR/iter-$(date +%Y%m%d-%H%M%S)-$i.log"
  echo "== iteration $i on $branch ($(date '+%H:%M')), log: $log"
  run_agent >"$log" 2>&1 || echo "   agent exited non-zero (see log)"
  after="$(git rev-parse HEAD)"

  if [ "$before" = "$after" ]; then
    stall=$((stall + 1)); echo "   no new commit ($stall/$STALL_LIMIT)"
    [ "$stall" -ge "$STALL_LIMIT" ] && { echo "stalled; stopping"; break; }
  else
    stall=0; since_push=$((since_push + $(git rev-list --count "$before..$after")))
    git log --oneline "$before..$after" | sed 's/^/   /'
  fi
  if [ "$since_push" -ge "$PUSH_EVERY" ]; then
    git push -q -u origin "$branch" && since_push=0 && echo "   pushed $branch"
  fi
  if tail -n 3 "$QUEUE" | grep -qE '^(ALL-DONE|BLOCKED)'; then
    echo "queue says: $(tail -n 3 "$QUEUE" | grep -E '^(ALL-DONE|BLOCKED)')"; break
  fi
done
git push -q -u origin "$branch" 2>/dev/null && echo "final push of $branch done"
