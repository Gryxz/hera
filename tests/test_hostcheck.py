"""`hera host check`: the conformance check against a live local endpoint (the fake model server), through
the real local provider path. A pass for each item, and a proven failure for each way an endpoint can be
wrong, including one that thinks."""
import json
import sys

import pytest

from hera import cli, hostcheck, modelhost
from hera.hostcheck import CheckItem, reasoning_findings, run_checks
from hera.modelhost import HostStartError
from test_modelhost import FAKE, GB20, free_port, rig  # noqa: F401  (rig is a fixture)

NAMES = ["models", "chat", "tool_call", "max_tokens", "thinking_off"]


def check(r, conn):
    return {i.name: i for i in run_checks(r.host, r.provider(conn))}


def test_a_conforming_endpoint_passes_all_five_items(rig, conn):
    r = rig()
    got = check(r, conn)
    assert list(got) == NAMES and all(i.ok for i in got.values()), {k: v.detail for k, v in got.items()}
    assert "well-formed call" in got["tool_call"].detail and "no reasoning" in got["thinking_off"].detail
    assert r.host.status()["state"] == "ready"                         # the check leaves the host loaded; the CLI evicts


def test_the_tool_result_goes_back_in_the_agents_format(rig, conn):
    r = rig()
    check(r, conn)
    reqs = [x for x in modelhost_requests(r)]
    tool_round = [x["body"] for x in reqs if any(m.get("role") == "tool" for m in x["body"]["messages"])]
    (body,) = tool_round
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "tool"]
    assert body["messages"][1]["tool_calls"][0]["function"]["name"] == "add"
    assert body["messages"][2]["tool_call_id"] == "call_1"
    assert body["tools"][0]["function"]["name"] == "add" and body["chat_template_kwargs"] == {"enable_thinking": False}


def modelhost_requests(r):
    from test_modelhost import requests_seen
    return requests_seen(r.record)


@pytest.mark.parametrize("mode, failing, text", [
    ("think_field", "thinking_off", "reasoning_content"),
    ("think_inline", "thinking_off", "<think> in content"),
    ("no_tools", "tool_call", "no tool call"),
    ("bad_tool_args", "tool_call", "malformed"),
    ("ignore_max", "max_tokens", "limit was ignored"),
    ("empty_models", "models", "lists no model"),
])
def test_each_way_an_endpoint_can_be_wrong_is_caught_and_only_that_item_fails(rig, conn, mode, failing, text):
    r = rig(mode=mode)
    got = check(r, conn)
    assert not got[failing].ok and text in got[failing].detail, got[failing].detail
    assert all(i.ok for n, i in got.items() if n != failing), {n: i.detail for n, i in got.items()}


def test_thinking_that_is_really_on_is_caught_through_the_host_shaping(rig, conn):
    # this endpoint thinks unless told enable_thinking=false: HERA's shaping turns it off ...
    off = rig(mode="think_unless_off")
    assert check(off, conn)["thinking_off"].ok
    # ... and with thinking configured ON the same endpoint is caught
    on = rig(mode="think_unless_off", enable_thinking=True)
    item = check(on, conn)["thinking_off"]
    assert not item.ok and "thinking is ON" in item.detail


def test_reasoning_findings_names_fields_never_content():
    raws = [{"choices": [{"message": {"content": "x", "reasoning": "secret thoughts"}}]},
            {"choices": [{"message": {"content": "a</think>b", "thinking": ""}}]}, {"bad": 1}]
    found = reasoning_findings(raws)
    assert found == ["<think> in content", "reasoning"] and "secret" not in " ".join(found)
    assert reasoning_findings([]) == []


def test_a_host_that_cannot_start_is_an_error_not_a_conformance_result(rig, conn):
    r = rig(mode="fail_start")
    with pytest.raises(HostStartError):
        run_checks(r.host, r.provider(conn))


