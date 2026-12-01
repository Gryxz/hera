"""Bug-hunt tests for hera.setup_wizard. Each one is expected to FAIL while its bug exists."""
import argparse
import io
import subprocess
import sys
import time

from hera import compat, modelhost, setup_wizard


def _pick(monkeypatch, models, typed):
    monkeypatch.setattr(modelhost, "list_loopback_models", lambda port, **kw: list(models))
    monkeypatch.setattr(setup_wizard, "PROBE_PORTS", ((1234, "LM Studio", "openai_generic"),))
    wio = setup_wizard._IO(interactive=True, as_json=False, input_fn=lambda p: typed, out=io.StringIO())
    args = argparse.Namespace(check_only=False)
    return setup_wizard._step_local(args, wio, {}, None, None)["model"]


def test_menu_number_is_not_hijacked_by_a_model_named_like_a_number(monkeypatch):
    # menu shows "1) good-model  2) 1"; answering 1 must pick menu entry 1
    assert _pick(monkeypatch, ["good-model", "1"], "1") == "good-model"


def test_typing_an_exact_model_name_picks_that_model_not_a_case_twin(monkeypatch):
    assert _pick(monkeypatch, ["Org/Model", "org/model"], "Org/Model") == "Org/Model"


def test_a_process_that_only_mentions_mlx_lm_server_is_not_a_server(monkeypatch):
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: True)
    ps = ("tail -f /tmp/mlx_lm.server.log\n"
          "/opt/homebrew/bin/llama-server -m /m/q.gguf --port 8080\n")
    assert setup_wizard._port_dialect(8080, "llamacpp", ps) == "llamacpp"


def test_ps_with_a_non_utf8_command_line_does_not_crash():
    # a real process whose argv is not UTF-8, read through the real `ps`
    p = subprocess.Popen([sys.executable.encode(), b"-I", b"-c", b"import time; time.sleep(30)", b"caf\xe9\xff"])
    try:
        time.sleep(0.5)
        out = setup_wizard._ps_output()
        assert out is None or isinstance(out, str)
    finally:
        p.kill()
        p.wait()
