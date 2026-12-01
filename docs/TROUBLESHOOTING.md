# Troubleshooting with `hera doctor`

`hera doctor` is the one tool to run when something is wrong. It checks this computer without using the
internet and never prints a key. Run it in Terminal, in the HERA folder:

```
hera doctor
```

It sorts what it finds into three groups:

- **Needs fixing** (FAIL): HERA cannot work until this is fixed. Fix the first one, then run `hera doctor` again.
- **Worth a look** (WARN): HERA works, but something is missing or could cause trouble later.
- **Good** (OK): nothing to do.

The last line says either `HERA is ready` or how many things need fixing. Every FAIL and WARN line is followed by a
`fix:` line with the exact command to run.

**Still stuck?** Run `hera doctor --report`. It writes `hera-doctor-report.txt` to your Desktop (or, if there is no
Desktop folder, to the folder you are in) and prints where. Send that file. It contains no keys: key values are
never written, anything that looks like a key or a password is replaced by `[hidden]`, every web address is cut to
`https://host:port` (no user, password or path), PATH is shown only as a count (and whether HERA's `.venv/bin`
and `/opt/homebrew/bin` are on it), and your home folder is shown as `~`. Of HERA's logs it includes only the last
20 lines of `logs/modelhost.jsonl` (short event records). It never includes `logs/modelhost.log`: that is the model
server's raw output and can contain prompt or code text.
You can pick the place: `hera doctor --report ~/Documents`.

## What each line means

### `os`: which kind of computer this is
| What you see | What it means | What to do |
|---|---|---|
| OK `macOS Apple Silicon` | An M1/M2/M3/M4 Mac. The main supported machine. | Nothing. |
| OK `macOS Intel` | An Intel Mac, or a Mac whose Terminal runs under Rosetta. | If it is an M-series Mac, see `arch` below. |
| WARN `native Windows` | Windows without WSL2. | Run `wsl --install`, then use HERA inside Ubuntu. |
| FAIL `not a row of the support matrix` | An operating system HERA does not support. | Use macOS, Linux or WSL2. |

### `arch`: is Python running natively on the chip
| What you see | What it means | What to do |
|---|---|---|
| OK `natively on Apple Silicon (arm64)` | Good: MLX and local models can run. | Nothing. |
| FAIL `running under Rosetta` | Terminal (or Python) is pretending to be an Intel Mac. MLX and the local model will not run. | See "Terminal runs under Rosetta" below. |
| OK `Intel Mac` | HERA runs; local MLX models need an Apple Silicon Mac. | Nothing. |

### `python`
| What you see | What it means | What to do |
|---|---|---|
| FAIL `Python 3.9...; HERA needs 3.11` | The Python in use is too old (often the one that comes with macOS). | See "Old system Python 3.9" below. |

### `install`: is HERA installed in its own environment
| What you see | What it means | What to do |
|---|---|---|
| WARN `running from a shared Python` | HERA was installed without its own environment, so other programs can break it. | In the HERA folder: `./scripts/setup-mac.sh` (it offers a `hera` shortcut). |
| WARN `hera: command not found` | HERA is installed, but this Terminal window has not turned its environment on. | In the HERA folder: `./scripts/setup-mac.sh` (it offers a `hera` shortcut), or use the full path shown, like `~/hera/.venv/bin/hera doctor`. Last option: the `activate` command shown (needed in each new window). |
| WARN `a different copy of HERA` | Two copies are installed and this window uses the other one. | `./scripts/setup-mac.sh` from the HERA folder, or the full path shown; last option, the `activate` command shown. |

### `git`
| What you see | What it means | What to do |
|---|---|---|
| FAIL `git was not found` | git is not installed. | Mac: `xcode-select --install` |
| FAIL/WARN `too old` | git is older than 2.28. | Mac: `xcode-select --install` or `brew install git` |

### `sandbox`: the safety box HERA runs code in
| What you see | What it means | What to do |
|---|---|---|
| FAIL `sandbox-exec is missing` | The Mac's built-in sandbox program is gone. Very rare. | Use a standard macOS install. |
| FAIL `bubblewrap is not installed` (Linux) | Linux needs bubblewrap. | `sudo apt install bubblewrap` |
| FAIL `bubblewrap ... cannot start` (Linux) | The system blocks it. | See "bwrap is blocked on Ubuntu 24.04" below. It is your decision. |

### `node` (optional)
| What you see | What it means | What to do |
|---|---|---|
| WARN `Node.js not found` or `too old` | Only needed for JavaScript/TypeScript checks. | Install Node.js 22.6+ from nodejs.org, or ignore. |

