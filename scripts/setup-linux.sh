#!/usr/bin/env bash
# One-command HERA setup for Linux (Debian/Ubuntu with apt, Fedora with dnf) and for WSL2.
# Run from inside the repo:  ./scripts/setup-linux.sh
# Safe to run twice. Installs only the fixed package list below, from the distro's own configured
# repositories, after showing the exact commands and getting one "yes". sudo is used only for the
# package manager; the system asks for the password, this script never reads it. Never pipes curl
# to sh, never adds a repository or key, never runs pip outside .venv, never changes sysctl,
# AppArmor, SELinux or the firewall.
# If Rust (cargo) is already installed, it also builds HERA's two optional native binaries from rust/
# (cargo fetches the crates pinned in rust/Cargo.lock). It never installs Rust, and a failed build
# does not fail setup: HERA then uses its Python transport.
set -euo pipefail

# The ONLY packages this script can ever install. Literals: no flag, variable or file can change them.
APT_PKGS=(python3 python3-venv git bubblewrap)
DNF_PKGS=(python3 git bubblewrap)
readonly APT_PKGS DNF_PKGS

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$REPO/.venv"
HHOME="${HERA_HOME:-$HOME/.hera}"
RCFILE="$HOME/.bashrc"
MARK="# added by HERA setup"
# File paths read for detection. The HERA_SETUP_TEST_* variables exist for the tests only; they change
# which file is read, never the package list or the commands that run.
OS_RELEASE="${HERA_SETUP_TEST_OS_RELEASE:-/etc/os-release}"
KERNEL_OSRELEASE="${HERA_SETUP_TEST_KERNEL_OSRELEASE:-/proc/sys/kernel/osrelease}"
WSL_CONF="${HERA_SETUP_TEST_WSL_CONF:-/etc/wsl.conf}"

# The exact words `hera doctor` uses when bubblewrap is installed but blocked (src/hera/doctor.py).
DOCTOR_BWRAP_MSG="bubblewrap is installed but cannot start (unprivileged user namespaces are probably blocked, or this is a restricted container)"
DOCTOR_BWRAP_FIX="Ubuntu 24.04+ blocks the sandbox by default. To allow it, an administrator can run \`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0\`; this weakens a system protection, so decide first (see docs/TROUBLESHOOTING.md). Debian: \`sudo sysctl -w kernel.unprivileged_userns_clone=1\`"

CHECK_ONLY=0; NO_INSTALL=0; YES=0; ALIAS_MODE=ask

usage() {
  cat <<'USAGE'
Usage: ./scripts/setup-linux.sh [options]

Sets up HERA on Debian/Ubuntu (apt), Fedora (dnf) or Ubuntu inside WSL2. Prints a check or a
cross per step and, for a cross, the exact command that fixes it.

If python3, its venv module, git or bubblewrap is missing, it shows the exact install commands
and asks once before running them (default: no). It installs nothing else, ever.

  --check-only   dry run: show what is missing and the exact commands; change nothing
  --no-install   never install system packages; print the fix instead
  --yes          yes to the package install and to the `hera` shortcut in ~/.bashrc
  --no           do not add the shortcut, do not ask
  --dev          accepted for older notes; the test tools (pytest) are now always installed
  --help         show this text

RHEL clones (Rocky, Alma, CentOS Stream) and Amazon Linux also use dnf; there setup installs python3
only on version 10 or newer, because older ones ship Python 3.9.

--check-only exits 0 when everything is present or setup itself can install what is missing
(Debian/Ubuntu, Fedora), and 1 otherwise (for example: another distro with tools missing).
USAGE
}

for arg in "$@"; do
  case "$arg" in
    --check-only) CHECK_ONLY=1 ;;
    --no-install) NO_INSTALL=1 ;;
    --yes) YES=1; ALIAS_MODE=yes ;;
    --no) ALIAS_MODE=no ;;
    --dev) ;;  # pytest is always installed now
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown option: $arg"; usage; exit 2 ;;
  esac
done

