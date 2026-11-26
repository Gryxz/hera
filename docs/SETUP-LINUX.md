# Set up HERA on Linux

**Never run for real:** this path has only been tested with stand-ins that record what would run. Ubuntu and
Debian were exercised most; **Fedora has never been run for real**. Your first run may be the first real one. If
anything looks wrong, send `~/hera/.venv/bin/hera doctor --report`.

You run one command. It shows a tick (✓) or a cross (✗) for each step. A ✗ comes with a `Fix:` line to copy and run.
Running it again is always safe.

## 1. Put the code in place

Unzip, or clone, so you have a folder `~/hera`. Keep its path to letters, digits, `.`, `_`, `-` and spaces
(setup refuses other characters; see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)). Open a Terminal.

## 2. Run the setup

```
cd ~/hera && ./scripts/setup-linux.sh
```

Supported: **Debian and Ubuntu** (uses `apt`; derivatives that say `ID_LIKE=debian` or `ubuntu`, such as Linux
Mint, count too) and **Fedora** (uses `dnf`). RHEL and its clones (Rocky, Alma, CentOS Stream) and Amazon Linux also
use `dnf`, but their `python3` package is 3.9 before version 10: there setup installs `python3` only on version 10 or
newer, and otherwise stops before installing anything. On any other Linux it only checks and prints what to fix.
It never installs.

If something is missing, setup **shows the exact commands and asks once** (`Install these now? [y/N]`, default No).
The list is fixed:

| System | What it can install |
|---|---|
| Debian / Ubuntu | `python3`, `python3-venv`, `git`, `bubblewrap` |
| Fedora | `python3`, `git`, `bubblewrap` |

Your system asks for your password through `sudo` (HERA never sees it). Only the package commands use `sudo`.
Everything else (the `.venv`, `hera init`, `hera setup`) runs as you. It never adds extra software sources, never
runs a downloaded script, and never changes security settings.

Options:

- `--check-only`: look and show the commands, change nothing.
- `--no-install`: report problems and print fixes, never install system packages (HERA itself is still installed into `.venv`).
- `--yes`: say yes to the install and the shortcut.

## 3. What "good" looks like

The last lines are `hera doctor` output ending in `ready: 0 FAIL ...`. A few `WARN` lines are normal until a model
is connected. Then, if you have no settings yet and are at a terminal, setup runs `hera setup` to connect your local
model (start Ollama or LM Studio first). You can also run `~/hera/.venv/bin/hera setup` any time. At the end it
asks whether to add a `hera` shortcut to `~/.bashrc`.

## 4. If a step shows ✗

- **"Python too old" on Ubuntu 22.04:** this Ubuntu is too old for HERA. Use Ubuntu 24.04. Setup adds no extra
  software sources to work around it.
- **Sandbox blocked on Ubuntu 24.04:** bubblewrap is installed but Ubuntu stops it. This is a decision for the
  owner of the computer; read the entry in [TROUBLESHOOTING.md](TROUBLESHOOTING.md) before changing anything.
- **Folder under `/mnt/` on WSL2:** move the folder into your Linux home (`~/hera`). If `~/hera` already exists
  (for example from an earlier copy), the `Fix:` line first renames it to `~/hera.old-<date>` (nothing is deleted),
  so the new copy does not land inside it as `~/hera/hera`.
- **"python3 package ... older than 3.11" on Rocky, Alma, CentOS or Amazon Linux:** before version 10 these ship
  Python 3.9. Use version 10 or newer, a current Fedora, or Ubuntu 24.04.
- Anything else: copy the `Fix:` command, run it, run setup again. Still stuck: `hera doctor --report`.

## 5. Updating

```
cd ~/hera && ./scripts/update-from-bundle.sh ~/Downloads/hera-full.bundle
```
