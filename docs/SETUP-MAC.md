# Set up HERA on your MacBook (M1)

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
OK   os ...
...
ready: 0 FAIL, 2 WARN
```

A few `WARN` lines at the end are normal until providers are configured. Any `FAIL` or `✗` needs attention.
At the end it asks whether to add a `hera` shortcut. Answer `y` if you want to type just `hera status` in future
Terminal windows; `n` is fine too (the shortcut goes in `~/.zshrc`, or `~/.bash_profile` if your Terminal uses bash) (then use `~/hera/.venv/bin/hera status`).

## 5. If a step shows ✗

1. Copy the command on the `Fix:` line, paste it into Terminal, press Enter.
2. Run `cd ~/hera && ./scripts/setup-mac.sh` again.
3. Still stuck? Run `~/hera/.venv/bin/hera doctor --report` and send the file it creates to the developer.
   More help: [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

The script never installs Homebrew, never asks for your password and never downloads and runs anything unseen.
To only look without changing anything: `./scripts/setup-mac.sh --check-only`.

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