if [ -t 1 ]; then G=$'\033[32m'; R=$'\033[31m'; B=$'\033[1m'; N=$'\033[0m'; else G=""; R=""; B=""; N=""; fi
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$1"; }
fail() { printf '%s✗%s %s\n' "$R" "$N" "$1"; shift; for l in "$@"; do printf '  Fix: %s\n' "$l"; done; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# a) Linux, run as yourself, from a folder whose path is safe to write into ~/.bashrc
case "$REPO" in
  *[!A-Za-z0-9._/\ -]*)
    fail "The HERA folder's path has characters setup does not handle safely: $(printf '%q' "$REPO")" \
         "move or rename the folder so its path uses only letters, digits, spaces and . _ - /  (for example ~/hera), then run this script again" ;;
esac
if [ "$(uname -s 2>/dev/null || echo unknown)" != "Linux" ]; then
  fail "This is not Linux." "on a Mac run ./scripts/setup-mac.sh; on Windows use WSL2 (docs/COMPATIBILITY.md)"
fi
UID_NOW="$(id -u)"
if [ "$UID_NOW" = 0 ] && [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER:-}" != root ]; then
  fail "Do not start this script with sudo (it would make HERA's files belong to root)." \
       "run it as yourself: $REPO/scripts/setup-linux.sh   (it asks for sudo itself, only for the package install)"
fi

# b) WSL2: the HERA folder must live in the Linux home, not on a Windows drive
if grep -qiE 'microsoft|wsl' "$KERNEL_OSRELEASE" 2>/dev/null; then
  here="$(cd "$REPO" && pwd -P)"
  mroot="$(sed -n '/^[[:space:]]*\[automount\]/,/^[[:space:]]*\[/{s/^[[:space:]]*root[[:space:]]*=[[:space:]]*//p;}' "$WSL_CONF" 2>/dev/null | head -n1 | tr -d "\"'" || true)"
  mroot="${mroot%%[[:space:]]*}"
  [ -n "$mroot" ] && [ "${mroot%/}/" != "/" ] || mroot="/mnt/"
  for prefix in "/mnt/" "${mroot%/}/"; do
    case "$here/" in
      "$prefix"*) echo "! WSL2: the HERA folder is on a Windows drive ($here). It would be slow and its file permissions would not work."
                  copy="cp -r \"$here\" ~/hera && cd ~/hera && ./scripts/setup-linux.sh"
                  # cp -r into an existing folder would nest the copy at ~/hera/hera; move the old one aside first
                  if [ -e "$HOME/hera" ] || [ -L "$HOME/hera" ]; then
                    echo "! ~/hera already exists (an older copy?). Setup leaves it alone; the Fix moves it aside, nothing is deleted."
                    copy="mv ~/hera ~/hera.old-\$(date +%Y%m%d-%H%M%S) && $copy"
                  fi
                  fail "HERA must live inside the Linux home folder, not under $prefix." "$copy" ;;
    esac
  done
  ok "WSL2, HERA folder is inside Linux ($here)"
fi

# c) which package manager (read the file as text; it is never executed)
osr_field() { sed -n "s/^$1=//p" "$OS_RELEASE" 2>/dev/null | head -n1 | tr -d "\"'\`\$" | tr -d '[:cntrl:]' || true; }
lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
is_yes() { case "$(lower "$1")" in y|yes) return 0 ;; esac; return 1; }  # one rule for every prompt
os_id="$(lower "$(osr_field ID)")"; os_like="$(lower "$(osr_field ID_LIKE)")"; os_name="$(osr_field PRETTY_NAME)"
PM=other
read -r -a os_words <<< "$os_id $os_like" || true
for w in ${os_words[@]+"${os_words[@]}"}; do
  case "$w" in
    debian|ubuntu) PM=apt; break ;;
    fedora) PM=dnf; break ;;
  esac
done
if [ "$PM" = apt ] && ! have apt-get; then PM=other; fi
if [ "$PM" = dnf ] && ! have dnf; then PM=other; fi
# dnf also runs RHEL and its clones (Rocky, Alma, CentOS Stream) and Amazon Linux, whose python3 package is
# 3.9 before version 10. Installing it would only end in "too old", so that case stops before any install.
dnf_python_new_enough() {
  local v; v="$(osr_field VERSION_ID)"; v="${v%%.*}"
  case "$v" in *[!0-9]*) return 1 ;; esac
  if [ "$os_id" = fedora ]; then [ -z "$v" ] || [ "$v" -ge 37 ]; return; fi
  [ "$os_id" != amzn ] && [ -n "$v" ] && [ "$v" -ge 10 ]
}
case "$PM" in
  apt) ALLOW=("${APT_PKGS[@]}"); ok "Linux: ${os_name:-$os_id} (packages via apt)" ;;
  dnf) ALLOW=("${DNF_PKGS[@]}"); ok "Linux: ${os_name:-$os_id} (packages via dnf)" ;;
  *)   ALLOW=("${APT_PKGS[@]}"); echo "! Linux: ${os_name:-${os_id:-unknown}}: not Debian/Ubuntu or Fedora, so setup only checks and installs nothing" ;;
