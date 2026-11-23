#!/usr/bin/env bash
# One-command HERA setup for an Apple Silicon Mac. Run from inside the repo:  ./scripts/setup-mac.sh
# Safe to run twice. Never uses sudo, never installs Homebrew, never pipes curl to sh.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BREW="${HERA_SETUP_BREW:-/opt/homebrew/bin/brew}"
BREW_PY="${HERA_SETUP_BREW_PREFIX:-/opt/homebrew}/bin/python3"
case "${SHELL:-}" in */bash) RCFILE="$HOME/.bash_profile" ;; *) RCFILE="$HOME/.zshrc" ;; esac
MARK="# added by HERA setup"

CHECK_ONLY=0; DEV=0; REBUILD=0; ALIAS_MODE=ask

usage() {
  cat <<'USAGE'
Usage: ./scripts/setup-mac.sh [options]

Sets up HERA on an Apple Silicon Mac. Prints a check or a cross per step and,
for a cross, the exact command that fixes it.

  --check-only   only check the Mac (and run `hera doctor` if already set up); changes nothing
  --dev          also install the developer/test tools
  --rebuild      delete and rebuild .venv if it was made with the wrong Python
  --yes          add the `hera` shortcut to ~/.zshrc without asking
  --no           do not add the shortcut, do not ask
  --help         show this text
USAGE
}

for arg in "$@"; do
  case "$arg" in
    --check-only) CHECK_ONLY=1 ;;
    --dev) DEV=1 ;;
    --rebuild) REBUILD=1 ;;
    --yes) ALIAS_MODE=yes ;;
    --no) ALIAS_MODE=no ;;
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown option: $arg"; usage; exit 2 ;;
  esac
done

if [ -t 1 ]; then G=$'\033[32m'; R=$'\033[31m'; B=$'\033[1m'; N=$'\033[0m'; else G=""; R=""; B=""; N=""; fi
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$1"; }
fail() { printf '%s✗%s %s\n' "$R" "$N" "$1"; shift; for l in "$@"; do printf '  Fix: %s\n' "$l"; done; exit 1; }

# a) macOS on Apple Silicon, not under Rosetta
translated="$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)"
if [ "$translated" = "1" ]; then
  fail "Terminal is running under Rosetta (Intel mode), which would pick the wrong kind of Python." \
       "Quit Terminal, then in Finder open Applications > Utilities, select Terminal, press Cmd+I, untick 'Open using Rosetta', and open Terminal again"
fi
arch="$(uname -m 2>/dev/null || echo unknown)"
if [ "$arch" != "arm64" ]; then
  fail "This Mac is not Apple Silicon (it reports '$arch'). HERA's setup supports M1 and later only." \
       "Use an Apple Silicon Mac, or see docs/COMPATIBILITY.md"
fi
ok "Apple Silicon Mac, native Terminal"

# b) Xcode command line tools and git >= 2.28
if ! xcode-select -p >/dev/null 2>&1; then
  fail "Apple's command line developer tools are not installed." "xcode-select --install   (click Install in the window that opens, wait, then run this script again)"
fi
gitv="$(git --version 2>/dev/null | sed -n 's/^git version \([0-9]*\)\.\([0-9]*\).*/\1 \2/p')"
if [ -z "$gitv" ]; then
  fail "git is not available." "xcode-select --install"
fi
gmaj="${gitv% *}"; gmin="${gitv#* }"
if [ "$gmaj" -lt 2 ] || { [ "$gmaj" -eq 2 ] && [ "$gmin" -lt 28 ]; }; then
  fail "git is too old ($gmaj.$gmin; need 2.28 or newer)." "xcode-select --install"
fi
ok "Developer tools and git $gmaj.$gmin"

# c) a Python >= 3.11 built for arm64
py_info() { "$1" -c 'import platform,sys;print(sys.version_info[0],sys.version_info[1],platform.machine())' 2>/dev/null || true; }
PY=""; saw_old=""; saw_intel=""
for cand in python3.13 python3.12 python3.11 "$BREW_PY" python3; do
  p="$(command -v "$cand" 2>/dev/null || true)"; [ -n "$p" ] || continue
  info="$(py_info "$p")"; [ -n "$info" ] || continue
  set -- $info; maj="$1"; mnr="$2"; mach="$3"
  if [ "$maj" -lt 3 ] || { [ "$maj" -eq 3 ] && [ "$mnr" -lt 11 ]; }; then saw_old="$maj.$mnr"; continue; fi
  if [ "$mach" != "arm64" ]; then saw_intel="$p"; continue; fi
  PY="$p"; PYV="$maj.$mnr"; break
