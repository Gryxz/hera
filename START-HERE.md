# Start here: HERA with your own local model

HERA is a coding-agent runner that is strict about safety. A model writes code changes. Checks that **you**
approved decide whether a change is done, and the model never grades its own work. These steps connect HERA to
a model running on your own computer (for example Qwen through Ollama or LM Studio). It needs no API key and
costs nothing.

**Honest status:** HERA has about 4,900 automated tests, most run against stand-in model servers. First real run
(2026-11-24): a 16 GB M1 Pro Mac with Qwen3.5-9B-OptiQ-4bit on `mlx_lm.server` passed `hera providers check default
--full` (5/5) and the toy pilot task (`examples/pilot`, first attempt, $0). Ollama, LM Studio, llama.cpp and the
Linux and Windows paths are still untested with real models. If your first check fails, see "If something goes
wrong" at the bottom and send the report.

---

## 1. What you need

- **A Mac with Apple silicon (M1 or later), a Linux computer (Ubuntu, Debian or Fedora), or Windows 10/11.**
  On Windows, setup turns on WSL2 (a Linux inside Windows) for you. HERA itself runs inside it.
- **Your model running in a local server**, with its OpenAI-compatible API turned on:
  - Ollama: on by default, port 11434.
  - LM Studio: start the server in the Developer tab, port 1234.
  - llama.cpp `llama-server`: port 8080.
  - MLX `mlx_lm.server`: port 8080.
- Python and git are checked by setup, and it offers to install them if they are missing (see the box below).

**Setup scripts:** `setup-mac.sh` has been run on one real Mac (M1 Pro, macOS 26). The **Windows and Fedora**
scripts have only been tested with stand-ins and were never run for real. Ubuntu/Debian Linux was exercised more, but also without real installs.
If a step fails, run `hera doctor --report` and send the file.

## 2. Install HERA (one command)

Unzip so you get a folder called `hera` in your home folder. Keep the folder's path simple: letters, digits,
`.`, `_`, `-` and spaces only.

| Your computer | Do this |
| --- | --- |
| **Mac** | Open Terminal, then run `cd ~/hera && ./scripts/setup-mac.sh` |
| **Linux** | Open Terminal, then run `cd ~/hera && ./scripts/setup-linux.sh` |
| **Windows** | Double-click `Setup-Windows.cmd` in the `hera` folder. It must be run **twice**: the first time installs WSL2 and asks you to restart Windows. After the restart, open **Ubuntu** from the Start menu once and pick a username and password, then double-click `Setup-Windows.cmd` again. |

Each step shows a tick or a cross. A cross comes with a `Fix:` line to copy and run. Running it again is always safe.
Details: `docs/SETUP-MAC.md`, `docs/SETUP-LINUX.md`, `docs/SETUP-WINDOWS.md`.

> **What setup installs and what it never does**
>
> - **A short, fixed list per computer, nothing else.** Linux: `python3`, `python3-venv`, `git`, `bubblewrap`
>   (Fedora: `python3`, `git`, `bubblewrap`). Mac: Apple's command-line developer tools, and Python 3.12. Windows:
>   WSL2 and Ubuntu. Nothing can add to the list.
> - **It shows you first and asks once.** It prints the exact commands, then asks `Install these now? [y/N]`.
>   The default is **No**. With no answer and no terminal, nothing is installed.
> - **Your password goes to your system, not to HERA.** Linux asks for it through `sudo`. HERA never reads or stores it.
> - **It never installs Homebrew, Ollama, LM Studio or any model.** If you need one, it prints the official
>   web page for you to use.
> - **It never downloads something and runs it** (no `curl | sh`).
> - **It never weakens your computer.** No security, firewall or AppArmor settings are changed.
> - **`--check-only` changes nothing.** It only reports what is missing and the commands it would run
>   (Windows: `-CheckOnly`).
> - **`--no-install` never installs system tools** (Xcode tools, Python or system packages). It reports problems
>   and prints the fix, like older versions did. HERA itself is still installed into `.venv`.
>   (Windows: `-NoInstall`.)

When setup finishes it runs `hera doctor`, and then offers a `hera` shortcut. `hera doctor` sorts every check into
**Needs fixing**, **Worth a look** and **Good**. A couple of "Worth a look" lines are normal before a model is connected.

## 3. Connect your model (about 2 minutes)

Start your model server (Ollama or LM Studio) first. Setup starts this step for you when you have no settings
yet. To run it yourself any time:

```
hera setup
```

It looks on your own computer for a model server, lists the models it finds, you pick one, and it writes your
settings. Nothing leaves your computer. No server found? It tells you how to start Ollama or LM Studio.
No `hera` command in this window? Use `~/hera/.venv/bin/hera setup`. (On Windows, run it inside Ubuntu.)

