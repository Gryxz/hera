# Start here: HERA with your own local model

HERA is a coding-agent runner that is strict about safety. A model writes code changes. Checks that **you**
approved decide whether a change is done, and the model never grades its own work. These steps connect HERA to
a model running on your own computer (for example Qwen through Ollama or LM Studio). It needs no API key and
costs nothing.

**Honest status:** HERA has about 3,950 automated tests, all run against stand-in model servers. It has **not yet
been run against a real model**. The settings in step 3 were checked against HERA's stand-in OpenAI-style server.
If your first check fails, see "If something goes wrong" at the bottom and send the report.

---

## 1. What you need

- **A Mac with Apple silicon (M1 or later), or Linux.** On Windows, use WSL2 (Ubuntu) and follow the Linux steps
  inside it. Native Windows can't run tasks.
- **Python 3.11 or newer, and git.**
  - Mac: `brew install python@3.12`, or the installer from python.org. git comes with Xcode command-line tools: `xcode-select --install`.
  - Linux: your package manager.
- **Linux only:** `bubblewrap`, the sandbox HERA runs code in (`sudo apt install bubblewrap`). Macs have one built in.
- **Your model running in a local server**, with its OpenAI-compatible API turned on:
  - Ollama: on by default, port 11434.
  - LM Studio: start the server in the Developer tab, port 1234.
  - llama.cpp `llama-server`: port 8080.
  - MLX `mlx_lm.server`: port 8080.

## 2. Install HERA

Unzip so you get a folder called `hera` in your home folder, then open Terminal:

**Mac:**
```
cd ~/hera && bash scripts/setup-mac.sh
```
It shows a ✓ or ✗ for each step. A ✗ comes with a `Fix:` line to copy and run. Running it again is always safe.

**Linux / WSL2:**
```
cd ~/hera
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/hera init
.venv/bin/hera doctor
```

Then, so you can type `hera` instead of the full path, run this in each Terminal window:
`source ~/hera/.venv/bin/activate`. On a Mac, setup offers a permanent shortcut instead.

`hera doctor` sorts every check into **Needs fixing**, **Worth a look** and **Good**, with a fix for each problem.
A couple of "Worth a look" lines are normal before a model is connected.

## 3. Connect your model (about 5 minutes)

```
cp ~/hera/config/hera.local-model.example.toml ~/.hera/hera.toml
nano ~/.hera/hera.toml
```

Change two things, both marked `CHANGE` in the file:

1. **`model = "..."`**: your model's exact name as your server lists it.
    - Ollama: `ollama list`.
    - Any server: `curl http://127.0.0.1:PORT/v1/models`.
2. **The `url` and `dialect` pair** for your server. Ollama is already filled in. For another server, put a `#` in front of the Ollama pair and remove the `#` from yours.

Save with **Ctrl+O**, then **Enter**. Leave with **Ctrl+X**. Then, with your model server running:

```
hera providers list
hera providers check default
```

The first line should say `default  kind=openai_compat  tier=local  host=127.0.0.1  key present: n/a (local)`.
The check should print `reply: ...` and a capabilities list with `plain reply  pass`.
For a deeper test (four tiny calls, including a tool call): `hera providers check default --full`.

**Qwen and "thinking":** if the check says `thinking absent  fail`, your server has Qwen's thinking mode on. Turn
it off in your server's settings (look for "thinking" or "reasoning"). Long thinking uses up HERA's token budget.

## 4. Try it

**Free rehearsal** (no model, no cost, uses a scratch folder):
```
cd ~/hera && bash examples/pilot/offline_check.sh
```
You should see `verdict: PASS` for a correct change, then `verdict: OVERFIT` for one that only fakes passing.
That second result is HERA catching a cheat.

**A real task:** follow `docs/PILOT.md`, Part C. In short:
1. Write the requirements and checks (copy `examples/pilot/`).
2. `hera summary import` and `hera summary approve`.
3. `hera checks freeze`.
4. `hera run --task NAME --checkset HASH --arm hera --objective "..."`.
5. Read the change and record your opinion with `hera task judge`.

Writing good checks is the real work, and HERA deliberately leaves that to a person.

A local model is free and keeps your code on your computer, so private repositories are fine. Your repo stays private
by default.

## 5. If something goes wrong

| What you see | What to do |
| --- | --- |
| `error: provider failed` | Your model server isn't running, or the port in `url` is wrong. Start the server and check again |
| `model not found` | `model = "..."` must match your server's list exactly |
| `hera: command not found` | Use `~/hera/.venv/bin/hera`, or run `source ~/hera/.venv/bin/activate` |
| `sandbox` FAIL in `hera doctor` (Linux) | Install bubblewrap; the fix line gives the exact command |
| Anything else | Run `hera doctor --report` and send the file it writes (it never contains keys or passwords), plus the output of `hera providers check default --full` |

More: `docs/TROUBLESHOOTING.md`. How it all works: `README.md`. For whoever develops HERA next: `docs/HANDOVER-NEXT.md`.
