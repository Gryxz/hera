#!/usr/bin/env bash
# One-command HERA setup for an Apple Silicon Mac. Run from inside the repo:  ./scripts/setup-mac.sh
# Safe to run twice. Never uses sudo, never installs Homebrew, never pipes anything to a shell.
# If Apple's command line tools or Python 3.11+ are missing it shows the exact command and asks once
# (default: no) before running it. It installs nothing else, ever:
#   - Xcode command line tools: `xcode-select --install` (Apple's own dialog does the install)
#   - Python 3.12: `brew install python@3.12` only when Homebrew is already there; otherwise it
#     opens the python.org download page. It never downloads or runs an installer itself.
# If Rust (cargo) is already installed, it also builds HERA's two optional native binaries from rust/
# (cargo fetches the crates pinned in rust/Cargo.lock). It never installs Rust, and a failed build
# does not fail setup: HERA then uses its Python transport.
# Why no pinned python.org .pkg download: the exact .pkg URL is confirmed (python.org release page
# for 3.12.10: https://www.python.org/ftp/python/3.12.10/python-3.12.10-macos11.pkg) but the Python
# Software Foundation's Developer ID Team ID could NOT be confirmed from python.org or Apple docs,
# and a download is not opened without a pinned signer check. So only the download page is opened.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Homebrew is only used if it is already there: on PATH, or at its standard Apple Silicon place.
# No environment variable can choose which program runs the install. An Intel Homebrew under /usr/local
# (common on a Mac moved over from an Intel one) is ignored: it cannot install an Apple Silicon Python.
BREW="$(command -v brew 2>/dev/null || true)"
case "$BREW" in ""|/usr/local/*) BREW=/opt/homebrew/bin/brew ;; esac
BREW_PY="${HERA_SETUP_BREW_PREFIX:-/opt/homebrew}/bin/python3"
case "${SHELL:-}" in */bash) RCFILE="$HOME/.bash_profile" ;; *) RCFILE="$HOME/.zshrc" ;; esac
MARK="# added by HERA setup"
PY_ORG_PAGE="https://www.python.org/downloads/macos/"

CHECK_ONLY=0; NO_INSTALL=0; REBUILD=0; YES=0; ALIAS_MODE=ask
INSTALL_CMD=()

usage() {
  cat <<'USAGE'
Usage: ./scripts/setup-mac.sh [options]

Sets up HERA on an Apple Silicon Mac. Prints a check or a cross per step and,
for a cross, the exact command that fixes it.

  --check-only   dry run: check the Mac, show what is missing and the exact install command;
                 changes nothing (and runs `hera doctor` if already set up)
  --no-install   never install Xcode tools or Python; print the fix instead
                 (HERA itself is still installed into .venv; use --check-only to change nothing)
  --dev          accepted for older notes; the test tools (pytest) are now always installed
  --rebuild      delete and rebuild .venv if it was made with the wrong Python
  --yes          yes to installing what is missing and to the `hera` shortcut in ~/.zshrc
  --no           do not add the shortcut, do not ask
  --help         show this text
USAGE
}

for arg in "$@"; do
  case "$arg" in
    --check-only) CHECK_ONLY=1 ;;
    --no-install) NO_INSTALL=1 ;;
    --dev) ;;  # pytest is always installed now
    --rebuild) REBUILD=1 ;;
    --yes) YES=1; ALIAS_MODE=yes ;;
    --no) ALIAS_MODE=no ;;
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown option: $arg"; usage; exit 2 ;;
  esac
done

if [ -t 1 ]; then G=$'\033[32m'; R=$'\033[31m'; B=$'\033[1m'; N=$'\033[0m'; else G=""; R=""; B=""; N=""; fi
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$1"; }
fail() { printf '%s✗%s %s\n' "$R" "$N" "$1"; shift; for l in "$@"; do printf '  Fix: %s\n' "$l"; done; exit 1; }
is_yes() { case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in y|yes) return 0 ;; esac; return 1; }  # one rule for every prompt

# Show the exact command (INSTALL_CMD is both printed and run, so shown == run), then ask once.
# Returns 0 only for a clear yes. Default is no; with no terminal and no --yes nothing is installed.
offer_install() {  # $1 = what is missing; the command is in INSTALL_CMD
  local ans=""
  echo "Missing: $1"
  echo "Setup would run (after asking you once):"
  printf '    %s\n' "${INSTALL_CMD[*]}"
  if [ "$CHECK_ONLY" = 1 ]; then echo "(check only: nothing was installed or changed)"; return 1; fi
  if [ "$NO_INSTALL" = 1 ]; then echo "(not installing: --no-install)"; return 1; fi
  if [ "$YES" = 1 ]; then return 0; fi
  if [ -t 0 ]; then
    read -r -p "Install this now? [y/N] " ans || ans=""
    if is_yes "$ans"; then return 0; fi
    return 1
  fi
  echo "(no terminal to ask in, so nothing is installed; add --yes to agree in advance)"
  return 1
}