Then check the connection:

```
hera providers check default
```

It should print `reply: ...` and a capabilities list with `plain reply  pass`.
For a deeper test (four tiny calls, including a tool call): `hera providers check default --full`.

**Qwen and "thinking":** if the check says `thinking absent  fail`, your server has Qwen's thinking mode on. Turn
it off in your server's settings (look for "thinking" or "reasoning"). Long thinking uses up HERA's token budget.

**Windows with Ollama or LM Studio installed on Windows itself:** setup will not find it from inside Ubuntu.
Read `docs/SETUP-WINDOWS.md`, section "Your model server and WSL2".

## 4. Try it

**Free rehearsal** (no model, no cost, uses a scratch folder):
```
cd ~/hera && bash examples/pilot/offline_check.sh
```
You should see `verdict: PASS` for a correct change, then `verdict: OVERFIT` for one that only fakes passing.
That second result is HERA catching a cheat.

For a sandboxed rehearsal that also exercises `hera run`, see the [Dot workflow](examples/dot/README.md).

**A real task:** follow `docs/PILOT.md`, Part C. In short:
1. Write the requirements and checks (copy `examples/pilot/`).
2. `hera summary import` and `hera summary approve`.
3. `hera checks freeze`.
4. `hera run --task NAME --checkset HASH --arm hera --objective "..."`.
5. Read the change and record your opinion with `hera task judge`.

Writing good checks is the real work, and HERA deliberately leaves that to a person.

A local model is free and keeps your code on your computer, so private repositories are fine. Your repo stays private
by default.

## Mac with MLX (`mlx_lm.server`): three things that bite

- **The model list is the cache, not the loaded model.** `mlx_lm.server` loads whichever model a request names, and
  `/v1/models` lists every model in your Hugging Face cache. Pick the one you want in `hera setup`, and keep `model =` in
  `~/.hera/hera.toml` equal to it. A model that is not tuned for tool calls (for example Qwen2.5-Coder) answers the
  tool check in plain text and fails `tool call round trip`; Qwen3.5-9B passes it.
- **Command not found after setup?** Setup only adds the `hera` shortcut when you say yes. To get it without editing
  `~/.zshrc`: `ln -sf ~/hera/.venv/bin/hera ~/.local/bin/hera` (use your own folder path; `~/.local/bin` must be on PATH).
- **Pasting long commands:** if your Terminal wraps a long command into two lines, it will break at the wrap. Put it in a
  small `.sh` file and run that instead.

## 5. If something goes wrong

| What you see | What to do |
| --- | --- |
| `error: provider failed` | Your model server isn't running, or the port in `url` is wrong. Start the server and check again |
| `model not found` | `model = "..."` must match your server's list exactly |
| `hera: command not found` | Use `~/hera/.venv/bin/hera`, or run `source ~/hera/.venv/bin/activate` |
| `sandbox` FAIL in `hera doctor` (Linux) | Run `./scripts/setup-linux.sh`; if it says the sandbox is blocked, see `docs/TROUBLESHOOTING.md` |
| Setup says the folder path is not safe | Move the folder to `~/hera` (letters, digits, `.`, `_`, `-`, spaces only) and run setup again |
| `hera setup` found no model server | Start Ollama or LM Studio's server, load a model, run `hera setup` again |
| Anything else | Run `hera doctor --report` and send the file it writes (it never contains keys or passwords), plus the output of `hera providers check default --full` |

More: `docs/TROUBLESHOOTING.md`. How it all works: `README.md`. For whoever develops HERA next: `docs/HANDOVER-NEXT.md`.

## Appendix: set up by hand (only if `hera setup` does not work for you)

Install Python 3.11 or newer and git yourself, then in the `hera` folder:

```
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/hera init
cp ~/hera/config/hera.local-model.example.toml ~/.hera/hera.toml
nano ~/.hera/hera.toml
```

In the file, change two things, both marked `CHANGE`:

1. **`model = "..."`**: your model's exact name as your server lists it (Ollama: `ollama list`; any server:
   `curl http://127.0.0.1:PORT/v1/models`).
2. **The `url` and `dialect` pair** for your server. Ollama is already filled in. For another server, put a `#`
   in front of the Ollama pair and remove the `#` from yours.

Save with **Ctrl+O**, then **Enter**. Leave with **Ctrl+X**. Then run `.venv/bin/hera doctor`.
On Linux, also install bubblewrap (`sudo apt install bubblewrap`). To type `hera` instead of the full path, run
`source ~/hera/.venv/bin/activate` in each Terminal window.