def test_output_formats():
    items = [CheckItem("models", True, "1 model(s)"), CheckItem("chat", False, "no text")]
    text = hostcheck.format_text(items, runtime="mlx", url="http://127.0.0.1:1")
    assert "PASS  models" in text and "FAIL  chat" in text and text.endswith("result: 1 of 2 passed")
    data = json.loads(hostcheck.to_json(items, runtime="mlx", url="http://127.0.0.1:1"))
    assert data["passed"] is False and data["checks"][1] == {"name": "chat", "ok": False, "detail": "no text"}


# ---- the CLI ----------------------------------------------------------------------------------------------------
@pytest.fixture
def cli_host(hera_home, tmp_path, monkeypatch):
    monkeypatch.setattr(modelhost, "available_memory_bytes", lambda: GB20)
    port = free_port()
    assert cli.main(["init"]) == 0

    def write(mode="normal", extra=""):
        cmd = json.dumps([sys.executable, "-I", str(FAKE), "--port", "{port}", "--mode", mode, "--record",
                          str(tmp_path / "cli.jsonl")])
        (hera_home / "hera.toml").write_text(
            f"[local_model]\ncommand = {cmd}\nport = {port}\nstartup_timeout_s = 20\n{extra}\n"
            f"[providers.local-llm]\nkind = 'openai_compat'\nurl = 'http://127.0.0.1:{port}/v1/chat/completions'\n"
            "model = 'fake-9b'\nlocal = true\ntier = 'local'\n")
        return port
    return write


def test_cli_check_prints_pass_per_item_and_evicts_the_host(cli_host, capsys):
    port = cli_host()
    assert cli.main(["host", "check"]) == 0
    out = capsys.readouterr().out
    assert [l.split()[1] for l in out.splitlines() if l.startswith("PASS")] == NAMES
    assert "runtime: command" in out and f"endpoint: http://127.0.0.1:{port}" in out and "5 of 5 passed" in out
    assert cli.main(["host", "status"]) == 0 and "port_in_use: False" in capsys.readouterr().out


def test_cli_check_json_and_exit_1_when_thinking_is_on(cli_host, capsys):
    cli_host(mode="think_field")
    assert cli.main(["host", "check", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["passed"] is False
    assert [c["ok"] for c in data["checks"]] == [True, True, True, True, False]


def test_cli_check_exit_3_when_the_host_cannot_start_and_2_without_a_local_provider(cli_host, capsys, hera_home):
    cli_host(mode="fail_start")
    assert cli.main(["host", "check"]) == 3
    assert "exited during startup" in capsys.readouterr().err
    port = cli_host()
    toml = (hera_home / "hera.toml").read_text().replace(f"127.0.0.1:{port}/v1", "192.168.1.9:9/v1")
    (hera_home / "hera.toml").write_text(toml)
    assert cli.main(["host", "check"]) == 2
    assert "points at the model host's" in capsys.readouterr().err       # a non-loopback provider is never used


def test_cli_check_through_a_runtime_port_reports_the_runtime(hera_home, tmp_path, capsys, monkeypatch):
    import stat
    monkeypatch.setattr(modelhost, "available_memory_bytes", lambda: GB20)
    exe = tmp_path / "fake-mlx"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} -I {FAKE} \"$@\"\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    port = free_port()
    assert cli.main(["init"]) == 0
    from hera.modelpolicy import add_entry                    # SEC.3: only a model listed in models.lock
    header = b'{"__metadata__":{}}'
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0" * 8)
    add_entry(tmp_path / "m" / "model.safetensors")
    (hera_home / "hera.toml").write_text(
        f'[local_model]\nruntime = "mlx"\nmodel = "{tmp_path / "m"}"\nport = {port}\nstartup_timeout_s = 20\n'
        f'[local_model.runtimes.mlx]\nexecutable = "{exe}"\nextra_args = ["--record", "{tmp_path / "r.jsonl"}"]\n'
        f"[providers.local-llm]\nkind = 'openai_compat'\nurl = 'http://127.0.0.1:{port}/v1/chat/completions'\n"
        "model = 'fake-9b'\nlocal = true\ntier = 'local'\n")
    assert cli.main(["host", "check"]) == 0
    assert "runtime: mlx" in capsys.readouterr().out
