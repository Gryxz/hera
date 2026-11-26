"""`hera setup` (OPS-X.1): the wizard and its --json contract. Model servers are tests/fake_model_server.py
or a tiny in-process stand-in, both on 127.0.0.1; every name, number and key below is invented."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hera import cli, compat, config, modelhost, setup_wizard

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fake_model_server.py")
EXAMPLE = ROOT / "config" / "hera.local-model.example.toml"
KEY = "sk-ant-api03-Zq8vX2mN4pL7tR9wK3bH6jD1fG5sA0cE8uY2iO4"      # invented, key-shaped
assert setup_wizard.looks_like_key(KEY)
BAD_NAMES = ['evil"quote', "evil\nnewline", "evil\x1b[31mred", "-dash-first", "x" * 300]


# ---- helpers -----------------------------------------------------------------------------------------------
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class StubServer:
    """An in-process OpenAI-style /v1/models on 127.0.0.1 that lists whatever ids the test gives."""
    def __init__(self, ids):
        body = json.dumps({"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}).encode()

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                ok = self.path == "/v1/models"
                self.send_response(200 if ok else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body) if ok else 0))
                self.end_headers()
                if ok:
                    self.wfile.write(body)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stub():
    made = []

    def make(ids):
        s = StubServer(ids)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


@pytest.fixture
def fake_server(tmp_path):
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-I", str(FAKE), "--port", str(port), "--mode", "normal",
                             "--record", str(tmp_path / "record.jsonl")],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while True:
        try:
            modelhost.list_loopback_models(port, timeout=1.0)
            break
        except modelhost.HostError:
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
    yield port
    proc.kill()
    proc.wait()


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hera-home"
    monkeypatch.setenv("HERA_HOME", str(h))
    for name in list(os.environ):                     # the doctor run must not see a real key either
        if name.endswith("_API_KEY"):
            monkeypatch.delenv(name)
    return h


def ports(monkeypatch, *entries):
    monkeypatch.setattr(setup_wizard, "PROBE_PORTS", tuple(entries))


def closed_port() -> int:
    return free_port()                                 # bound and released: nothing listens there


class Answers:
    """Plays a person: answers each prompt from a list; `key_first` makes every prompt first get KEY."""
    def __init__(self, answers, key_first=False):
        self.answers, self.key_first, self.prompts = list(answers), key_first, []
        self._keyed = False

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.key_first and not self._keyed:
            self._keyed = True
            return KEY
        self._keyed = False
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


def setup(monkeypatch, capsys, argv, answers=None):
    """Run `hera setup` through the real CLI; answers=None means no terminal."""
    monkeypatch.setattr(setup_wizard, "_stdin_is_tty", lambda: answers is not None)
    feed = answers if answers is not None else _no_prompt
    monkeypatch.setattr("builtins.input", feed)
    code = cli.main(["setup", *argv])
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def _no_prompt(prompt=""):
    raise AssertionError("setup prompted without a terminal")


def all_bytes(directory: Path) -> bytes:
    if not directory.exists():
        return b""
    return b"".join(p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file())


def written(home: Path) -> dict:
    return tomllib.loads((home / "hera.toml").read_text(encoding="utf-8"))


# ---- 1, 2: the local path against tests/fake_model_server.py ------------------------------------------------
def test_the_default_probe_is_ports_11434_1234_8080_on_loopback_only(home, monkeypatch, capsys):
    asked = []

    def probe(port, *, host="127.0.0.1", timeout=2.0):
        asked.append((port, host))
        raise modelhost.HostError("nothing")
    monkeypatch.setattr(modelhost, "list_loopback_models", probe)
    code, out, err = setup(monkeypatch, capsys, ["--ai", "local", "--model", "fake-9b"])
    assert [p for p, _, _ in setup_wizard.PROBE_PORTS] == [11434, 1234, 8080]
    assert asked == [(11434, "127.0.0.1"), (1234, "127.0.0.1"), (8080, "127.0.0.1")]
    assert code == 1 and not home.exists()


def test_local_path_against_the_fake_model_server_writes_the_local_example_with_four_changes(
        home, monkeypatch, capsys, fake_server):
    ports(monkeypatch, (closed_port(), "Ollama", "ollama"), (fake_server, "LM Studio", "openai_generic"))
    code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "fake-9b",
                                                 "--per-task-usd", "2", "--per-day-usd", "5.5",
                                                 "--per-month-usd", "30"])
    res = json.loads(out)
    assert code == 0 and res["ok"] and res["written"] == str(home / "hera.toml") and res["backup"] is None
    assert res["servers"] == [{"port": fake_server, "server": "LM Studio", "dialect": "openai_generic",
                               "models": ["fake-9b"], "refused_models": 0, "cloud_models": 0}]
    cfg = config.load(home / "hera.toml")                       # loads with HERA's own loader
    p = cfg.providers["default"]
    assert (p.model, p.url, p.dialect) == ("fake-9b", f"http://127.0.0.1:{fake_server}/v1/chat/completions",
                                           "openai_generic")
    assert (cfg.budget.per_task_usd, cfg.budget.per_day_usd, cfg.budget.per_month_usd) == (2.0, 5.5, 30.0)
    assert p.local and p.tier == "local" and p.kind == "openai_compat" and not p.key_env
    got, want = written(home), tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for k in ("model", "url", "dialect"):
        want["providers"]["default"][k] = got["providers"]["default"][k]
    for k in ("per_task_usd", "per_day_usd", "per_month_usd"):
        want["budget"][k] = got["budget"][k]
    assert got == want                                          # everything else is the example's
    assert "doctor" in res and "counts" in res["doctor"]
    assert oct((home / "hera.toml").stat().st_mode & 0o777) == "0o600"


def test_a_person_picks_the_server_and_the_model_by_number(home, monkeypatch, capsys, stub):
    a, b = stub(["alpha-1b"]), stub(["qwen2.5-coder:7b", "hf.co/acme/Tiny-GGUF:Q4_K_M"])
    ports(monkeypatch, (a.port, "Ollama", "ollama"), (b.port, "LM Studio", "openai_generic"))
    ans = Answers(["1", "2", "2", "", "y"])        # local, server 2, model 2, keep limits
    code, out, err = setup(monkeypatch, capsys, [], ans)
    assert code == 0, err
    p = config.load(home / "hera.toml").providers["default"]
    assert (p.model, p.url, p.dialect) == ("hf.co/acme/Tiny-GGUF:Q4_K_M",
                                           f"http://127.0.0.1:{b.port}/v1/chat/completions", "openai_generic")
    assert "hera doctor" in out and "Privacy" in out and "Another computer" in out
    assert not (home / "policy.toml").exists() and not (home / "policy").exists()


def test_port_8080_on_an_apple_silicon_mac_is_taken_to_be_mlx(home, monkeypatch, capsys, stub):
    s = stub(["mlx-community/Qwen3.5-9B-OptiQ-4bit"])
    ports(monkeypatch, (s.port, "llama.cpp or MLX", "llamacpp"))
    original = setup_wizard._port_dialect
    monkeypatch.setattr(setup_wizard, "_port_dialect",
                        lambda port, d: "mlx_lm" if port == s.port else d)   # stands in for port 8080 on a Mac
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model",
                                               "mlx-community/Qwen3.5-9B-OptiQ-4bit"])
    assert code == 0 and config.load(home / "hera.toml").providers["default"].dialect == "mlx_lm"
    monkeypatch.setattr(setup_wizard, "_port_dialect", original)
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: True)
    assert setup_wizard._port_dialect(8080, "llamacpp",
                                      "/x/python -m mlx_lm.server --model m --port 8080\n") == "mlx_lm"
    assert setup_wizard._port_dialect(11434, "ollama") == "ollama"
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: False)
    assert setup_wizard._port_dialect(8080, "llamacpp") == "llamacpp"


def test_the_port_flag_asks_only_that_port(home, monkeypatch, capsys, stub):
    s = stub(["vllm-model"])
    asked = []
    real = modelhost.list_loopback_models
    monkeypatch.setattr(modelhost, "list_loopback_models", lambda port, **kw: asked.append(port) or real(port, **kw))
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--port", str(s.port),
                                               "--model", "vllm-model"])
    assert code == 0 and asked == [s.port]
    assert config.load(home / "hera.toml").providers["default"].dialect == "openai_generic"


# ---- 3: server-supplied names are untrusted ----------------------------------------------------------------
def test_names_with_a_quote_a_newline_or_an_ansi_escape_are_never_written_or_printed(home, monkeypatch,
                                                                                       capsys, stub):
    s = stub(["good-model:7b", *BAD_NAMES, KEY])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1", "1", "", "y"]))
    assert code == 0, err
    text = (home / "hera.toml").read_text(encoding="utf-8")
    assert written(home)["providers"]["default"]["model"] == "good-model:7b"
    for bad in BAD_NAMES + [KEY]:
        assert bad not in out + err and bad not in text
    assert "\x1b" not in out + err + text and "evil" not in out + err + text
    assert "6 refused" in out
    for good in ("good-model:7b", "deepseek-r1-distill-qwen-32b-instruct-q4_k_m", "qwen2.5-coder:7b",
                 "mistral-small-24b-instruct-2501-q4_k_m", "hf.co/acme/Tiny-GGUF:Q4_K_M", "/models/tiny.gguf"):
        assert setup_wizard.valid_model_name(good), good
    for key in (KEY, "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4", "AKIA" + "ABCDEFGHIJKLMNOP",
                "Zq8vX2mN4pL7tR9wK3bH6jD1fG5sA0cE8uY2iO4Lx"):
        assert setup_wizard.looks_like_key(key) and not setup_wizard.valid_model_name(key)
    assert not any(setup_wizard.valid_model_name(b) for b in BAD_NAMES + [KEY, "", 7, None])


def test_json_lists_only_accepted_names_and_a_bad_model_flag_is_refused_unechoed(home, monkeypatch,
                                                                                  capsys, stub):
    s = stub(["good-model", *BAD_NAMES])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--check-only", "--ai", "local"])
    res = json.loads(out)
    assert code == 0 and res["needs"] == "model" and not home.exists()
    assert res["servers"][0]["models"] == ["good-model"] and res["servers"][0]["refused_models"] == 5
    assert "evil" not in out and "\\u001b" not in out
    for bad in BAD_NAMES:
        code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "local", f"--model={bad}"])
        assert code == 2 and "evil" not in out + err and not home.exists()


def test_a_server_that_lists_no_usable_name_writes_nothing(home, monkeypatch, capsys, stub):
    s = stub(BAD_NAMES)
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1"]))
    assert code == 1 and not home.exists() and "ollama pull" in err and "evil" not in out + err


# ---- 4: an existing hera.toml is never replaced silently --------------------------------------------------
def test_an_existing_file_is_replaced_only_after_yes_and_kept_as_bak(home, monkeypatch, capsys, stub):
    s = stub(["new-model"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    home.mkdir()
    old = b"# the owner's own settings\n[budget]\nper_task_usd = 1.0\n"
    (home / "hera.toml").write_bytes(old)
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1", "1", "", "n"]))
    assert code == 1 and (home / "hera.toml").read_bytes() == old and sorted(os.listdir(home)) == ["hera.toml"]
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1", "1", "", ""]))          # Enter = no
    assert code == 1 and (home / "hera.toml").read_bytes() == old
    code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "new-model"])
    assert code == 1 and json.loads(out)["written"] is None and (home / "hera.toml").read_bytes() == old
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1", "1", "", "y"]))
    assert code == 0 and (home / "hera.toml.bak").read_bytes() == old
    assert config.load(home / "hera.toml").providers["default"].model == "new-model"
    second = (home / "hera.toml").read_bytes()
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "new-model", "--overwrite"])
    assert code == 0 and json.loads(out)["backup"] == str(home / "hera.toml.bak.1")
    assert (home / "hera.toml.bak").read_bytes() == old and (home / "hera.toml.bak.1").read_bytes() == second
    assert sorted(os.listdir(home)) == ["hera.toml", "hera.toml.bak", "hera.toml.bak.1"]   # no temp file left


def test_the_write_is_temp_then_rename_and_a_failure_leaves_the_old_file(home, monkeypatch, capsys, stub):
    s = stub(["new-model"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    home.mkdir()
    (home / "hera.toml").write_bytes(b"old\n")
    renames = []
    real_replace = os.replace

    def replace(src, dst):
        renames.append((Path(src), Path(dst)))
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    code, _, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "new-model", "--overwrite"])
    assert code == 0 and len(renames) == 1
    src, dst = renames[0]
    assert dst == home / "hera.toml" and src.parent == home and src.name.startswith(".hera.toml.")

    def broken_load(path):
        raise ValueError("invented failure")
    monkeypatch.setattr(config, "load", broken_load)
    before = sorted(os.listdir(home))
    content = (home / "hera.toml").read_bytes()
    with pytest.raises(ValueError):
        setup_wizard.write_config(home / "hera.toml", "x = 1\n")
    assert sorted(os.listdir(home)) == before and (home / "hera.toml").read_bytes() == content


# ---- 5: cloud writes key_env only; a key typed anywhere goes nowhere ----------------------------------------
@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("setup opened a connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_cloud_writes_only_the_variable_name_and_a_key_at_every_prompt_goes_nowhere(home, monkeypatch,
                                                                                     capsys, no_network):
    ans = Answers(["2", "1", "claude-sonnet-4-5", "", "n", "4", "10", "100"], key_first=True)
    code, out, err = setup(monkeypatch, capsys, [], ans)
    assert code == 0, err
    assert len(ans.prompts) == 2 * 8                                  # every prompt got the key first
    assert KEY not in out + err and KEY not in all_bytes(home).decode("utf-8", "replace")
    assert out.count("That looks like an API key") == 8
    cfg = config.load(home / "hera.toml")
    p = cfg.providers["default"]
    assert (p.kind, p.model, p.key_env, p.tier) == ("anthropic", "claude-sonnet-4-5", "ANTHROPIC_API_KEY", "default")
    assert (cfg.budget.per_task_usd, cfg.budget.per_day_usd, cfg.budget.per_month_usd) == (4.0, 10.0, 100.0)
    assert 'export ANTHROPIC_API_KEY="<your key>"' in out


def test_a_key_at_every_local_prompt_goes_nowhere(home, monkeypatch, capsys, stub):
    a, b = stub(["alpha-1b"]), stub(["beta-2b", "gamma-3b"])
    ports(monkeypatch, (a.port, "Ollama", "ollama"), (b.port, "LM Studio", "openai_generic"))
    home.mkdir()
    (home / "hera.toml").write_text("old = 1\n")
    ans = Answers(["local", "2", "gamma-3b", "n", "", "", "", "yes"], key_first=True)
    code, out, err = setup(monkeypatch, capsys, ["--check-only"], ans)
    assert code == 0, err                                              # check-only asks no overwrite question
    ans = Answers(["local", "2", "gamma-3b", "n", "", "", "", "yes"], key_first=True)
    code, out, err = setup(monkeypatch, capsys, [], ans)
    assert code == 0, err
    assert len(ans.prompts) == 16
    assert KEY not in out + err and KEY.encode() not in all_bytes(home)
    assert config.load(home / "hera.toml").providers["default"].model == "gamma-3b"


@pytest.mark.parametrize("flag", ["--model", "--key-env", "--provider", "--per-task-usd", "--ai", "--port"])
def test_a_key_passed_as_any_flag_is_refused_and_never_echoed(home, monkeypatch, capsys, no_network, flag):
    argv = ["--ai", "cloud", "--provider", "openai"]
    argv = [x for i, x in enumerate(argv) if not (x == flag or (i and argv[i - 1] == flag))]
    for as_json in ([], ["--json"]):
        code, out, err = setup(monkeypatch, capsys, [*as_json, *argv, flag, KEY])
        assert code == 2 and KEY not in out + err and not home.exists()


@pytest.mark.parametrize("provider", sorted(setup_wizard.CLOUD))
def test_every_cloud_provider_file_loads_and_holds_no_key(home, monkeypatch, capsys, no_network, provider):
    code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "cloud", "--provider", provider,
                                                 "--model", "some-model-1"])
    res = json.loads(out)
    assert code == 0, res
    c = setup_wizard.CLOUD[provider]
    p = config.load(home / "hera.toml").providers["default"]
    assert (p.kind, p.key_env, p.model, p.dialect) == (c["kind"], c["key_env"], "some-model-1", c["dialect"])
    assert res["key_export"] == f'export {c["key_env"]}="<your key>"'
    assert "servers" not in res                                         # no probe in the cloud path


def test_cloud_with_a_custom_variable_name_and_an_empty_model(home, monkeypatch, capsys, no_network):
    code, out, _ = setup(monkeypatch, capsys, ["--ai", "cloud", "--provider", "openrouter",
                                               "--key-env", "MY_ROUTER_VAR"])
    assert code == 0
    p = config.load(home / "hera.toml").providers["default"]
    assert (p.key_env, p.model, p.dialect) == ("MY_ROUTER_VAR", "", "openrouter")
    assert 'export MY_ROUTER_VAR="<your key>"' in out and "model name is empty" in out


# ---- 6: --check-only, --json, no terminal ------------------------------------------------------------------
def test_check_only_writes_nothing(home, monkeypatch, capsys, stub, tmp_path):
    s = stub(["only-model"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    before = sorted(p.name for p in tmp_path.iterdir())
    code, out, _ = setup(monkeypatch, capsys, ["--check-only"], Answers(["1", "", "y"]))
    assert code == 0 and "nothing was written" in out and 'model = "only-model"' in out
    code, out, _ = setup(monkeypatch, capsys, ["--check-only", "--json", "--ai", "cloud", "--provider", "grok"])
    res = json.loads(out)
    assert code == 0 and res["written"] is None and tomllib.loads(res["toml"])["providers"]["default"]["kind"] == "grok"
    assert not home.exists() and sorted(p.name for p in tmp_path.iterdir()) == before


def test_json_with_every_answer_as_a_flag_never_prompts(home, monkeypatch, capsys, stub):
    s = stub(["only-model"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    monkeypatch.setattr(setup_wizard, "_stdin_is_tty", lambda: True)     # even with a terminal
    monkeypatch.setattr("builtins.input", _no_prompt)
    code = cli.main(["setup", "--json", "--ai", "local", "--model", "only-model", "--per-task-usd", "1",
                     "--per-day-usd", "2", "--per-month-usd", "3"])
    res = json.loads(capsys.readouterr().out)                           # stdout is exactly one JSON object
    assert code == 0 and res["ok"] and res["exit"] == 0 and res["chosen"]["model"] == "only-model"
    assert res["budget"] == {"per_task_usd": 1.0, "per_day_usd": 2.0, "per_month_usd": 3.0}


def test_json_with_a_missing_answer_fails_with_json_and_does_not_prompt(home, monkeypatch, capsys):
    monkeypatch.setattr(setup_wizard, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", _no_prompt)
    assert cli.main(["setup", "--json"]) == 2
    res = json.loads(capsys.readouterr().out)
    assert not res["ok"] and res["exit"] == 2 and "--ai" in res["error"] and not home.exists()
    assert cli.main(["setup", "--json", "--ai", "cloud"]) == 2
    assert "--provider" in json.loads(capsys.readouterr().out)["error"]


def test_no_terminal_and_no_flags_exits_2_with_a_one_line_hint(home, monkeypatch, capsys):
    code, out, err = setup(monkeypatch, capsys, [])
    assert code == 2 and out == "" and len(err.strip().splitlines()) == 1 and "--ai" in err
    assert not home.exists()


def test_no_terminal_never_hangs_in_a_real_process(home, tmp_path):
    env = {**os.environ, "HERA_HOME": str(home), "PYTHONPATH": str(ROOT / "src")}
    r = subprocess.run([sys.executable, "-c", "import sys; from hera.cli import main; sys.exit(main(['setup']))"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=env, cwd=tmp_path)
    assert r.returncode == 2 and len(r.stderr.decode().strip().splitlines()) == 1 and not home.exists()


def test_an_answer_that_ends_input_stops_and_writes_nothing(home, monkeypatch, capsys, stub):
    s = stub(["only-model"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    code, _, err = setup(monkeypatch, capsys, [], Answers(["1"]))
    assert code == 2 and "nothing was written" in err and not home.exists()


def test_unusable_answers_are_asked_again_then_stop(home, monkeypatch, capsys, no_network):
    code, out, err = setup(monkeypatch, capsys, [], Answers(["9", "banana", "3"]))
    assert code == 2 and out.count("Answer one of: 1, 2") == 3 and "banana" not in out + err
    code, _, err = setup(monkeypatch, capsys, ["--ai", "cloud", "--provider", "openai",
                                               "--per-task-usd", "50", "--per-day-usd", "5"])
    assert code == 2 and "per task <= per day" in err and not home.exists()
    code, _, err = setup(monkeypatch, capsys, ["--ai", "cloud", "--provider", "openai", "--per-day-usd", "nan"])
    assert code == 2 and not home.exists()


# ---- 7, 8: native Windows, and nothing running ------------------------------------------------------------
def test_native_windows_prints_the_wsl2_message_and_exits_non_zero(home, monkeypatch, capsys):
    monkeypatch.setattr(compat, "is_native_windows", lambda: True)
    monkeypatch.setattr(modelhost, "list_loopback_models", _no_prompt)
    code, out, err = setup(monkeypatch, capsys, [], Answers([]))
    assert code != 0 and "WSL2" in err and "wsl --install" in err and not home.exists()
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local"])
    assert code != 0 and "WSL2" in json.loads(out)["error"]


def test_nothing_on_any_port_names_ollama_and_lm_studio_and_writes_nothing(home, monkeypatch, capsys):
    ports(monkeypatch, (closed_port(), "Ollama", "ollama"), (closed_port(), "LM Studio", "openai_generic"),
          (closed_port(), "llama.cpp or MLX", "llamacpp"))
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1"]))
    assert code == 1 and not home.exists()
    for words in ("Ollama", "ollama serve", "LM Studio", "port 1234", "port 11434", "port 8080", "Nothing was written"):
        assert words in err


# ---- the TOML writer ----------------------------------------------------------------------------------------
def test_the_toml_writer_refuses_what_it_cannot_quote_safely():
    assert setup_wizard._q('a"b\\c') == '"a\\"b\\\\c"' and tomllib.loads("x = " + setup_wizard._q('a"b\\c'))["x"] == 'a"b\\c'
    for bad in ("a\nb", "a\x1bb", "café", "a\x00"):
        with pytest.raises(ValueError):
            setup_wizard._q(bad)
    for bad in (float("nan"), float("inf"), -1.0):
        with pytest.raises(ValueError):
            setup_wizard._n(bad)
    assert tomllib.loads(setup_wizard.render_local("m", 11434, "ollama", (0.1, 0.2, 0.3)))["budget"]["per_task_usd"] == 0.1


def test_the_wizard_itself_imports_no_network_library():
    import ast
    tree = ast.parse(Path(setup_wizard.__file__).read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not names & {"socket", "http.client", "http.server", "urllib.request", "ssl"}


# ---- review fixes (Fable BLOCK on OPS-X.1) ------------------------------------------------------------------
CLOUD_NAMES = ["gemma4:cloud", "gpt-oss:120b-cloud", "deepseek-v3.1:671b-cloud", "Qwen3-Coder:480B-CLOUD",
               "x+cloud", "x:cloud+a"]


def test_ollama_cloud_models_are_never_listed_as_local_or_written_with_local_true(home, monkeypatch,
                                                                                  capsys, stub):
    s = stub([*CLOUD_NAMES, "qwen2.5:7b"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    ans = Answers(["1", "1", ""])
    code, out, err = setup(monkeypatch, capsys, [], ans)
    assert code == 0, err
    assert "1) qwen2.5:7b" in out and "2)" not in out.split("Which model")[0].split("found Ollama")[1]
    assert "6 model(s) left out" in out and "someone else's servers" in out
    assert written(home)["providers"]["default"]["model"] == "qwen2.5:7b"
    text = (home / "hera.toml").read_text()
    assert not any(n in text for n in CLOUD_NAMES)
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--check-only", "--ai", "local"])
    srv = json.loads(out)["servers"][0]
    assert srv["models"] == ["qwen2.5:7b"] and srv["cloud_models"] == 6 and srv["refused_models"] == 0


@pytest.mark.parametrize("name", CLOUD_NAMES)
def test_a_cloud_model_flag_in_the_local_path_is_refused_and_writes_nothing(home, monkeypatch, capsys, stub, name):
    s = stub([name, "qwen2.5:7b"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local", f"--model={name}"])
    res = json.loads(out)
    assert code == 2 and not res["ok"] and "someone else's servers" in res["error"] and not home.exists()
    code, _, err = setup(monkeypatch, capsys, ["--ai", "local", f"--model={name}"])
    assert code == 2 and "--ai cloud" in err and not home.exists()
    with pytest.raises(ValueError):
        setup_wizard.render_local(name, 11434, "ollama", setup_wizard.DEFAULT_BUDGET)


def test_a_server_with_only_cloud_models_explains_and_writes_nothing(home, monkeypatch, capsys, stub):
    s = stub(CLOUD_NAMES)
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "qwen2.5:7b"])
    res = json.loads(out)
    assert code == 1 and "someone else's servers" in res["error"] and not home.exists()
    assert setup_wizard.is_cloud_model("gemma4:cloud") and not setup_wizard.is_cloud_model("cloudy-7b")


@pytest.mark.parametrize("raw", ["\u00b2", "\u0661\u0662\u0663\u0664", "1e3", "-1", "99999999999999999999", "80 80"])
def test_a_bad_port_is_refused_without_echoing_it(home, monkeypatch, capsys, raw):
    for as_json in ([], ["--json"]):
        code, out, err = setup(monkeypatch, capsys, [*as_json, "--ai", "local", f"--port={raw}"])
        assert code == 2 and raw not in out + err and "1 to 65535" in out + err and not home.exists()
    with pytest.raises(ValueError, match="1 to 65535") as e:
        setup_wizard._parse_port(raw)
    assert raw not in str(e.value)


@pytest.mark.parametrize("failure", ["oserror", "config"])
def test_a_failed_write_is_one_line_json_exit_1_and_the_old_file_stays(home, monkeypatch, capsys, stub, failure):
    s = stub(["new-model"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    home.mkdir()
    (home / "hera.toml").write_bytes(b"old = 1\n")

    def broken(*a, **k):
        if failure == "oserror":
            raise PermissionError(13, "Permission denied")
        raise ValueError("providers.default: invented problem")
    if failure == "oserror":
        monkeypatch.setattr(os, "replace", broken)
    else:
        monkeypatch.setattr(config, "load", broken)
    code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "new-model", "--overwrite"])
    res = json.loads(out)                                               # still exactly one JSON object
    assert code == 1 and not res["ok"] and "could not write hera.toml" in res["error"] and res["written"] is None
    assert "Traceback" not in err and "invented" not in out + err
    assert (home / "hera.toml").read_bytes() == b"old = 1\n"
    assert not [n for n in os.listdir(home) if n.endswith(".tmp")]
    code, out, err = setup(monkeypatch, capsys, ["--ai", "local", "--model", "new-model", "--overwrite"])
    assert code == 1 and len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert (home / "hera.toml").read_bytes() == b"old = 1\n"


@pytest.mark.parametrize("extra", [[KEY], ["--ai", "cloud", KEY], [f"--unknown={KEY}"], ["--unknown", KEY],
                                   [f"--per={KEY}"], ["--model"], [KEY, "--json"]])
def test_a_stray_or_unknown_argument_is_never_reprinted(home, monkeypatch, capsys, extra):
    try:
        code, out, err = setup(monkeypatch, capsys, extra)
    except SystemExit as e:
        code = e.code
        cap = capsys.readouterr()
        out, err = cap.out, cap.err
    assert code == 2 and KEY not in out + err and "not understood" in out + err and not home.exists()


@pytest.mark.parametrize("name", ["x+cloud", "x:cloud+a", "a.cloud", "a_cloud", "a/cloud", "a-cloud", "cloud:7b",
                                  "a:CLOUD"])
def test_cloud_is_a_word_after_or_before_any_legal_separator(name):
    assert setup_wizard.valid_model_name(name.replace("cloud", "c")) and setup_wizard.is_cloud_model(name)
    for sep in "._:/+-":                                   # every non-alphanumeric character a name may use
        assert setup_wizard.is_cloud_model(f"a{sep}cloud") and setup_wizard.is_cloud_model(f"cloud{sep}a")
    assert not setup_wizard.is_cloud_model("cloudy-7b") and not setup_wizard.is_cloud_model("soundcloud:1b")



def test_mlx_server_with_several_cached_models_gets_a_pick_the_started_one_note(home, monkeypatch, capsys, stub):
    s = stub(["mlx-community/Qwen2.5-Coder-7B-Instruct-4bit", "mlx-community/Qwen3.5-9B-OptiQ-4bit"])
    ports(monkeypatch, (s.port, "llama.cpp or MLX", "llamacpp"))
    monkeypatch.setattr(setup_wizard, "_port_dialect", lambda port, d: "mlx_lm" if port == s.port else d)
    monkeypatch.setattr(setup_wizard, "_mlx_started_model", lambda port: None)   # cannot tell which is running
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1", "2", "", "y"]))   # local, model 2, keep limits
    assert code == 0, err
    assert "lists every model in its cache" in out
    assert config.load(home / "hera.toml").providers["default"].model == "mlx-community/Qwen3.5-9B-OptiQ-4bit"


def test_mlx_wizard_defaults_to_the_model_the_running_server_was_started_with(home, monkeypatch, capsys, stub):
    s = stub(["mlx-community/Qwen2.5-Coder-7B-Instruct-4bit", "mlx-community/Qwen3.5-9B-OptiQ-4bit"])
    ports(monkeypatch, (s.port, "llama.cpp or MLX", "llamacpp"))
    monkeypatch.setattr(setup_wizard, "_port_dialect", lambda port, d: "mlx_lm" if port == s.port else d)
    monkeypatch.setattr(setup_wizard, "_mlx_started_model",
                        lambda port: "mlx-community/Qwen3.5-9B-OptiQ-4bit" if port == s.port else None)
    code, out, err = setup(monkeypatch, capsys, [], Answers(["1", "", "", "y"]))   # local, default model
    assert code == 0, err
    assert "2) mlx-community/Qwen3.5-9B-OptiQ-4bit  (running)" in out
    assert config.load(home / "hera.toml").providers["default"].model == "mlx-community/Qwen3.5-9B-OptiQ-4bit"


PS = ("/usr/bin/python3 /x/bin/mlx_lm.server --model mlx-community/A-4bit --port 8081\n"
      "/x/bin/python -m mlx_lm server --model=mlx-community/B-4bit\n"
      "/usr/bin/other --model nope --port 8080\n")


def test_mlx_started_model_reads_the_ps_command_line():
    assert setup_wizard._mlx_started_model(8081, PS) == "mlx-community/A-4bit"     # --model X --port N
    assert setup_wizard._mlx_started_model(8080, PS) == "mlx-community/B-4bit"     # --model=X, default port
    assert setup_wizard._mlx_started_model(9000, PS) is None
    assert setup_wizard._mlx_started_model(8080, "mlx_lm.server --model 'unclosed\n") is None