esac

# d) what is missing (each package has one probe; the list comes only from ALLOW above)
py_ver()  { python3 -c 'import sys;print(sys.version_info[0],sys.version_info[1])' 2>/dev/null || true; }
venv_ok() { python3 -c 'import venv, ensurepip' >/dev/null 2>&1; }
present() {
  case "$1" in
    python3) have python3 && [ -n "$(py_ver)" ] ;;
    python3-venv) venv_ok ;;
    git) have git ;;
    bubblewrap) have bwrap ;;
    *) return 1 ;;
  esac
}
find_missing() { MISSING=(); local p; for p in "${ALLOW[@]}"; do present "$p" || MISSING+=("$p"); done; }
check_python() {
  local v; v="$(py_ver)"; [ -n "$v" ] || return 0
  set -- $v
  if [ "$1" -lt 3 ] || { [ "$1" -eq 3 ] && [ "$2" -lt 11 ]; }; then
    fail "Python $1.$2 is too old (HERA needs 3.11 or newer): this Linux is too old (e.g. Ubuntu 22.04); use Ubuntu 24.04 or newer." \
         "upgrade the system to Ubuntu 24.04 or newer (or a current Fedora), then run this script again"
  fi
}
check_bwrap() {
  have bwrap || return 0
  if ! bwrap --unshare-all --ro-bind / / true >/dev/null 2>&1; then
    echo "  (setup does not change system security settings; this is your decision)"
    fail "$DOCTOR_BWRAP_MSG" "$DOCTOR_BWRAP_FIX"
  fi
}

find_missing
check_python
check_bwrap

# e) install the missing packages: show the exact commands, then one yes
if [ "${#MISSING[@]}" -gt 0 ]; then
  echo "Missing: ${MISSING[*]}"
  if [ "$PM" = other ]; then
    [ "$CHECK_ONLY" = 1 ] && echo "(check only: nothing was installed or changed)"
    fail "Some tools HERA needs are missing, and this Linux is not one setup installs on." \
         "install these with your system's package manager: python3 (3.11 or newer, with its venv module), git, bubblewrap; then run this script again"
  fi
  if [ "$PM" = dnf ] && [[ " ${MISSING[*]} " == *" python3 "* ]] && ! dnf_python_new_enough; then
    [ "$CHECK_ONLY" = 1 ] && echo "(check only: nothing was installed or changed)"
    fail "python3 is missing, and the python3 package of ${os_name:-$os_id} is older than 3.11, or setup cannot tell its version (HERA needs 3.11 or newer), so setup installs nothing." \
         "use Rocky, Alma, RHEL or CentOS Stream 10 or newer, a current Fedora, or Ubuntu 24.04 or newer; or install Python 3.11 or newer as python3 yourself; then run this script again"
  fi
  SUDO=()
  NEED_ROOT=0
  if [ "$UID_NOW" != 0 ]; then
    if have sudo; then SUDO=(sudo); else NEED_ROOT=1; fi
  fi
  C2=()
  if [ "$PM" = apt ]; then
    C1=(${SUDO[@]+"${SUDO[@]}"} apt-get update)
    C2=(${SUDO[@]+"${SUDO[@]}"} apt-get install -y --no-install-recommends "${MISSING[@]}")
  else
    C1=(${SUDO[@]+"${SUDO[@]}"} dnf install -y "${MISSING[@]}")
  fi
  show_cmds() { printf '    %s\n' "${C1[*]}"; if [ "${#C2[@]}" -gt 0 ]; then printf '    %s\n' "${C2[*]}"; fi; }
  joined="${C1[*]}"; if [ "${#C2[@]}" -gt 0 ]; then joined="$joined && ${C2[*]}"; fi
  if [ "$CHECK_ONLY" = 1 ]; then
    echo "Setup would run (after asking you once):"; show_cmds
    [ "$NEED_ROOT" = 1 ] && echo "  (there is no sudo here, so these would have to be run as root)"
    echo "(check only: nothing was installed or changed)"
    exit 0
  fi
  if [ "$NO_INSTALL" = 1 ]; then
    fail "Missing: ${MISSING[*]} (not installing: --no-install)." "$joined"
  fi
  if [ "$NEED_ROOT" = 1 ]; then
    echo "There is no sudo program here. As root (for example after: su -), run:"; show_cmds
    fail "Not installed: there is no sudo, and this script never asks for or handles a root password." "$joined   (as root), then run this script again"
  fi
  echo "To install them, setup will run exactly:"; show_cmds
  answer=no
  if [ "$YES" = 1 ]; then
    answer=yes
  elif [ -t 0 ]; then
    read -r -p "Install these now? [y/N] " ans || ans=""
    if is_yes "$ans"; then answer=yes; fi
  else
    echo "(no terminal to ask in, so nothing is installed; add --yes to agree in advance)"
  fi
  [ "$answer" = yes ] || fail "Nothing was installed." "$joined   then run this script again"
  "${C1[@]}" || fail "This command failed: ${C1[*]}" "check the internet connection and that you may use sudo, then run: $joined"
  if [ "${#C2[@]}" -gt 0 ]; then
    "${C2[@]}" || fail "This command failed: ${C2[*]}" "check the internet connection and that you may use sudo, then run: $joined"
  fi
  # never claim success unverified: check every tool again
  find_missing
  if [ "${#MISSING[@]}" -gt 0 ]; then
    fail "Still missing after the install: ${MISSING[*]}" "$joined   (read its messages), then run this script again"
  fi
  check_python
  check_bwrap
