# Set up HERA on your MacBook (M1)

**Lightly tested:** the full first-time install was never run for real on a fresh Mac yet. Only
`./scripts/setup-mac.sh --check-only` has, on one M1 Pro (macOS 26).
Your first full install is the first real one. If anything looks wrong, send `hera doctor --report`.

You run one command. It shows a tick (✓) or a cross (✗) for each step. If a step shows ✗, the line under it that starts
with `Fix:` is the exact command to copy and run.

## 1. Open Terminal

Press Cmd+Space, type `Terminal`, press Enter. (If you ever changed Terminal's settings to "Open using Rosetta", change
it back; the script will tell you if so.)

## 2. Put the code on your Mac

You were sent a file called `hera-full.bundle`. Save it in your Downloads folder, then paste this in Terminal:

```
git clone -b integration ~/Downloads/hera-full.bundle ~/hera
```

If macOS asks whether Terminal may access your Downloads folder, click Allow.
If a folder `~/hera` already exists, do not clone again: use the update step in section 6 instead.

If your Mac says it needs "developer tools", click Install, wait for it to finish, then paste the line again.

## 3. Run the setup

```
cd ~/hera && ./scripts/setup-mac.sh
```

Setup checks for two things and, if one is missing, **shows the exact command and asks once** (`[y/N]`, default No):

- **Xcode command line tools** (they include git). After your yes it runs `xcode-select --install`. Apple opens
  a window: click **Install**, wait, then run the setup command again.
- **Python 3.11 or newer.** If Homebrew is already on your Mac, after your yes it runs `brew install python@3.12`.
  If not, it **opens the python.org download page**: download the macOS installer there, run it (it asks for your
  password), then run the setup command again. Setup does not install Homebrew and does not download Python itself.

It takes a few minutes the first time (the install step alone can take several minutes while it says
"Installing HERA..."; that is normal, wait for it) and a few seconds after that. Running it again is always safe.

## 4. What "good" looks like

```
✓ Apple Silicon Mac, native Terminal
✓ Developer tools and git 2.39
✓ Python 3.12 (/opt/homebrew/bin/python3.12)
✓ HERA installed in /Users/you/hera/.venv
✓ HERA home created (/Users/you/.hera)

hera doctor
Worth a look (2)
  WARN  provider ...
  WARN  local_model ...

Good (12)
  OK    os ...
  ...

ready: 0 FAIL, 2 WARN (...)
HERA is ready (2 worth a look)
```

A few `WARN` lines under "Worth a look" are normal until providers are configured. Any `FAIL` or `✗` needs attention.

When setup ends and you have no settings yet, it runs `hera setup` to connect your local model (Ollama, LM Studio,
or on Apple Silicon `mlx_lm.server` on port 8080). You can also run `~/hera/.venv/bin/hera setup` any time.

At the end it asks whether to add a `hera` shortcut. Answer `y` if you want to type just `hera status` in future
Terminal windows; `n` is fine too, then use `~/hera/.venv/bin/hera status`. (The shortcut goes in `~/.zshrc`, or
`~/.bash_profile` if your Terminal uses bash.)

## 5. If a step shows ✗

1. Copy the command on the `Fix:` line, paste it into Terminal, press Enter.
2. Run `cd ~/hera && ./scripts/setup-mac.sh` again.
3. Still stuck? Run `~/hera/.venv/bin/hera doctor --report` and send the file it creates to the developer.
   More help: [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

The script never installs Homebrew, Ollama, LM Studio, MLX or models, never uses `sudo` and never downloads and runs
anything. To only look without changing anything: `./scripts/setup-mac.sh --check-only`. To never install Xcode tools or
Python (HERA itself still goes into `.venv`; use `--check-only` to change nothing): `./scripts/setup-mac.sh --no-install`.

## 6. Updating when you get a new bundle

Save the new file in Downloads (same name is fine), then:

```
cd ~/hera && ./scripts/update-from-bundle.sh ~/Downloads/hera-full.bundle
```

It checks the file, updates the code, reinstalls and runs the doctor. If it says you have local changes, run
`git status` and send the developer the output; do not delete anything.

## 7. The hardware check form (gate G2)

After setup works, continue with Part 3 onward of [HARDWARE_CHECK.md](HARDWARE_CHECK.md) (Part 2 there is what this
script already did for you) and fill in its results form.
