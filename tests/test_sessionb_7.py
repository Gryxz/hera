"""Session B fixes 18-20 in `hera setup`: the --json path says which model mlx_lm.server is running, port 8080
is told apart (MLX or llama.cpp) from the local `ps`, and "nothing found" says how to start a server on 8080.
Every server here is an in-process stand-in on 127.0.0.1; every name is invented."""
import json

from hera import compat, setup_wizard
from test_setup_wizard import closed_port, home, ports, setup, stub  # noqa: F401  (fixtures)

RUNNING = "mlx-community/Qwen3.5-9B-OptiQ-4bit"
CACHED = ["mlx-community/Qwen2.5-Coder-7B-Instruct-4bit", RUNNING]
MLX_PS = "/x/bin/python -m mlx_lm.server --model mlx-community/Qwen3.5-9B-OptiQ-4bit --port 8080\n"
LLAMA_PS = "/opt/homebrew/bin/llama-server -m /models/qwen.gguf --jinja\n"


# ---- 18: --json reports the running model ------------------------------------------------------------------
def _mlx_on(monkeypatch, s, started):
    monkeypatch.setattr(setup_wizard, "_port_dialect", lambda port, d: "mlx_lm" if port == s.port else d)
    monkeypatch.setattr(setup_wizard, "_mlx_started_model", lambda port: started if port == s.port else None)


def test_json_check_only_names_the_model_mlx_lm_server_is_running(home, monkeypatch, capsys, stub):
    s = stub(CACHED)
    ports(monkeypatch, (s.port, "llama.cpp or MLX", "llamacpp"))
    _mlx_on(monkeypatch, s, RUNNING)
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--check-only", "--ai", "local"])
    r = json.loads(out)
    assert r["servers"][0]["running"] == RUNNING and r["needs"] == "model"
    assert not home.exists()


def test_json_running_is_none_when_ps_cannot_tell_or_the_model_is_not_listed(home, monkeypatch, capsys, stub):
    s = stub(CACHED)
    ports(monkeypatch, (s.port, "llama.cpp or MLX", "llamacpp"))
    for started in (None, "mlx-community/Not-Listed-4bit"):
        _mlx_on(monkeypatch, s, started)
        code, out, _ = setup(monkeypatch, capsys, ["--json", "--check-only", "--ai", "local"])
        assert json.loads(out)["servers"][0]["running"] is None


def test_json_has_no_running_field_for_an_ollama_port(home, monkeypatch, capsys, stub):
    s = stub(["llama3.2:3b"])
    ports(monkeypatch, (s.port, "Ollama", "ollama"))
    monkeypatch.setattr(setup_wizard, "_mlx_started_model", lambda port: "llama3.2:3b")
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--check-only", "--ai", "local"])
    assert "running" not in json.loads(out)["servers"][0]        # only an mlx_lm server lists its whole cache


def test_json_without_model_still_needs_model_and_names_the_running_one(home, monkeypatch, capsys, stub):
    s = stub(CACHED)
    ports(monkeypatch, (s.port, "llama.cpp or MLX", "llamacpp"))
    _mlx_on(monkeypatch, s, RUNNING)
    code, out, _ = setup(monkeypatch, capsys, ["--json", "--ai", "local"])
    r = json.loads(out)
    assert code == 2 and "--model is needed" in r["error"] and f"running: {RUNNING}" in r["error"]
    assert not (home / "hera.toml").exists()


# ---- 19: port 8080 on a Mac is MLX only when ps does not show llama-server ----------------------------------
def test_server_on_port_reads_ps():
    assert setup_wizard._server_on_port(8080, MLX_PS) == "mlx_lm"
    assert setup_wizard._server_on_port(8080, "/x/python -m mlx_lm server\n") == "mlx_lm"     # no --model
    assert setup_wizard._server_on_port(8080, LLAMA_PS) == "llamacpp"
    assert setup_wizard._server_on_port(8080, "llama-server -m m.gguf --port=9000\n") is None
    assert setup_wizard._server_on_port(9000, "llama-server -m m.gguf --port=9000\n") == "llamacpp"
    assert setup_wizard._server_on_port(8080, "/usr/bin/other --port 8080\n") is None
    assert setup_wizard._server_on_port(8080, "") is None


def test_port_8080_on_a_mac_with_llama_server_is_llamacpp(monkeypatch):
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: True)
    assert setup_wizard._port_dialect(8080, "llamacpp", LLAMA_PS) == "llamacpp"
    assert setup_wizard._port_dialect(8080, "llamacpp", MLX_PS) == "mlx_lm"
    assert setup_wizard._port_dialect(8080, "llamacpp", "") == "mlx_lm"          # cannot tell: as before
    assert setup_wizard._port_dialect(11434, "ollama", MLX_PS) == "ollama"
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: False)
    assert setup_wizard._port_dialect(8080, "llamacpp", MLX_PS) == "llamacpp"


# ---- 20: "nothing found" explains port 8080 -----------------------------------------------------------------
def test_nothing_found_says_how_to_start_a_server_on_port_8080(monkeypatch):
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: True)
    msg = setup_wizard._nothing_found([11434, 1234, 8080])
    assert "mlx_lm.server" in msg and "port 8080" in msg and "enable_thinking" in msg and "0.0.0.0" not in msg
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: False)
    msg = setup_wizard._nothing_found([11434, 1234, 8080])
    assert "llama-server" in msg and "port 8080" in msg and "--reasoning off" in msg and "0.0.0.0" not in msg
    assert msg.rstrip().endswith("Nothing was written.")
