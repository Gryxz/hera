"""`hera probe api <dest>` and `hera probe local` (E0). No real provider: the api side talks to a scripted
127.0.0.1 server through the gateway, the local side to tests/fake_model_server.py through the model host.
Invented data only."""
import json
import sys

import pytest

from hera import cli, modelhost, paths, probe
from hera.modelhost import HostError, HostSettings, ModelHost
from hera.privacy.gateway import Gateway
from hera.store import db
from scripted_llm import ScriptedLLM, step
from test_modelhost import FAKE, GB20, free_port, requests_seen

SECRET = "sk-invented-" + "probe-test-key-0077"
CANARY = "zebra-canary-reply-text"            # a reply body must never be printed


def write_home(tmp_path, monkeypatch, body: str):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    assert cli.main(["init"]) == 0
    paths.config_path().write_text(
        "[prices.tiers.cheap]\ninput = 1.0\noutput = 4.0\n[prices.tiers.default]\ninput = 2.0\noutput = 10.0\n"
        "[prices.tiers.local]\ninput = 0.0\noutput = 0.0\n" + body, encoding="utf-8")


def api_toml(url: str, budget: str = "") -> str:
    return (budget + f'[providers.p]\nkind = "openai_compat"\nurl = "{url}"\nmodel = "m"\n'
            'key_env = "PROBE_KEY_VAR"\ntier = "cheap"\n')


def rows(sql: str):
    conn = db.connect(paths.db_path())
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


@pytest.fixture
def llm():
    s = ScriptedLLM("openai", [step(CANARY, usage=(30, 3)), step(CANARY, usage=(30, 3))])
    yield s
    s.close()


@pytest.fixture
def spies(monkeypatch):
    """Count every gateway send / POST and every model-host n_probs call."""
    seen = {"send": [], "post": [], "nprobs": []}
    send, post, nprobs = Gateway.send, Gateway._post, ModelHost.n_probs_completion

    def spy_send(self, name, *a, **kw):
        seen["send"].append(name)
        return send(self, name, *a, **kw)

    def spy_post(self, dest, payload):
        seen["post"].append((dest.name, payload))
        return post(self, dest, payload)

    def spy_nprobs(self, *a, **kw):
        seen["nprobs"].append(kw.get("n_probs"))
        return nprobs(self, *a, **kw)
    monkeypatch.setattr(Gateway, "send", spy_send)
    monkeypatch.setattr(Gateway, "_post", spy_post)
    monkeypatch.setattr(ModelHost, "n_probs_completion", spy_nprobs)
    return seen


# ---- api ---------------------------------------------------------------------------------------------------
def test_api_probe_goes_through_the_gateway_and_ledger_and_prints_shape_only(tmp_path, monkeypatch, capsys,
                                                                              llm, spies):
    write_home(tmp_path, monkeypatch, api_toml(llm.url))
    monkeypatch.setenv("PROBE_KEY_VAR", SECRET)
    capsys.readouterr()
    assert cli.main(["probe", "api", "p"]) == 0
    out, err = capsys.readouterr()
    rep = json.loads(out)
    assert rep["ok"] is True and rep["destination"] == "p" and rep["input_tokens"] == 30
    assert rep["response_shape"].startswith("{") and "choices" in rep["response_shape"]
    assert CANARY not in out + err and SECRET not in out + err and "ready" not in out
    # (1) exactly one request reached the server, and it went out through the gateway's POST
    assert len(llm.requests) == 1 and spies["send"] == ["p"] and [d for d, _ in spies["post"]] == ["p"]
    assert spies["nprobs"] == []
    # (2) one cost-ledger row and one transmission-log record
    (row,) = rows("SELECT * FROM model_calls")
    assert row["purpose"] == "probe" and row["destination"] == "p" and row["usd"] > 0
    assert rep["usd"] == pytest.approx(row["usd"])
    (tx,) = rows("SELECT * FROM transmissions")
    assert (tx["decision"], tx["destination"], tx["purpose"]) == ("sent", "p", "probe")


