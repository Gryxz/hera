# Hardware check (gate G2): the Mac and the Windows PC

Plain steps. Run them in order on **each machine**, copy what you see into the form at the bottom, and send the
form back. Nothing here changes your machine except installing HERA into its own folder.

**How to read this page**

- "Good result" says what you should see. If you see something else, do not fix it. Copy the exact text into the form
  and carry on to the next step.
- A step marked **after E0** needs a part of HERA that is not built yet. Skip it for now and leave the form field as
  "not yet". Come back when you are told E0 is merged.
- Never paste an API key into the form or into any chat.

**Which window**

- **Mac:** the Terminal app.
- **Windows PC:** two windows. "PowerShell" (the Windows one) for Part 1, and "Ubuntu" (the WSL2 window, from the Start
  menu) for everything else. Do not run `hera` from PowerShell.

---

## Part 1. Windows PC only, in PowerShell

### 1.1 Windows version (must be Windows 11 22H2 or later)

```
cmd /c ver
```

Good result: `Microsoft Windows [Version 10.0.22621.xxxx]` or a higher third number. **22621 or higher means 22H2 or
later. 22000 means Windows 11 21H2: too old.** Also run:

```
winver
```

A small window opens: it says "Windows 11" and a "Version" (22H2, 23H2, 24H2 or later is good). Close it.

### 1.2 WSL2 is installed and is version 2

```
wsl --version
wsl -l -v
```

Good result: the first prints a "WSL version" line; the second lists `Ubuntu` with VERSION `2`. If there is no Ubuntu,
run `wsl --install -d Ubuntu`, restart when asked, open "Ubuntu" once and make a user name and password.

### 1.3 The graphics card (needs the NVIDIA Windows driver)

```
nvidia-smi
```

Good result: a table with the card name (for example "GeForce RTX ...") and its memory in MiB. Note the name, the
total memory, and the "Driver Version".

---

## Part 2. Both machines: set up HERA

Mac: Terminal. Windows PC: the **Ubuntu** window. In Ubuntu, first run (once):

```
sudo apt update && sudo apt install -y git python3 python3-venv bubblewrap openssl
```

Good result: it finishes without the word "error". It asks for your Ubuntu password.

### 2.1 Python and git

```
python3 --version
git --version
```

Good result: Python 3.11 or higher (3.12 or 3.13 is fine) and a git version line. On the Mac, if it offers to install
developer tools, accept, then run it again.

### 2.2 Download and install HERA

```
git clone https://github.com/Gryxz/hera && cd hera && python3 -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```

Good result: lots of lines, ending with `Successfully installed hera-0.1.0.dev0 ...`, and your prompt starts with
`(.venv)`. (If the repository is private, the developer gives you a copy instead.) In every new window, run
`cd hera && . .venv/bin/activate` before any `hera` command.

### 2.3 Check the command exists

```
hera --help
```

Good result: a list of commands including `doctor`, `host`, `providers`. Then:

```
hera init
```

Good result: `initialised /Users/<you>/.hera` (Mac) or `initialised /home/<you>/.hera` (Ubuntu).

---

## Part 3. Both machines: the checks

### 3.1 `openssl`

```
openssl version
```

Good result: one line starting `OpenSSL 3.` or, on a Mac, `LibreSSL 3.` or `LibreSSL 2.`. Both are fine. "command not
found" is the finding; write it down. (It is needed later to make the worker certificates.)

### 3.2 `hera doctor`

```
hera doctor
```

Good result: lines starting `OK` for os, python, git and **sandbox**, ending `READY` (the store and provider lines may
say `WARN` until you finish setup; that is fine). A `FAIL` line is the finding. Copy the whole output.

- Mac: expect `sandbox` to say `sandbox-exec`.
- Ubuntu: expect `sandbox` to say `bwrap`. If it says it is unavailable, copy the line and its `fix:` line; do not
  try the fix yet.

### 3.3 The capability probe (what the machine can do)

```
python -m hera.capability
```