fi
pv="$(py_ver)"; ok "Python ${pv/ /.} with venv, git, bubblewrap"

if [ "$CHECK_ONLY" = 1 ]; then
  if [ -x "$VENV/bin/hera" ]; then
    echo; "$VENV/bin/hera" doctor; exit $?
  fi
  echo "(check only: HERA is not installed yet, so no doctor report. Run without --check-only to install.)"
  exit 0
fi

# f) virtual environment and install (never with sudo)
if [ -x "$VENV/bin/python" ]; then
  vv="$("$VENV/bin/python" -c 'import sys;print(sys.version_info[0],sys.version_info[1])' 2>/dev/null || echo "0 0")"
  set -- $vv
  if [ "$1" -lt 3 ] || { [ "$1" -eq 3 ] && [ "$2" -lt 11 ]; }; then
    fail ".venv was made with the wrong Python ($1.$2)." "rm -rf \"$VENV\"   then run this script again"
  fi
else
  python3 -m venv "$VENV" || fail "Could not create the .venv folder." "python3 -m venv \"$VENV\""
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

# f2) the native binaries hera-gateway and hera-gpu (optional; docs/COMPATIBILITY.md, "Native binaries (Rust)").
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
if ! have cargo; then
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

# g) hera init (safe to repeat; skipped when the store already exists)
if [ -f "$HHOME/state.sqlite" ]; then
  ok "HERA home already set up ($HHOME)"
else
  "$VENV/bin/hera" init >/dev/null || fail "hera init failed." "$VENV/bin/hera init"
  ok "HERA home created ($HHOME)"
fi

# shortcut offer, before the doctor run so the doctor already sees the new shortcut
sq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }  # single-quote for the shell
# wrapped in double quotes so the single quotes survive into the alias expansion (no word-splitting at spaces)
line="alias hera=\"$(sq "$VENV/bin/hera")\"  $MARK"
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
    ok "shortcut added; open a new terminal window and type: hera status"
  fi
fi

# h) doctor
echo; echo "${B}hera doctor${N}"
set +e; "$VENV/bin/hera" doctor; rc=$?; set -e

# i) the settings wizard, only when someone is there to answer and there are no settings yet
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

# j) next steps
echo
echo "+-------------------------------------------------------------+"
echo "| Next: run HERA with   $VENV/bin/hera <command>"
echo "|       for example     $VENV/bin/hera status"
echo "+-------------------------------------------------------------+"
exit "$rc"