# a0) a folder path that is safe to write into a shell startup file (no quotes, $, backticks, ...)
case "$REPO" in
  *[!A-Za-z0-9._/\ -]*)
    fail "The HERA folder's path has characters setup does not handle safely: $(printf '%q' "$REPO")" \
         "move or rename the folder so its path uses only letters, digits, spaces and . _ - /  (for example ~/hera), then run this script again" ;;
esac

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
  INSTALL_CMD=(xcode-select --install)
  if offer_install "Apple's command line developer tools"; then
    "${INSTALL_CMD[@]}" || fail "This command failed: ${INSTALL_CMD[*]}" "xcode-select --install"
    echo "A window from Apple should now be open. Click Install in it, wait until it finishes,"
    echo "then run this script again."
    exit 1
  fi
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
find_python() {
  PY=""; PYV=""; saw_old=""; saw_intel=""
  local cand p info maj mnr mach
  # Homebrew's own interpreters are tried by full path too: a fresh Terminal often has no
  # /opt/homebrew/bin on PATH yet, and `command -v python3.12` would then miss a Python that is there.
  local BPFX="${HERA_SETUP_BREW_PREFIX:-/opt/homebrew}"
  for cand in python3.13 python3.12 python3.11 "$BPFX/bin/python3.13" "$BPFX/bin/python3.12" "$BPFX/bin/python3.11" "$BREW_PY" python3; do
    p="$(command -v "$cand" 2>/dev/null || true)"; [ -n "$p" ] || continue
    info="$(py_info "$p")"; [ -n "$info" ] || continue
    set -- $info; maj="$1"; mnr="$2"; mach="$3"
    if [ "$maj" -lt 3 ] || { [ "$maj" -eq 3 ] && [ "$mnr" -lt 11 ]; }; then saw_old="$maj.$mnr"; continue; fi
    if [ "$mach" != "arm64" ]; then saw_intel="$p"; continue; fi
    PY="$p"; PYV="$maj.$mnr"; break
  done
}
find_python
if [ -z "$PY" ]; then
  if [ -x "$BREW" ]; then
    INSTALL_CMD=("$BREW" install python@3.12)
    fixcmd="${INSTALL_CMD[*]}"
  else
    INSTALL_CMD=(open "$PY_ORG_PAGE")
    fixcmd="download and run the Apple-Silicon (macOS 64-bit universal2) installer from $PY_ORG_PAGE then run this script again"
  fi
  why="No suitable Python found (need 3.11 or newer, built for Apple Silicon)."
  [ -n "$saw_old" ] && why="$why Found only Python $saw_old (too old; macOS's own Python is 3.9)."
  [ -n "$saw_intel" ] && why="$why Found an Intel-only Python at $saw_intel (wrong kind)."
  if offer_install "Python 3.11 or newer"; then
    "${INSTALL_CMD[@]}" || fail "This command failed: ${INSTALL_CMD[*]}" "$fixcmd"
    if [ ! -x "$BREW" ]; then
      echo "The python.org page is open. Download the macOS installer, run it (it asks for your password),"
      echo "then run this script again."
      exit 1
    fi
    # never claim success unverified: look for Python again
    find_python
    [ -n "$PY" ] || fail "Still no suitable Python after the install." "$fixcmd   (read its messages), then run this script again"
  else
    fail "$why" "$fixcmd"
  fi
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
# pytest is always installed: native checks run with HERA's own Python, so without it no check can run.
target="${REPO}[dev]"
echo "Installing HERA (this can take a few minutes)..."
PIPLOG="$(mktemp "${TMPDIR:-/tmp}/hera-pip.XXXXXX")"
if ! "$VENV/bin/python" -m pip install -q -e "$target" >/dev/null 2>"$PIPLOG"; then
  echo "  pip said:"; tail -n 10 "$PIPLOG" | sed 's/^/    /'
  fail "Installing HERA failed." "$VENV/bin/python -m pip install -e \"$target\""
fi
rm -f "$PIPLOG"
ok "HERA installed in $VENV"