### `pytest`
| What you see | What it means | What to do |
|---|---|---|
| WARN `pytest is not importable in HERA's Python` | Native pytest checks (the default check adapter) run with HERA's own Python, so no pytest check can run. | Run the command on the `Fix:` line (`<HERA's python> -m pip install 'pytest>=8'`), or run the setup script again: it always installs pytest now. |

### `fs:HERA_HOME` and `fs:current directory`
| What you see | What it means | What to do |
|---|---|---|
| WARN `case-insensitive file system` | Linux only: put the folders on a case-sensitive file system. On a Mac this is the default and shows as OK. | Nothing on a Mac. |
| WARN `Windows drive mounted in WSL2` | Files are on the slow Windows side. | Move them under `~` inside Ubuntu. |
| WARN `could not test` | HERA cannot write there. | Check you own that folder. |

### `home`: HERA's own folder (usually `~/.hera`)
| What you see | What it means | What to do |
|---|---|---|
| WARN `does not exist yet` | `hera init` has not been run. | `hera init` |
| WARN `has not finished` | Some of HERA's folders are missing. | `hera init` (it only adds what is missing) |
| FAIL `is a file` | Something else is in the way. | Rename it as shown, then `hera init` |
| FAIL `cannot write` | The folder belongs to another user (often after using `sudo`). | Run the `sudo chown` command shown. |

### `store`: HERA's database (`state.sqlite`)
| What you see | What it means | What to do |
|---|---|---|
| WARN `no state store` | Not set up yet. | `hera init` |
| WARN `migrates it on the next command` | The database is from an older HERA. | `hera status` (it upgrades it) |
| FAIL `this build understands` | A newer HERA wrote it. | Update HERA (`git pull`, then `./scripts/setup-mac.sh`). Do not edit the file. |
| FAIL `could not be read` | The file cannot be opened (often its permissions). | Check you own it: `ls -l ~/.hera/state.sqlite`; if not, run the `sudo chown` command from `home`. Otherwise treat it as damaged. |
| FAIL `is damaged` | The database file is broken. | **Do not** delete it, run `hera init` over it, or open it in other tools: it holds HERA's spend and transmission records. Copy the whole `~/.hera` folder somewhere safe, run `hera doctor --report` and send the report. |

### `disk`: free space
| What you see | What it means | What to do |
|---|---|---|
| WARN `under 20 GB` | Little room for local models (5-10 GB each) and HERA's files. | Empty the Trash, remove big downloads; `hera artifact gc` lists what HERA could remove (`--apply` removes it). |
| FAIL `only ... GB free` (under 2 GB) | Runs and the database can fail. | Free space now, as above. |

### `memory` (information only, never a problem)
Shows how much memory the computer has and what size of local model fits. Rough guide at 4-bit: 8 GB fits about 4B
parameters, 16 GB about 8-9B (like the default Qwen 9B 4-bit), 32 GB about 14B, 64 GB about 32B.

### `provider`: the cloud model and its key
| What you see | What it means | What to do |
|---|---|---|
| WARN `no hera.toml` | No settings file yet. | Copy `config/hera.example.toml` to the path shown and fill in `[providers.<name>]`. |
| WARN `no key set: default ($ANTHROPIC_API_KEY)` | The key is not in this Terminal window. | `export ANTHROPIC_API_KEY=<your key>` (the exact name is in the line). |
| FAIL `hera.toml could not be read` | `hera.toml` has a typing mistake. The line names where (a line and column, or the setting's key path); the setting's value is never shown. | Fix `hera.toml` at that place (compare it with `config/hera.example.toml`); `hera host status` prints the full reason. |

Never paste a key into a chat, an email or any file. Type or paste it only into Terminal.

### `local_model` (optional): the model that runs on this computer
| What you see | What it means | What to do |
|---|---|---|
| WARN/OK `no local model is set up` | Fine if you only use cloud models. On an Apple Silicon Mac it is part of the plan. | See docs/MODELHOST.md, "First real runs". |
| FAIL `program ... was not found` | The runtime (for example `mlx_lm.server`) is not installed. | Run the install command shown (MLX: `pip install mlx-lm` in HERA's environment). |
| FAIL `hera.toml could not be read` | Same as under `provider`: a typing mistake, named by line/column or key. | Fix `hera.toml` at that place; `hera host status` prints the full reason. |
| FAIL `the host will refuse the model` | The model is a repo id, or a local file or folder not listed in `models.lock`. The host only starts models you added. | Download it once, with internet: `hf download <repo id> --local-dir ~/models/<name>`, then `hera model add ~/models/<name>`, then set `model = ` to that absolute path under `[local_model]`. |
| FAIL `model file ... was not found` | The model path in `hera.toml` is wrong. | Correct `model = ...` under `[local_model]`. |

`hera doctor` never starts the model. To test it really works: `hera host check`. If setup wrote no `[local_model]`
section, test the local provider with `hera providers check <name>`; `hera host check` applies only once
`[local_model]` is configured.

## Setup problems

**"Setup refused my folder path"** (unsafe characters). Setup writes the folder's path into your shell settings,
so it only accepts letters, digits, spaces and `. _ - /`. Quotes, `$`, backticks, `;`, `&` and similar are refused.
Move or rename the folder, for example to `~/hera`, then run the setup command again. Nothing was changed.

**"bwrap is blocked on Ubuntu 24.04".** bubblewrap (HERA's Linux sandbox) is installed, but Ubuntu 24.04 and
newer stop ordinary programs from using "user namespaces" by default. Setup stops and does not change this itself.
It is an owner decision, because the fix lowers a protection for the whole computer. If you decide to allow it,
an administrator can run `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` (it lasts until the next
reboot; making it permanent is a separate step we do not cover). Debian's equivalent is
`sudo sysctl -w kernel.unprivileged_userns_clone=1`. If you would rather not, HERA's sandboxed commands will not
run on that machine. WSL2 is believed not to be affected, but that is not confirmed.

**"Ollama not found from WSL".** Ollama or LM Studio is running on Windows, but Ubuntu in WSL2 looks at its own
`127.0.0.1`. Either install and run Ollama inside Ubuntu (recommended), or turn on Windows 11 22H2+ mirrored
networking. Steps: `docs/SETUP-WINDOWS.md`, section "Your model server and WSL2".

**"`hera setup` found no model server".** HERA looks only on this computer, on ports 11434 (Ollama), 1234 (LM
Studio) and 8080 (llama.cpp, MLX). Start your server (open the Ollama app or run `ollama serve`; in LM Studio start
the server in the Developer tab), make sure a model is downloaded or loaded, then run `hera setup` again. On Windows
with WSL2, see the entry above. Nothing was written.

## Common Mac problems

**Remote provider fails with `transport error: URLError` behind a proxy** (`proxy` WARN). HERA's gateway ignores
`HTTPS_PROXY`, `ALL_PROXY` and the system proxy settings on purpose: a proxy could carry a send to a local model,
which skips the label and scanner checks, off this machine. If your network only lets traffic out through a proxy,
set `HERA_HTTPS_PROXY` to the proxy URL (for example `export HERA_HTTPS_PROXY=http://proxy.example:3128`). HERA then
uses it for remote `https://` providers only; local models and loopback addresses never go through a proxy.

