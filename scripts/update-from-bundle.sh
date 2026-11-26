#!/usr/bin/env bash
# Update HERA from a new git bundle file:  ./scripts/update-from-bundle.sh ~/Downloads/hera-full.bundle
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -t 1 ]; then G=$'\033[32m'; R=$'\033[31m'; N=$'\033[0m'; else G=""; R=""; N=""; fi
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$1"; }
fail() { printf '%s✗%s %s\n' "$R" "$N" "$1"; shift; for l in "$@"; do printf '  Fix: %s\n' "$l"; done; exit 1; }

case "${1:-}" in
  ""|--help|-h) echo "Usage: ./scripts/update-from-bundle.sh <path-to-bundle-file>"; [ -n "${1:-}" ] && exit 0; exit 2 ;;
esac
B="$1"
# Check and resolve the path before moving into the repo, so a relative path works.
[ -f "$B" ] || fail "Bundle file not found: $B" "ls ~/Downloads/*.bundle   (then run this script again with the right name)"
B="$(cd "$(dirname "$B")" && pwd)/$(basename "$B")"
cd "$REPO"

if ! git bundle verify "$B" >/dev/null 2>&1; then
  fail "The bundle file is damaged or not for this project." "download the bundle again, then run: ./scripts/update-from-bundle.sh \"$B\""
fi
ok "Bundle file is valid"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  fail "You have unsaved changes in the HERA folder; the update would clash with them." "git status   (shows which files; ask the developer before discarding anything)"
fi
ok "No local changes in the way"

if ! out="$(git pull --ff-only "$B" integration 2>&1)"; then
  echo "  git said:"; printf '%s\n' "$out" | sed 's/^/    /'
  fail "The update could not be applied." "git status   (then send this whole screen to the developer)"
fi
ok "Code updated to $(git rev-parse --short HEAD)"

[ -x .venv/bin/python ] || fail "No .venv found." "./scripts/setup-mac.sh (Mac) or ./scripts/setup-linux.sh (Linux)"
echo "Reinstalling HERA (this can take a few minutes)..."
if ! out="$(.venv/bin/python -m pip install -q -e . 2>&1)"; then
  echo "  pip said:"; printf '%s\n' "$out" | tail -n 10 | sed 's/^/    /'
  fail "Reinstalling HERA failed." ".venv/bin/python -m pip install -e ."
fi
ok "HERA reinstalled"

echo; .venv/bin/hera doctor