done
if [ -z "$PY" ]; then
  if [ -x "$BREW" ]; then
    fixcmd="$BREW install python@3.12"
  else
    fixcmd="download and run the Apple-Silicon (macOS 64-bit universal2) installer from https://www.python.org/downloads/macos/ then run this script again"
  fi
  why="No suitable Python found (need 3.11 or newer, built for Apple Silicon)."
  [ -n "$saw_old" ] && why="$why Found only Python $saw_old (too old; macOS's own Python is 3.9)."
  [ -n "$saw_intel" ] && why="$why Found an Intel-only Python at $saw_intel (wrong kind)."
  fail "$why" "$fixcmd"
fi
ok "Python $PYV ($PY)"

VENV="$REPO/.venv"
if [ "$CHECK_ONLY" = 1 ]; then
  if [ -x "$VENV/bin/hera" ]; then
    echo; "$VENV/bin/hera" doctor; exit $?
  fi
  echo "(check only: HERA is not installed yet, so no doctor report. Run without --check-only to install.)"
  exit 0
fi

# d) virtual environment and install
if [ -x "$VENV/bin/python" ]; then
  vinfo="$(py_info "$VENV/bin/python")"
  set -- ${vinfo:-0 0 unknown}
  if { [ "$1" -lt 3 ] || { [ "$1" -eq 3 ] && [ "$2" -lt 11 ]; }; } || [ "$3" != "arm64" ]; then
    if [ "$REBUILD" = 1 ]; then
      rm -rf "$VENV"; echo "  (rebuilding .venv)"
    else
      fail ".venv was made with the wrong Python ($1.$2, $3)." "$REPO/scripts/setup-mac.sh --rebuild"
    fi
  fi
elif [ -e "$VENV" ] && [ "$REBUILD" = 1 ]; then
  rm -rf "$VENV"
fi
if [ ! -x "$VENV/bin/python" ]; then
  "$PY" -m venv "$VENV" || fail "Could not create the .venv folder." "$PY -m venv $VENV"
fi
target="$REPO"; [ "$DEV" = 1 ] && target="$REPO[dev]"
echo "Installing HERA (this can take a few minutes)..."
PIPLOG="$(mktemp "${TMPDIR:-/tmp}/hera-pip.XXXXXX")"
if ! "$VENV/bin/python" -m pip install -q -e "$target" >/dev/null 2>"$PIPLOG"; then
  echo "  pip said:"; tail -n 10 "$PIPLOG" | sed 's/^/    /'
  fail "Installing HERA failed." "$VENV/bin/python -m pip install -e \"$target\""
fi
rm -f "$PIPLOG"
ok "HERA installed in $VENV"

# e) hera init (safe to repeat; skipped when the store already exists)
HHOME="${HERA_HOME:-$HOME/.hera}"
if [ -f "$HHOME/state.sqlite" ]; then
  ok "HERA home already set up ($HHOME)"
else
  "$VENV/bin/hera" init >/dev/null || fail "hera init failed." "$VENV/bin/hera init"
  ok "HERA home created ($HHOME)"
fi

# f) doctor
echo; echo "${B}hera doctor${N}"
set +e; "$VENV/bin/hera" doctor; rc=$?; set -e

# g) next steps and optional alias
echo
echo "+-------------------------------------------------------------+"
echo "| Next: run HERA with   $VENV/bin/hera <command>"
echo "|       for example     $VENV/bin/hera status"
echo "+-------------------------------------------------------------+"
line="alias hera=\"$VENV/bin/hera\"  $MARK"
if [ -f "$RCFILE" ] && grep -qF "$MARK" "$RCFILE"; then
  ok "shortcut 'hera' already in $RCFILE"
else
  want=0
  case "$ALIAS_MODE" in
    yes) want=1 ;;
    no) want=0 ;;
    ask) if [ -t 0 ]; then read -r -p "Add a 'hera' shortcut to $RCFILE so you can just type hera? [y/N] " ans || ans=""
           case "$ans" in y|Y|yes|YES) want=1 ;; esac
         fi ;;
  esac
  if [ "$want" = 1 ]; then
    if [ -s "$RCFILE" ] && [ -n "$(tail -c1 "$RCFILE")" ]; then printf '\n' >> "$RCFILE"; fi
    printf '%s\n' "$line" >> "$RCFILE"
    ok "shortcut added; open a new Terminal window and type: hera status"
  fi
fi
exit "$rc"