def test_api_payload_is_the_fixed_public_string(tmp_path, monkeypatch, capsys, llm, spies):
    write_home(tmp_path, monkeypatch, api_toml(llm.url))
    monkeypatch.setenv("PROBE_KEY_VAR", SECRET)
    assert cli.main(["probe", "api", "p"]) == 0
    assert cli.main(["probe", "api", "p"]) == 0
    a, b = llm.requests
    assert a == b and [m["content"] for m in a["messages"]] == [probe.API_PROMPT.decode()]
    assert a["max_tokens"] == probe.API_MAX_TOKENS
    assert spies["post"][0][1] == spies["post"][1][1]                # byte-identical payloads
    (label,) = rows(f"SELECT * FROM labels WHERE artefact_id = '{probe.API_ARTEFACT_ID}'")
    assert label["repo_class"] == "public"


def test_api_probe_refuses_when_a_cap_would_be_exceeded(tmp_path, monkeypatch, capsys, llm, spies):
    write_home(tmp_path, monkeypatch, api_toml(llm.url, "[budget]\nper_day_usd = 0.0000001\n"))
    monkeypatch.setenv("PROBE_KEY_VAR", SECRET)
    capsys.readouterr()
    assert cli.main(["probe", "api", "p"]) == 3
    rep = json.loads(capsys.readouterr().out)
    assert rep["ok"] is False and "per-day cap" in rep["error"] and "nothing was sent" in rep["error"]
    assert llm.requests == [] and spies["send"] == [] and spies["post"] == []
    assert rows("SELECT * FROM model_calls") == [] and rows("SELECT * FROM transmissions") == []


def test_api_probe_without_a_key_names_key_env_and_makes_no_call(tmp_path, monkeypatch, capsys, llm, spies):
    write_home(tmp_path, monkeypatch, api_toml(llm.url))
    monkeypatch.delenv("PROBE_KEY_VAR", raising=False)
    capsys.readouterr()
    assert cli.main(["probe", "api", "p"]) == 2
    out, err = capsys.readouterr()
    assert "PROBE_KEY_VAR" in err and "nothing was sent" in err and out == ""
    assert llm.requests == [] and spies == {"send": [], "post": [], "nprobs": []}
    assert rows("SELECT * FROM model_calls") == [] and rows("SELECT * FROM transmissions") == []


def test_api_probe_configuration_errors(tmp_path, monkeypatch, capsys, llm, spies):
    write_home(tmp_path, monkeypatch, api_toml(llm.url)
               + '[providers.mine]\nkind = "openai_compat"\nurl = "http://127.0.0.1:9/v1/chat/completions"\n'
                 'model = "m"\nlocal = true\ntier = "local"\n')
    monkeypatch.setenv("PROBE_KEY_VAR", SECRET)
    capsys.readouterr()
    assert cli.main(["probe", "api", "missing"]) == 2 and "no provider named" in capsys.readouterr().err
    assert cli.main(["probe", "api", "mine"]) == 2 and "hera probe local" in capsys.readouterr().err
    assert llm.requests == [] and spies["send"] == []


def test_api_probe_failure_reports_shape_not_body(tmp_path, monkeypatch, capsys, spies):
    s = ScriptedLLM("openai", [{"unexpected": {"secret_text": CANARY}}])
    try:
        write_home(tmp_path, monkeypatch, api_toml(s.url))
        monkeypatch.setenv("PROBE_KEY_VAR", SECRET)
        capsys.readouterr()
        assert cli.main(["probe", "api", "p"]) == 3
        out, err = capsys.readouterr()
        rep = json.loads(out)
        assert rep["ok"] is False and "secret_text" in rep["response_shape"] and CANARY not in out + err
        assert len(s.requests) == 1 and len(spies["post"]) == 1
    finally:
        s.close()