Good result: a short table: os, arch, cpu, ram, gpus, backends, runtimes. Then:

```
python -m hera.capability --json
```

Copy the whole JSON into the form. Things to look for:

- Mac: `arch` is `arm64`, `unified_memory` is true, `ram_total_gb` is about 16, `backends` contains `metal`.
- Ubuntu on the PC: `wsl2` is true, and `gpus` shows the NVIDIA card with its memory, `backends` contains `cuda`.
  `null` or `unknown` for the GPU means the probe could not see it; copy the `unknown` reasons.

### 3.4 Memory right now (Mac only, for the 9.0 GB limit)

Close big apps first, then:

```
vm_stat | head -5
sysctl -n hw.memsize
```

Good result: two outputs. Copy both. (Later runs use a 9.0 GB limit for the local model; this tells us how much is
really free.)

### 3.5 The local model runtimes

```
hera host runtimes
```

Good result: one line per runtime (MLX, llama.cpp, Ollama, vLLM, external) saying available, "not installed" or
"incompatible". "Not installed" for all is normal today. Copy the output.

### 3.6 `hera host check` (only if you already have a local model server running)

Skip this step if you have no local model server yet; write "no server" in the form. If you do have one set up in
`~/.hera/hera.toml` under `[local_model]`:

```
hera host check
```

Good result: it lists the model, then reports chat, tool call, max tokens and thinking-off as passing. Copy it all.
Without a server it says it cannot reach one: also a valid result.

### 3.7 `hera probe local` (after E0)

Needs a local model server running. **After E0** (the command does not exist yet):

```
hera probe local
```

Good result: a small JSON with `ok` true, a `response_shape`, and `option_tokens_present`. `option_tokens_present` false
means that server cannot give word probabilities; that is a finding, not a mistake. Copy the JSON.

### 3.8 `hera probe api` (after E0)

Needs your provider key set in this window (see `docs/PILOT.md`, Step 6) and the cost of one tiny call (a fraction of a
cent). **After E0**. The exact destination name comes with E0; use the provider name from `hera providers list`:

```
hera providers list
hera probe api default
```

Good result: `key present: yes` for the first, and for the second a short report of the reply's shape and the cost. If it
says the key variable is not set, it made no call; set the key and run again. Copy the output (never the key).

---

## Part 4. Send back

Fill in the form below for each machine and send it to the developer, plus the full text of 3.2 and 3.3 (JSON).

## Results form (copy this, fill it in, one per machine)

```
MACHINE: Mac / Windows PC (circle one)        DATE:

-- G2 items --
G2.1  Windows version (cmd /c ver) [PC only]:
G2.2  Windows is 22H2 or later (build 22621+)? yes / no [PC only]:
G2.3  WSL version line and Ubuntu VERSION 2? yes / no [PC only]:
G2.4  Graphics card name, memory, driver (nvidia-smi) [PC only]:
G2.5  python3 --version:
G2.6  git --version:
G2.7  hera --help works and hera init worked? yes / no:
G2.8  openssl version:
G2.9  hera doctor: READY / NOT READY. Sandbox line (sandbox-exec or bwrap):
G2.10 hera doctor: any FAIL line (copy it and its fix line):
G2.11 Capability probe: os, arch, ram_total_gb, wsl2:
G2.12 Capability probe: gpus and backends (metal / cuda / none):
G2.13 Capability probe: any "unknown" reasons:
G2.14 Free memory (Mac: vm_stat and hw.memsize output):
G2.15 hera host runtimes (one line per runtime):
G2.16 hera host check: result or "no server":

-- E0 items (leave "not yet" until E0 is merged) --
E0.1  hera probe local: ok (true/false):
E0.2  hera probe local: response_shape:
E0.3  hera probe local: option_tokens_present (true/false):
E0.4  hera providers list: key present yes/no:
E0.5  hera probe api: succeeded? yes / no. Reply shape:
E0.6  hera probe api: cost shown:
E0.7  hera probe api: any error text (no key!):

-- Anything odd (free text) --
```
