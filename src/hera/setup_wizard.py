"""``hera setup``: the first-run wizard, and the backend a GUI drives with ``--json``.

Steps (the same as the GUI's): 1 check this computer (``doctor.collect``), 2 choose the AI (a model
server already running on this computer, or a cloud provider), 3 spending limits, 4 privacy (explained,
never loosened: policy.toml is never written), 5 another computer (a pointer only), 6 write hera.toml,
7 run doctor.

Rules this module keeps:

- Plain ``input()``, no terminal UI. Every answer also has a flag; ``--json`` never prompts and prints one
  JSON object. No terminal and no ``--ai`` flag: exit 2 with a one-line hint (it never waits for input).
- The only network use is ``modelhost.list_loopback_models``: ``GET /v1/models`` on 127.0.0.1.
- Names a server lists are untrusted: only names matching ``MODEL_NAME`` are shown or written, a refused
  name is counted, never printed. No answer is ever echoed back raw.
- Cloud: only the NAME of the key's environment variable is written (``key_env``). The key is never asked
  for; an answer shaped like a key is refused at every prompt and appears in no file and no output.
  Setup makes no paid call.
- hera.toml is written by hand (stdlib has no TOML writer) from validated values, proved to load with
  ``config.load`` before it replaces anything, written to a temporary file and renamed. An existing file
  is replaced only after a yes (or ``--overwrite``) and is kept as a ``.bak`` copy first.
- ``--check-only`` writes nothing at all.

Exit codes: 0 done, 1 could not finish (nothing found, refused, native Windows), 2 usage (missing or
unusable answers, no terminal).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

from . import compat, paths

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
MAX_TRIES = 3
PROBE_TIMEOUT_S = 1.5
# (port, server, dialect): the default ports of the servers the owner is most likely to run. 8080 is
# llama.cpp's llama-server and also MLX's mlx_lm.server: on an Apple Silicon Mac it is taken to be MLX
# unless `ps` shows llama-server on it.
PROBE_PORTS = ((11434, "Ollama", "ollama"), (1234, "LM Studio", "openai_generic"),
               (8080, "llama.cpp or MLX", "llamacpp"))
CUSTOM_PORT_DIALECT = "openai_generic"
# Strict allowlist for a model name (from a server or typed): ASCII letters, digits and . _ : / + -
# only, first character a letter, digit or "/" (never "-"), at most 200 characters.
MODEL_NAME = re.compile(r"[A-Za-z0-9/][A-Za-z0-9._:/+\-]{0,199}")
KEY_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
DEFAULT_BUDGET = (3.0, 4.0, 45.0)              # per task, per day, per month (config.Budget's defaults)
MAX_USD = 1_000_000.0
CLOUD = {   # provider id -> what is written; the key itself never is
    "anthropic": {"label": "Anthropic (Claude)", "kind": "anthropic", "url": "https://api.anthropic.com/v1/messages",
                  "dialect": "", "key_env": "ANTHROPIC_API_KEY", "headers": (("anthropic-version", "2023-06-01"),)},
    "openai": {"label": "OpenAI", "kind": "openai_compat", "url": "https://api.openai.com/v1/chat/completions",
               "dialect": "openai", "key_env": "OPENAI_API_KEY", "headers": ()},
    "openrouter": {"label": "OpenRouter", "kind": "openai_compat",
                   "url": "https://openrouter.ai/api/v1/chat/completions", "dialect": "openrouter",
                   "key_env": "OPENROUTER_API_KEY", "headers": ()},
    "grok": {"label": "xAI Grok", "kind": "grok", "url": "", "dialect": "", "key_env": "XAI_API_KEY", "headers": ()},
}

NO_TERMINAL_HINT = ("hera setup needs a terminal to ask its questions; without one give the answers as flags, "
                    "e.g. `hera setup --ai local --model NAME` (see `hera setup --help`)")
WINDOWS_MESSAGE = ("hera setup does not run on native Windows. HERA runs inside WSL2 (Windows Subsystem for "
                   "Linux): in PowerShell run `wsl --install -d Ubuntu`, restart, then install HERA in the "
                   "Ubuntu window and run `hera setup` there (see docs/COMPATIBILITY.md). Nothing was written.")
KEY_REFUSED = ("That looks like an API key. HERA never asks for a key and never stores one; it was not "
               "kept. Answer the question asked.")
PRIVACY_TEXT = (
    "4. Privacy (nothing to choose here)\n"
    "   HERA is default-deny: anything unlabelled or uncertain is blocked. Public code may go to any\n"
    "   provider; personal or proprietary code needs your approval for that exact content and destination;\n"
    "   sensitive code never leaves. A model on this computer (127.0.0.1) gets your code without it\n"
    "   leaving the machine. Setup changes none of this and never writes policy.toml (README \"Rules\",\n"
    "   config/policy.example.toml).")
WORKER_TEXT = (
    "5. Another computer (optional, later)\n"
    "   HERA can send independent jobs to a second computer you own. That needs a private network and\n"
    "   certificates, so it is not part of setup: see docs/DHCA.md and `hera worker add --help`.")


class _Refused(ValueError):
    """An answer was not usable. Its message is fixed text written here; it never holds the answer."""


GENERIC_REFUSED = "That answer cannot be used."
ARGS_REFUSED = ("an argument was not understood (it is not shown, in case it was a key); "
                "see `hera setup --help`")


def _shown(e: ValueError) -> str:
    return str(e) if isinstance(e, _Refused) else GENERIC_REFUSED


class _Abort(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ---- validation (every message is fixed text: an answer is never echoed) ----------------------------------
_RANDOM_RUN = re.compile(r"[A-Za-z0-9+/=]{32,}")     # no "-" or "_": long model names have those


def looks_like_key(text: str) -> bool:
    """Shaped like a known provider key (doctor's report filter), or a run of 32+ letters and digits
    with no separator that looks random (doctor's entropy rule). Hyphenated model names such as
    ``mistral-small-24b-instruct-2501-q4_k_m`` are not keys."""
    from . import doctor
    if doctor._KEY_SHAPES.search(text):
        return True
    return any(doctor._high_entropy(m) == doctor.HIDDEN for m in _RANDOM_RUN.finditer(text))


# Ollama's local API also lists CLOUD models, whose inference runs on Ollama's servers: the tag `:cloud`
# (docs.ollama.com/cloud/models: `gemma4:cloud`) or a tag ending in `-cloud` (ollama.com/blog/cloud-models:
# `gpt-oss:120b-cloud`). A provider written with local = true skips the privacy gate, so any name with
# "cloud" as a separate word is refused in the local path, whatever server lists it (fail closed).
_CLOUD_WORD = re.compile(r"(?<![A-Za-z0-9])cloud(?![A-Za-z0-9])", re.IGNORECASE)   # any non-alnum separates
CLOUD_MODEL_NOTE = ("left out: names marked `cloud` (Ollama's `:cloud` / `-cloud` models) run on someone "
                    "else's servers, so HERA will not treat them as a model on this computer")


def is_cloud_model(name: str) -> bool:
    return _CLOUD_WORD.search(name) is not None


def valid_model_name(name) -> bool:
    return isinstance(name, str) and MODEL_NAME.fullmatch(name) is not None and not looks_like_key(name)


def _parse_model(raw: str) -> str:
    if not valid_model_name(raw):
        raise _Refused("A model name may only use letters, digits and . _ : / + - (at most 200).")
    return raw


def _parse_key_env(raw: str) -> str:
    if looks_like_key(raw):
        raise _Refused(KEY_REFUSED)
    if KEY_ENV_NAME.fullmatch(raw) is None:
        raise _Refused("Type the NAME of an environment variable: capital letters, digits and _, "
                         "for example ANTHROPIC_API_KEY.")
    return raw


def _parse_usd(raw: str) -> float:
    try:
        v = float(raw.strip().lstrip("$").strip())
    except ValueError:
        raise _Refused("Type an amount in US dollars, for example 5 or 4.50.") from None
    if not math.isfinite(v) or v <= 0 or v > MAX_USD:
        raise _Refused("The amount must be above 0 and at most 1000000.")
    return v


def _parse_port(raw: str) -> int:
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 5) or not 1 <= int(raw) <= 65535:
        raise _Refused("A port is a whole number from 1 to 65535.")
    return int(raw)


def _parse_choice(options: dict):
    def parse(raw: str):
        key = raw.strip().lower()
        if key in options:
            return options[key]
        raise _Refused(f"Answer one of: {', '.join(k for k in options if k.isdigit()) or ', '.join(options)}.")
    return parse


def _parse_model_choice(models: list):
    """A menu number first (it is what the prompt asks for), then the exact name, then a name that differs only
    in case, when exactly one does."""
    numbers = {str(i): m for i, m in enumerate(models, 1)}

    def parse(raw: str):
        key = raw.strip()
        if key in numbers:
            return numbers[key]
        if key in models:
            return key
        twins = [m for m in models if m.lower() == key.lower()]
        if len(twins) == 1:
            return twins[0]
        raise _Refused(f"Answer one of: {', '.join(numbers)}.")
    return parse


def _parse_yes_no(raw: str) -> bool:
    key = raw.strip().lower()
    if key in ("y", "yes"):
        return True
    if key in ("n", "no"):
        return False
    raise _Refused("Answer y or n.")


# ---- talking to the person --------------------------------------------------------------------------------
class _IO:
    def __init__(self, *, interactive: bool, as_json: bool, input_fn, out):
        self.interactive, self.as_json, self._input, self._out = interactive, as_json, input_fn, out

    def say(self, text: str = "") -> None:
        if not self.as_json:
            print(text, file=self._out)

    def ask(self, prompt: str, parse, default=None):
        """Ask until an answer parses (at most MAX_TRIES). Empty = ``default`` when there is one."""
        if not self.interactive:
            raise _Abort(EXIT_USAGE, NO_TERMINAL_HINT)
        for _ in range(MAX_TRIES):
            try:
                raw = self._input(prompt + " ")
            except EOFError:
                raise _Abort(EXIT_USAGE, "stopped: no answer, nothing was written") from None
            raw = raw.strip()
            if raw == "" and default is not None:
                return default
            if looks_like_key(raw):
                self.say(KEY_REFUSED)
                continue
            try:
                return parse(raw)
            except ValueError as e:
                self.say(_shown(e))
        raise _Abort(EXIT_USAGE, "stopped after answers HERA could not use; nothing was written")


def _flag(value, parse, name: str):
    """A flag's value through the same checks as a typed answer (refused values are not echoed)."""
    if value is None:
        return None
    if looks_like_key(value) and parse is not _parse_key_env:
        raise _Abort(EXIT_USAGE, f"{name}: {KEY_REFUSED}")
    try:
        return parse(value)
    except ValueError as e:
        raise _Abort(EXIT_USAGE, f"{name}: {_shown(e)}") from None


# ---- writing hera.toml ------------------------------------------------------------------------------------
def _q(value: str) -> str:
    """A TOML basic string. Values are allowlisted before they get here; anything that is not printable
    ASCII is refused rather than escaped, and quote and backslash are escaped all the same."""
    if not isinstance(value, str) or not all(0x20 <= ord(c) < 0x7F for c in value):
        raise ValueError("refusing to write a value that is not printable ASCII")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _n(value: float) -> str:
    v = float(value)
    if not math.isfinite(v) or v < 0:
        raise ValueError("refusing to write a number that is not finite and at least 0")
    return repr(v)


def _budget_block(budget) -> str:
    t, d, m = budget
    return (f"[budget]                       # caps for paid models; a local model costs $0 and is exempt\n"
            f"per_task_usd = {_n(t)}\nper_day_usd = {_n(d)}\nper_month_usd = {_n(m)}\n"
            "month_reserve_fraction = 0.10  # share of the monthly cap kept unspent: automatic sends stop at "
            "(1 - fraction) * per_month_usd\nstrong_tier_max_share = 0.35\n")


_COMMON_TAIL = ("[recovery]\nmax_retries = 2\nmax_candidates_per_tier = 2\nmax_turns = 30\nmax_tokens = 4096\n\n"
                "# HERA asks the local model for thinking off on every request and refuses a prompt larger\n"
                "# than max_context_tokens. Some servers you start yourself ignore that request; if replies\n"
                "# still show thinking, turn it off there too, for example\n"
                "#   mlx_lm.server ... --chat-template-args '{\"enable_thinking\":false}'\n"
                "[local_model]\nmax_context_tokens = 12000\n"
                "enable_thinking = false        # Qwen \"thinks\" by default; HERA wants short, direct replies\n")


def thinking_hint(dialect: str) -> str:
    """How to start a server you run yourself with thinking off ('' when HERA knows no switch for it).
    HERA asks for thinking off in each request, but a server may ignore that request."""
    if dialect == "mlx_lm":
        return ("   HERA asks for thinking off in each request. If replies still show thinking, start "
                "mlx_lm.server with --chat-template-args '{\"enable_thinking\":false}'.")
    if dialect == "llamacpp":
        return ("   HERA asks for thinking off in each request. If replies still show thinking, start "
                "llama-server with --reasoning off.")
    return ""


def render_local(model: str, port: int, dialect: str, budget) -> str:
    """hera.toml for one model served on this computer: config/hera.local-model.example.toml with the
    model, url, dialect and the three budget numbers filled in."""
    from .modelhost import loopback_url
    if is_cloud_model(model):                              # never local = true for a cloud model
        raise ValueError("refusing to write a cloud model as a model on this computer")
    return ("# HERA settings written by `hera setup`: ONE model running on this computer, no API key, no cost.\n"
            "# Run `hera setup` again to change them (the old file is kept as a .bak copy).\n\n"
            + _budget_block(budget) +
            "\n[prices]\nas_of = \"2026-11-23\"\n\n"
            "[prices.tiers.local]           # free\ninput = 0.0\noutput = 0.0\ncache_read = 0.0\ncache_write = 0.0\n\n"
            + _COMMON_TAIL +
            "\n# The model HERA uses for the work. It is named \"default\" so HERA picks it for every task.\n"
            "[providers.default]\nkind = \"openai_compat\"\nlocal = true\ntier = \"local\"\n"
            f"model = {_q(model)}\nurl = {_q(loopback_url(port, '/v1/chat/completions'))}\n"
            f"dialect = {_q(dialect)}\n")


def render_cloud(provider: str, model: str, key_env: str, budget) -> str:
    """hera.toml for one cloud provider. ``key_env`` is the NAME of the variable that holds the key."""
    c = CLOUD[provider]
    lines = ["# HERA settings written by `hera setup`: one cloud model. The API key is NOT in this file:",
             "# key_env names the environment variable that holds it.",
             "# Run `hera setup` again to change them (the old file is kept as a .bak copy).", "",
             _budget_block(budget),
             "[prices]                       # USD per million tokens: first values, check your provider's prices",
             "as_of = \"2026-11-14\"", ""]
    for tier, (i, o, cr, cw) in (("cheap", (0.10, 0.50, 0.01, 0.125)), ("default", (2.00, 10.00, 0.10, 2.50)),
                                 ("strong", (8.00, 40.00, 0.20, 10.00)), ("local", (0.0, 0.0, 0.0, 0.0))):
        lines += [f"[prices.tiers.{tier}]", f"input = {_n(i)}", f"output = {_n(o)}",
                  f"cache_read = {_n(cr)}", f"cache_write = {_n(cw)}", ""]
    lines += [_COMMON_TAIL, f"# {c['label']}. An empty model leaves this provider out until you fill it in.",
              "[providers.default]", f"kind = {_q(c['kind'])}"]
    if c["url"]:
        lines.append(f"url = {_q(c['url'])}")
    lines += [f"model = {_q(model)}", f"key_env = {_q(key_env)}", "tier = \"default\""]
    if c["dialect"]:
        lines.append(f"dialect = {_q(c['dialect'])}")
    if c["headers"]:
        lines.append("extra_headers = { " + ", ".join(f"{_q(k)} = {_q(v)}" for k, v in c["headers"]) + " }")
    return "\n".join(lines) + "\n"


def _backup_path(target: Path) -> Path:
    for i in range(100):
        p = target.with_name(target.name + ".bak" + (f".{i}" if i else ""))
        if not os.path.lexists(p):
            return p
    raise _Abort(EXIT_FAIL, "too many hera.toml.bak copies; remove old ones and run `hera setup` again")


def write_config(target: Path, text: str) -> Path | None:
    """Write ``text`` to a temporary file next to ``target``, prove it loads with ``config.load``, copy an
    existing ``target`` to a new ``.bak`` file, then rename the temporary file over ``target``. Returns
    the backup's path (None when there was no file). The caller has already asked before replacing."""
    from . import config
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".hera.toml.", suffix=".tmp", dir=target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        config.load(tmp)                                   # never put a file in place that HERA cannot read
        backup = None
        if os.path.lexists(target):
            backup = _backup_path(target)
            data = target.read_bytes()
            bfd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(bfd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, target)
        return backup
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


# ---- the steps --------------------------------------------------------------------------------------------
def _summary(checks) -> dict:
    from . import doctor
    return {"counts": doctor.counts(checks), "verdict": doctor.verdict(checks),
            "fail": [{"id": c.id, "summary": c.summary, "fix": c.fix} for c in checks if c.status == doctor.FAIL]}


def _step_computer(io: _IO, result: dict) -> None:
    from . import doctor
    checks = doctor.collect()
    result["computer"] = s = _summary(checks)
    n = s["counts"]
    io.say(f"1. This computer: {n['OK']} good, {n['WARN']} worth a look, {n['FAIL']} to fix")
    for c in s["fail"]:
        io.say(f"   FAIL {c['id']}: {c['summary']}")
    if s["fail"]:
        io.say("   You can still save your settings now; `hera doctor` shows how to fix these.")


def _port_dialect(port: int, dialect: str, ps_output: str | None = None) -> str:
    """Port 8080 on an Apple Silicon Mac is MLX unless ``ps`` shows llama.cpp's llama-server on it."""
    if port != 8080 or not compat.is_apple_silicon():
        return dialect
    return _server_on_port(port, ps_output) or "mlx_lm"


def _nothing_found(ports) -> str:
    where = ", ".join(str(p) for p in ports)
    port_8080 = ("  - MLX (Apple Silicon): `mlx_lm.server --model <model> --port 8080 --chat-template-args "
                 "'{\"enable_thinking\":false}'`. It listens on port 8080.\n" if compat.is_apple_silicon() else
                 "  - llama.cpp: `llama-server -m <model.gguf> --port 8080 --reasoning off`. "
                 "It listens on port 8080.\n")
    return ("No model server answered on this computer (checked 127.0.0.1, port" + ("s " if len(ports) > 1 else " ")
            + where + ").\n"
            "Start one, then run `hera setup` again:\n"
            "  - Ollama (https://ollama.com): open the Ollama app or run `ollama serve`, and get a model with "
            "`ollama pull <model>`. It listens on port 11434.\n"
            "  - LM Studio (https://lmstudio.ai): load a model, then start its local server (in the app, or "
            "`lms server start`). It listens on port 1234.\n"
            + port_8080 +
            "Nothing was written.")


def _ps_output() -> str | None:
    """The command lines of the running processes (``ps``, local only, no network). None when ps fails."""
    import subprocess
    try:
        r = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _runs_mlx_server(tokens: list) -> bool:
    """True when the command line runs mlx_lm.server (``mlx_lm.server``, ``-m mlx_lm.server``, ``mlx_lm
    server``), not when it only mentions it, e.g. in the name of a log file."""
    base = [t.rsplit("/", 1)[-1] for t in tokens]
    runner = bool(base) and (base[0].lower().startswith("python") or base[0] in ("uv", "uvx", "pipx", "env"))
    for i, name in enumerate(base):
        if not (i == 0 or runner or tokens[i - 1] == "-m"):
            continue
        if name == "mlx_lm.server" or (name == "mlx_lm" and tokens[i + 1:i + 2] == ["server"]):
            return True
    return False


def _ps_servers(ps_output: str | None):
    """(kind, opts) per mlx_lm.server or llama-server command line in ``ps_output`` (read from ``ps`` when
    None): kind is "mlx_lm" or "llamacpp"; opts holds --model and --port (default "8080", both servers')."""
    import shlex
    if ps_output is None:
        ps_output = _ps_output()
    for line in (ps_output or "").splitlines():
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        if _runs_mlx_server(tokens):
            kind = "mlx_lm"
        elif any(t.rsplit("/", 1)[-1] == "llama-server" for t in tokens):
            kind = "llamacpp"
        else:
            continue
        opts = {"--model": None, "--port": "8080"}
        for i, tok in enumerate(tokens):
            name, eq, val = tok.partition("=")
            if name in opts:
                opts[name] = val if eq else (tokens[i + 1] if i + 1 < len(tokens) else None)
        yield kind, opts


def _server_on_port(port: int, ps_output: str | None = None) -> str | None:
    """"mlx_lm" or "llamacpp" when ``ps`` shows mlx_lm.server or llama-server on ``port``; None otherwise."""
    return next((kind for kind, opts in _ps_servers(ps_output) if opts["--port"] == str(port)), None)


def _mlx_started_model(port: int, ps_output: str | None = None) -> str | None:
    """The model a running ``mlx_lm.server`` on ``port`` was started with, read from its command line
    (``ps``, local only, no network). None when it cannot tell."""
    return next((opts["--model"] for kind, opts in _ps_servers(ps_output)
                 if kind == "mlx_lm" and opts["--model"] and opts["--port"] == str(port)), None)


def _step_local(args, io: _IO, result: dict, port_flag, model_flag) -> dict | None:
    from . import modelhost
    probes = ((port_flag, "a model server", CUSTOM_PORT_DIALECT),) if port_flag else PROBE_PORTS
    io.say("2. Looking for a model server on this computer (127.0.0.1 only) ...")
    servers = []
    for port, name, dialect in probes:
        try:
            ids = modelhost.list_loopback_models(port, timeout=PROBE_TIMEOUT_S)
        except modelhost.HostError:
            continue
        valid = [i for i in ids if valid_model_name(i)]
        ok = list(dict.fromkeys(i for i in valid if not is_cloud_model(i)))
        d = _port_dialect(port, dialect)
        servers.append({"port": port, "server": name, "dialect": d,
                        "models": ok, "refused_models": len(ids) - len(valid),
                        "cloud_models": len(dict.fromkeys(i for i in valid if is_cloud_model(i)))})
        if d == "mlx_lm":   # mlx_lm.server lists its whole cache: say which model it was started with, if known
            started = _mlx_started_model(port)
            servers[-1]["running"] = started if started in ok else None
    result["servers"] = servers
    if not servers:
        raise _Abort(EXIT_FAIL, _nothing_found([p for p, _, _ in probes]))
    for s in servers:
        io.say(f"   found {s['server']} on port {s['port']}: {len(s['models'])} model(s)"
               + (f" ({s['refused_models']} refused: their names use characters HERA does not accept)"
                  if s["refused_models"] else ""))
        if s["cloud_models"]:
            io.say(f"   {s['cloud_models']} model(s) {CLOUD_MODEL_NOTE}.")
    usable = [s for s in servers if s["models"]]
    cloud_note = (f" Some models were {CLOUD_MODEL_NOTE}; for a cloud model run `hera setup --ai cloud`."
                  if any(s["cloud_models"] for s in servers) else "")
    if not usable:
        raise _Abort(EXIT_FAIL, "The model server lists no model HERA can use. Load or download a model first "
                     "(Ollama: `ollama pull <model>`; LM Studio: load one in the app), then run `hera setup` "
                     "again." + cloud_note + " Nothing was written.")
    if model_flag is not None and is_cloud_model(model_flag):
        raise _Abort(EXIT_USAGE, f"--model: refused, {CLOUD_MODEL_NOTE}; for a cloud model run "
                     "`hera setup --ai cloud`. Nothing was written.")
    if model_flag is not None:
        server = next((s for s in usable if model_flag in s["models"]), None)
        if server is None:
            raise _Abort(EXIT_USAGE, "--model: no server found here lists that model; run `hera setup --json "
                         "--check-only --ai local` to see the names")
        return {"server": server, "model": model_flag}
    if not io.interactive:
        if args.check_only:
            result["needs"] = "model"
            return None
        running = [s["running"] for s in usable if s.get("running")]
        raise _Abort(EXIT_USAGE, "--model is needed: one of " + ", ".join(m for s in usable for m in s["models"])
                     + (" (running: " + ", ".join(running) + ")" if running else ""))
    server = usable[0]
    if len(usable) > 1:
        for i, s in enumerate(usable, 1):
            io.say(f"   {i}) {s['server']} on port {s['port']}")
        server = io.ask(f"Which server? 1-{len(usable)} [1]:",
                        _parse_choice({str(i): s for i, s in enumerate(usable, 1)}), default=usable[0])
    models = server["models"]
    pick, running = 0, None
    if server.get("dialect") == "mlx_lm" and len(models) > 1:
        running = server.get("running")
        if running:
            pick = models.index(running)
            io.say(f"   mlx_lm.server is running {running}; it is the default below.")
        else:
            io.say("   note: mlx_lm.server lists every model in its cache, not only the one it was started with.\n"
                   "         Pick the model you started the server with; a different one may not match.")
    for i, m in enumerate(models, 1):
        io.say(f"   {i}) {m}" + ("  (running)" if m == running else ""))
    model = io.ask(f"Which model? 1-{len(models)} [{pick + 1}]:",
                   _parse_model_choice(models),
                   default=models[pick])
    return {"server": server, "model": model}


def _step_cloud(args, io: _IO, result: dict, model_flag, key_env_flag) -> dict:
    io.say("2. A cloud model. HERA never asks for your API key and never stores it.")
    provider = args.provider
    if provider is not None and provider not in CLOUD:
        raise _Abort(EXIT_USAGE, "--provider: use one of " + ", ".join(CLOUD))
    if provider is None:
        if not io.interactive:
            raise _Abort(EXIT_USAGE, "--provider is needed: one of " + ", ".join(CLOUD))
        ids = list(CLOUD)
        for i, p in enumerate(ids, 1):
            io.say(f"   {i}) {CLOUD[p]['label']}")
        provider = io.ask(f"Which provider? 1-{len(ids)} [1]:",
                          _parse_choice({**{str(i): p for i, p in enumerate(ids, 1)}, **{p: p for p in ids}}),
                          default=ids[0])
    c = CLOUD[provider]
    model = model_flag
    if model is None:
        model = (io.ask(f"Exact model name from {c['label']}'s model list (Enter: fill it in later):",
                        _parse_model, default="") if io.interactive else "")
    key_env = key_env_flag
    if key_env is None:
        key_env = (io.ask(f"Name of the environment variable that will hold the key [{c['key_env']}]:",
                          _parse_key_env, default=c["key_env"]) if io.interactive else c["key_env"])
    return {"provider": provider, "model": model, "key_env": key_env}


def _step_budget(io: _IO, flags: list) -> tuple:
    names = ("per task", "per day", "per month")
    io.say("3. Spending limits for paid (cloud) models. A model on this computer is free and exempt.")
    for _ in range(MAX_TRIES):
        vals = list(flags)
        if any(v is None for v in vals) and io.interactive:
            current = [d if v is None else v for v, d in zip(vals, DEFAULT_BUDGET)]
            keep = io.ask("Keep $%.2f per task, $%.2f per day, $%.2f per month? [Y/n]:" % tuple(current),
                          _parse_yes_no, default=True)
            for i, name in enumerate(names):
                if vals[i] is None:
                    vals[i] = DEFAULT_BUDGET[i] if keep else io.ask(
                        f"Most to spend {name}, in US dollars [{DEFAULT_BUDGET[i]:.2f}]:", _parse_usd,
                        default=DEFAULT_BUDGET[i])
        vals = tuple(d if v is None else v for v, d in zip(vals, DEFAULT_BUDGET))
        if vals[0] <= vals[1] <= vals[2]:
            io.say("   $%.2f per task, $%.2f per day, $%.2f per month" % vals)
            return vals
        if not io.interactive or all(v is not None for v in flags):
            raise _Abort(EXIT_USAGE, "spending limits must grow: per task <= per day <= per month")
        io.say("The limits must grow: per task <= per day <= per month. Try again.")
    raise _Abort(EXIT_USAGE, "stopped after spending limits HERA could not use; nothing was written")


def _flow(args, io: _IO, result: dict) -> int:
    if getattr(args, "setup_unrecognized", 0):
        raise _Abort(EXIT_USAGE, ARGS_REFUSED)
    if compat.is_native_windows():
        raise _Abort(EXIT_FAIL, WINDOWS_MESSAGE)
    ai = _flag(args.ai, _parse_choice({"local": "local", "cloud": "cloud"}), "--ai")
    port_flag = _flag(args.port, _parse_port, "--port")
    model_flag = _flag(args.model, _parse_model, "--model")
    key_env_flag = _flag(args.key_env, _parse_key_env, "--key-env")
    budget_flags = [_flag(v, _parse_usd, n) for v, n in ((args.per_task_usd, "--per-task-usd"),
                                                         (args.per_day_usd, "--per-day-usd"),
                                                         (args.per_month_usd, "--per-month-usd"))]
    if args.provider is not None and looks_like_key(args.provider):
        raise _Abort(EXIT_USAGE, f"--provider: {KEY_REFUSED}")
    if ai is None and not io.interactive:
        raise _Abort(EXIT_USAGE, NO_TERMINAL_HINT)
    target = paths.config_path()
    result["config_path"] = str(target)
    io.say("HERA setup" + (" (check only: nothing will be written)" if args.check_only else ""))
    if target.exists():
        io.say(f"A hera.toml already exists at {target}; you will be asked before it is replaced.")
    _step_computer(io, result)
    if ai is None:
        io.say("2. Which AI should HERA use?\n   1) a model running on this computer (free; your code stays here)\n"
               "   2) a cloud model (paid; needs an API key from the provider)")
        ai = io.ask("Choose 1 or 2 [1]:", _parse_choice({"1": "local", "2": "cloud", "local": "local",
                                                          "cloud": "cloud"}), default="local")
    result["ai"] = ai
    if ai == "local" and (args.provider is not None or key_env_flag is not None):
        raise _Abort(EXIT_USAGE, "--provider and --key-env only apply with --ai cloud")
    if ai == "cloud" and port_flag is not None:
        raise _Abort(EXIT_USAGE, "--port only applies with --ai local")
    if ai == "local":
        pick = _step_local(args, io, result, port_flag, model_flag)
        if pick is None:                                   # --check-only discovery for a GUI
            return EXIT_OK
        s = pick["server"]
        result["chosen"] = {"model": pick["model"], "port": s["port"], "server": s["server"], "dialect": s["dialect"]}
    else:
        result["chosen"] = _step_cloud(args, io, result, model_flag, key_env_flag)
    budget = _step_budget(io, budget_flags)
    result["budget"] = dict(zip(("per_task_usd", "per_day_usd", "per_month_usd"), budget))
    io.say(PRIVACY_TEXT)
    io.say(WORKER_TEXT)
    ch = result["chosen"]
    text = (render_local(ch["model"], ch["port"], ch["dialect"], budget) if ai == "local"
            else render_cloud(ch["provider"], ch["model"], ch["key_env"], budget))
    if ai == "cloud":
        result["key_export"] = f'export {ch["key_env"]}="<your key>"'
    if args.check_only:
        import tomllib
        tomllib.loads(text)
        result["toml"] = text
        io.say(f"6. Would write {target} (check only: nothing was written):\n")
        io.say(text)
        return EXIT_OK
    if os.path.lexists(target) and not args.overwrite:
        if not io.interactive:
            raise _Abort(EXIT_FAIL, f"{target} already exists; nothing was written. Pass --overwrite to "
                         "replace it (a .bak copy is kept)")
        if not io.ask("Replace the existing hera.toml? It is kept as a .bak copy first [y/N]:",
                      _parse_yes_no, default=False):
            raise _Abort(EXIT_FAIL, "kept your hera.toml as it is; nothing was written")
    try:
        backup = write_config(target, text)
    except (OSError, ValueError) as e:                     # config/TOML errors are ValueErrors
        raise _Abort(EXIT_FAIL, f"could not write hera.toml ({type(e).__name__}); the existing file, if any, "
                     "is unchanged and nothing was replaced") from None
    result["written"], result["backup"] = str(target), (str(backup) if backup else None)
    io.say(f"6. Saved {target}" + (f" (the old file is kept as {backup.name})" if backup else ""))
    if ai == "local":
        io.say(f"   HERA will use {ch['model']} from {ch['server']} on 127.0.0.1:{ch['port']}.")
        if thinking_hint(ch["dialect"]):
            io.say(thinking_hint(ch["dialect"]))
    else:
        io.say("   Before using HERA, set the key in the terminal you run it from (HERA never sees it here):\n"
               f"     {result['key_export']}")
        if not ch["model"]:
            io.say("   The model name is empty: put the exact name in hera.toml (model = \"...\") or run setup again.")
    if not paths.db_path().exists():                       # settings written, but HERA's store is not set up yet
        result["next"] = "hera init"
        io.say("   Next: run `hera init` (it keeps this hera.toml)")
    from . import doctor
    checks = doctor.collect()
    result["doctor"] = _summary(checks)
    io.say("7. hera doctor:")
    io.say(doctor.render(checks))
    return EXIT_OK


# ---- entry points -----------------------------------------------------------------------------------------
class _QuietParser(argparse.ArgumentParser):
    """The `hera setup` parser never reprints an argument (a stray one may be a pasted key): unknown
    arguments are counted, not echoed, and every parse error is one generic line."""
    def parse_known_args(self, args=None, namespace=None):
        ns, extra = super().parse_known_args(args, namespace)
        if extra:
            ns.setup_unrecognized = len(extra)
        return ns, []

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"hera setup: error: {ARGS_REFUSED}\n")


def add_parser(sub) -> None:
    """The `hera setup` parser. Values are plain strings checked here, so a refused value (a pasted key,
    say) is never echoed back in an argparse error."""
    p = sub.add_parser("setup", help="first-run wizard: check this computer, choose a model on this computer "
                                     "or a cloud model, set spending limits, write hera.toml, run doctor")
    p.__class__ = _QuietParser
    p.add_argument("--ai", metavar="local|cloud", help="a model server on this computer, or a cloud provider")
    p.add_argument("--port", metavar="N", help="local: ask only this port on 127.0.0.1 (default: 11434 Ollama, "
                                               "1234 LM Studio, 8080 llama.cpp/MLX)")
    p.add_argument("--model", metavar="NAME", help="local: a name the server lists; cloud: the exact model id")
    p.add_argument("--provider", metavar="|".join(CLOUD), help="cloud: which provider")
    p.add_argument("--key-env", metavar="NAME", help="cloud: NAME of the environment variable that will hold "
                                                     "the key (the key itself is never asked for)")
    p.add_argument("--per-task-usd", metavar="USD", help=f"default {DEFAULT_BUDGET[0]:.2f}")
    p.add_argument("--per-day-usd", metavar="USD", help=f"default {DEFAULT_BUDGET[1]:.2f}")
    p.add_argument("--per-month-usd", metavar="USD", help=f"default {DEFAULT_BUDGET[2]:.2f}")
    p.add_argument("--overwrite", action="store_true", help="replace an existing hera.toml (a .bak copy is kept)")
    p.add_argument("--check-only", action="store_true", help="ask and show, but write nothing")
    p.add_argument("--json", action="store_true", help="never prompt; print one JSON object (for a GUI)")


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):
        return False


def run(args, *, input_fn=None, tty: bool | None = None, out=None) -> int:
    out = sys.stdout if out is None else out
    input_fn = input if input_fn is None else input_fn
    interactive = not args.json and (_stdin_is_tty() if tty is None else tty)
    io = _IO(interactive=interactive, as_json=args.json, input_fn=input_fn, out=out)
    result: dict = {"ok": False, "check_only": bool(args.check_only), "written": None, "backup": None,
                    "error": None}
    try:
        code = _flow(args, io, result)
    except _Abort as e:
        code, result["error"] = e.code, e.message
        if not args.json:
            print(("error: " if code == EXIT_USAGE else "") + e.message, file=sys.stderr)
    except KeyboardInterrupt:
        msg = "stopped" + ("" if result["written"] else "; nothing was written")
        code, result["error"] = EXIT_USAGE, msg
        if not args.json:
            print("\n" + msg, file=sys.stderr)
    result["ok"], result["exit"] = code == EXIT_OK, code
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True), file=out)
    return code