def test_api_transport_error_that_may_have_arrived_is_reported(tmp_path, monkeypatch, capsys, llm):
    from hera.privacy.gateway import SendResult
    write_home(tmp_path, monkeypatch, api_toml(llm.url))
    monkeypatch.setenv("PROBE_KEY_VAR", SECRET)
    posts = []

    def reset_after_send(self, dest, payload):
        posts.append(dest.name)
        return SendResult(sent=False, reason="transport error: ConnectionResetError", transport_error=True,
                          may_have_arrived=True)
    monkeypatch.setattr(Gateway, "_post", reset_after_send)
    capsys.readouterr()
    assert cli.main(["probe", "api", "p"]) == 3
    rep = json.loads(capsys.readouterr().out)
    assert rep["ok"] is False and rep["sent"] is False and rep["may_have_arrived"] is True and posts == ["p"]
    (row,) = rows("SELECT * FROM model_calls")
    assert row["purpose"] == "probe:transport_error:estimated" and row["usd"] > 0
    assert rep["usd"] == pytest.approx(row["usd"])


def test_key_problem_never_contains_a_key_value():
    from hera.config import ProviderSpec
    spec = ProviderSpec(name="p", kind="openai_compat", url="https://api.example.invalid/v1", model="m",
                        key_env="SOME_KEY", tier="cheap")
    assert probe.key_problem("p", spec, {"SOME_KEY": SECRET}) == ""
    assert "SOME_KEY" in probe.key_problem("p", spec, {})
    assert SECRET not in probe.key_problem("p", spec, {"OTHER": SECRET})


# ---- local -------------------------------------------------------------------------------------------------
@pytest.fixture
def local_home(tmp_path, monkeypatch):
    monkeypatch.setattr(modelhost, "available_memory_bytes", lambda: GB20)
    record = tmp_path / "fake.jsonl"

    def write(mode="normal"):
        port = free_port()
        cmd = json.dumps([sys.executable, "-I", str(FAKE), "--port", "{port}", "--mode", mode,
                          "--record", str(record)])
        write_home(tmp_path, monkeypatch,
                   f"[local_model]\ncommand = {cmd}\nport = {port}\nstartup_timeout_s = 20\n"
                   f"[providers.local-llm]\nkind = 'openai_compat'\n"
                   f"url = 'http://127.0.0.1:{port}/v1/chat/completions'\nmodel = 'fake-9b'\nlocal = true\n"
                   "tier = 'local'\n")
        return record
    return write


def test_local_probe_against_the_fake_server_reports_json_and_says_unusable(local_home, capsys, spies):
    record = local_home()
    capsys.readouterr()
    code = cli.main(["probe", "local"])
    out, err = capsys.readouterr()
    rep = json.loads(out)
    # (4) the JSON report; (5) the fake server ignores n_probs: no probabilities, so no option tokens
    assert {"ok", "response_shape", "option_tokens_present"} <= set(rep)
    assert rep["ok"] is True and rep["option_tokens_present"] is False and rep["usable_for_score"] is False
    assert "unusable" in rep["note"] and "nothing is guessed" in rep["note"] and code == 1
    assert "choices" in rep["response_shape"] and "fake reply" not in out + err
    # (1) through the model host only: one n_probs call, one POST seen by the server, no gateway send
    assert spies["nprobs"] == [probe.LOCAL_N_PROBS] and spies["send"] == [] and spies["post"] == []
    (req,) = [r for r in requests_seen(record) if r["path"] == "/v1/chat/completions"]
    body = req["body"]
    assert body["messages"] == [{"role": "user", "content": probe.LOCAL_PROMPT}]        # (6) fixed string
    assert body["n_probs"] == probe.LOCAL_N_PROBS and body["logprobs"] is True and body["max_tokens"] == 1
    assert body["model"] == "fake-9b" and body["chat_template_kwargs"] == {"enable_thinking": False}
    assert cli.main(["host", "status"]) == 0 and "port_in_use: False" in capsys.readouterr().out   # evicted


def test_local_probe_when_the_host_cannot_start(local_home, capsys, spies):
    local_home("fail_start")
    capsys.readouterr()
    assert cli.main(["probe", "local"]) == 3
    rep = json.loads(capsys.readouterr().out)
    assert rep["ok"] is False and rep["option_tokens_present"] is False and rep["error"]