**Terminal runs under Rosetta** (`arch` FAIL). Quit Terminal. In Finder open Applications > Utilities, click Terminal
once, choose File > Get Info and untick "Open using Rosetta". Open Terminal again; `uname -m` must print `arm64`.
Install an arm64 Python 3.11 or newer: `brew install python@3.12` (with the Apple Silicon Homebrew, see below) or the
macOS installer from python.org. Then run `./scripts/setup-mac.sh` again from the HERA folder.

**Old system Python 3.9** (`python` FAIL). macOS ships Python 3.9 at `/usr/bin/python3`; HERA needs 3.11 or newer.
Install a newer one with `brew install python@3.12` or the macOS installer from python.org, then run
`./scripts/setup-mac.sh` from the HERA folder. To check by hand: `python3 --version`.

**Intel Homebrew in /usr/local.** Homebrew on Apple Silicon lives in `/opt/homebrew`. If `which brew` prints
`/usr/local/bin/brew`, it is an Intel copy (installed under Rosetta) and the Python it installs runs under Rosetta
too. Install the Apple Silicon Homebrew from brew.sh in a non-Rosetta Terminal, then `brew install python@3.12` and `./scripts/setup-mac.sh`.

**Xcode Command Line Tools missing.** Symptoms: `git` FAIL, or a window asking to install developer tools. Run
`xcode-select --install`, accept, wait for it to finish, then run `hera doctor` again.

**`hera: command not found`.** In the HERA folder run `./scripts/setup-mac.sh`: it offers a `hera` shortcut that
works in every window. Or use the full path: `~/hera/.venv/bin/hera doctor`. Last option: run `. .venv/bin/activate`
in the HERA folder (each new Terminal window needs it again).

**"Operation not permitted" from sandbox-exec.** The Mac's sandbox refused something. First run `hera doctor`: if
`sandbox` is OK, the refusal is the sandbox doing its job (the code tried to touch something outside its box). If it
keeps happening on ordinary runs, or the folder is under Desktop, Documents or Downloads (which macOS protects), move
the project into another folder such as `~/code`, and send `hera doctor --report` if that does not help.

**Disk full** (`disk` FAIL or WARN). Empty the Trash, delete large files in Downloads, check Apple menu > About This
Mac > More Info > Storage. `hera artifact gc` shows what HERA could remove; `hera artifact gc --apply` removes it.
Local models take 5-10 GB each.