# d2) the native binaries hera-gateway and hera-gpu (optional; docs/COMPATIBILITY.md, "Native binaries (Rust)").
# Built only when cargo is already on PATH; setup never installs Rust. cargo runs inside rust/ because rustup
# reads the pinned toolchain from rust-toolchain.toml in the current folder, and RUSTUP_AUTO_INSTALL=0 stops
# rustup from downloading that toolchain when it is missing. The old copies are removed first, so without
# cargo, or after a failed build, HERA really does use its Python transport, as the message says.
NATIVE="$REPO/src/hera/_native"
# Called as an `if` condition, where set -e is off, so each step stops it explicitly on failure.
build_native() {  # $1 = file that receives cargo's output
  (cd "$REPO/rust" && RUSTUP_AUTO_INSTALL=0 cargo build --release --locked --target-dir "$REPO/rust/target" \
     -p hera-gateway -p hera-gpu) >"$1" 2>&1 || return 1
  mkdir -p "$NATIVE" || return 1
  cp "$REPO/rust/target/release/hera-gateway" "$REPO/rust/target/release/hera-gpu" "$NATIVE/" || return 1
  chmod 755 "$NATIVE/hera-gateway" "$NATIVE/hera-gpu"
}
rm -f "$NATIVE/hera-gateway" "$NATIVE/hera-gpu"
if ! command -v cargo >/dev/null 2>&1; then
  echo "Rust (cargo) was not found, so HERA will use its Python transport; this is fine."
else
  echo "Building HERA's native binaries with cargo (this can take a few minutes)..."
  CARGOLOG="$(mktemp "${TMPDIR:-/tmp}/hera-cargo.XXXXXX")"
  if build_native "$CARGOLOG"; then
    rm -f "$CARGOLOG"
    ok "Native binaries hera-gateway and hera-gpu in $NATIVE"
  else
    rm -f "$NATIVE/hera-gateway" "$NATIVE/hera-gpu"
    echo "! The native binaries did not build (cargo's output: $CARGOLOG), so HERA will use its Python transport; setup continues."
  fi
fi

# e) hera init (safe to repeat; skipped when the store already exists)
HHOME="${HERA_HOME:-$HOME/.hera}"
if [ -f "$HHOME/state.sqlite" ]; then
  ok "HERA home already set up ($HHOME)"
else
  "$VENV/bin/hera" init >/dev/null || fail "hera init failed." "$VENV/bin/hera init"
  ok "HERA home created ($HHOME)"
fi

# shortcut offer, before the doctor run so the doctor already sees the new shortcut
# the path is already limited to a safe character set (a0); escaping as well is belt and braces
vq="$(printf '%s' "$VENV/bin/hera" | sed 's/[\\"$`]/\\&/g')"
# inner single quotes survive into the alias expansion, so a folder name with spaces is not word-split
line="alias hera=\"'$vq'\"  $MARK"
if [ -f "$RCFILE" ] && grep -qF "$MARK" "$RCFILE"; then
  ok "shortcut 'hera' already in $RCFILE"
else
  want=0
  case "$ALIAS_MODE" in
    yes) want=1 ;;
    no) want=0 ;;
    ask) if [ -t 0 ]; then read -r -p "Add a 'hera' shortcut to $RCFILE so you can just type hera? [y/N] " ans || ans=""
           if is_yes "$ans"; then want=1; fi
         fi ;;
  esac
  if [ "$want" = 1 ]; then
    if [ -s "$RCFILE" ] && [ -n "$(tail -c1 "$RCFILE")" ]; then printf '\n' >> "$RCFILE"; fi
    printf '%s\n' "$line" >> "$RCFILE"
    ok "shortcut added; open a new Terminal window and type: hera status"
  fi
fi

# f) doctor
echo; echo "${B}hera doctor${N}"
set +e; "$VENV/bin/hera" doctor; rc=$?; set -e

# f2) the settings wizard, only when someone is there to answer and there are no settings yet
if [ ! -f "$HHOME/hera.toml" ] && "$VENV/bin/hera" setup --help >/dev/null 2>&1; then
  if [ -t 0 ]; then
    echo; echo "${B}hera setup${N}"
    # a wizard that stops (no model server yet, a file it could not write, ...) is not a failed install:
    # HERA is installed, so say the wizard did not finish (it printed why) and how to run it again
    set +e; "$VENV/bin/hera" setup; src=$?; set -e
    [ "$src" -eq 0 ] || echo "Next: start your model server (Ollama, LM Studio or mlx_lm) or fix the problem shown above, then run   $VENV/bin/hera setup"
  else
    echo "Next: choose your AI settings with   $VENV/bin/hera setup"
  fi
fi

# g) next steps
echo
echo "+-------------------------------------------------------------+"
echo "| Next: run HERA with   $VENV/bin/hera <command>"
echo "|       for example     $VENV/bin/hera status"
echo "+-------------------------------------------------------------+"
exit "$rc"