def test_local_probe_needs_a_model_host(tmp_path, monkeypatch, capsys):
    write_home(tmp_path, monkeypatch, "")
    capsys.readouterr()
    assert cli.main(["probe", "local"]) == 2 and "[local_model]" in capsys.readouterr().err


def test_the_helper_is_loopback_only_and_takes_the_lease(tmp_path, monkeypatch):
    port = free_port()
    record = tmp_path / "r.jsonl"
    s = HostSettings(command=(sys.executable, "-I", str(FAKE), "--port", "{port}", "--record", str(record)),
                     port=port, startup_timeout_s=20)
    host = ModelHost(s, home=tmp_path / "home", memory=lambda: GB20, owner_check=lambda p, g: ("ours", ""))
    seen = []
    real = modelhost.http.client.HTTPConnection

    def conn(host_, port_, **kw):
        seen.append((host_, port_))
        return real(host_, port_, **kw)
    monkeypatch.setattr(modelhost.http.client, "HTTPConnection", conn)
    try:
        status, body = host.n_probs_completion("x", n_probs=3)
        assert status == 200 and json.loads(body)["choices"]
        assert seen and all(h == "127.0.0.1" and p == port for h, p in seen)
        with host.lease():
            with pytest.raises(HostError):                  # HostBusy: one generation at a time
                host.n_probs_completion("x", n_probs=3)
        for bad in (0, 101, True, "3"):
            with pytest.raises(ValueError):
                host.n_probs_completion("x", n_probs=bad)
    finally:
        host.evict("test end")


# ---- the pure reading of a reply ---------------------------------------------------------------------------
def _openai_logprobs(tokens):
    return {"choices": [{"message": {"content": "A"}, "logprobs": {"content": [
        {"token": tokens[0], "logprob": -0.1,
         "top_logprobs": [{"token": t, "logprob": -0.1 - i} for i, t in enumerate(tokens)]}]}}]}


@pytest.mark.parametrize("obj", [
    _openai_logprobs([" A", "B", "C"]),
    {"content": "A", "completion_probabilities": [{"content": "A", "probs": [
        {"tok_str": "A", "prob": 0.8}, {"tok_str": " B", "prob": 0.1}]}]},
    {"content": "A", "completion_probabilities": [{"token": "A", "logprob": -0.2, "top_logprobs": [
        {"token": "A", "logprob": -0.2}, {"token": "B", "logprob": -2.0}]}]},
    {"choices": [{"message": {"content": "A"}, "completion_probabilities": [{"top_probs": [
        {"token": "B", "prob": 0.3}, {"token": "A", "prob": 0.6}]}]}]},
])
def test_option_tokens_present_in_each_documented_shape(obj):
    rep = probe.local_result(200, json.dumps(obj).encode())
    assert rep["ok"] and rep["option_tokens_present"] is True and rep["usable_for_score"] is True


def test_no_probabilities_is_unusable_even_when_the_text_is_an_option():
    body = json.dumps({"choices": [{"message": {"content": "A"}}]}).encode()
    rep = probe.local_result(200, body)
    assert rep["ok"] and rep["option_tokens_present"] is False and rep["candidates_reported"] == 0
    assert "unusable" in rep["note"]


def test_a_missing_option_token_is_named_and_unusable():
    rep = probe.local_result(200, json.dumps(_openai_logprobs(["A", "C", "D"])).encode())
    assert rep["option_tokens_present"] is False and "B" in rep["note"] and "unusable" in rep["note"]


@pytest.mark.parametrize("status, body", [(404, b'{"error": {"message": "not found"}}'), (200, b"not json"),
                                          (200, b"[1, 2]")])
def test_a_bad_reply_is_not_ok(status, body):
    rep = probe.local_result(status, body)
    assert rep["ok"] is False and rep["option_tokens_present"] is False and "not found" not in json.dumps(rep)


def test_candidates_without_numeric_probabilities_do_not_count():
    obj = {"completion_probabilities": [{"probs": [{"tok_str": "A", "prob": "high"}, {"tok_str": "B"}]}]}
    assert probe.first_token_candidates(obj) is None
    assert probe.local_result(200, json.dumps(obj).encode())["option_tokens_present"] is False
