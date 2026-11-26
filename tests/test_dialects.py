"""Dialects: request bytes unchanged for the defaults, every recorded reply shape normalised or
refused with a typed error, billing of odd replies, selection from hera.toml, and the extended
`hera providers check`. Fixtures: tests/fixtures/provider_shapes/<dialect>/<case>.json."""
import json
from pathlib import Path

import pytest

from hera import cli, config, paths
from hera.config import Budget, Config, ProviderSpec
from hera.ledger import Ledger
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.providers import (AnthropicProvider, GrokProvider, Message, OpenAICompatProvider, ProviderError,
                            ReplyRejected, build_providers)
from hera.providers.base import unusable_kind
from hera.providers.dialects import (BUILTIN, DEFAULT_FOR_KIND, classify_http, default_dialect, get_dialect,
                                     shape_of, suggest_dialect)
from hera.providers.normalise import normalise_calls, parse_anthropic, parse_openai
from hera.providers.registry import _headers
from hera.types import ModelReply
import dialect_scenarios
from scripted_llm import ScriptedLLM, step
from test_providers import Env as PEnv, Mock, PRICES
from test_registry import SECRET, write_home

FIXTURES = Path(__file__).parent / "fixtures" / "provider_shapes"
FILES = sorted(FIXTURES.glob("*/*.json"))
REQUIRED_CASES = ("plain", "tool_call", "parallel_tool_calls", "no_argument_tool_call", "reasoning_present",
                  "length_stop")
SENTINEL = "private thoughts"


# ---- default dialects change nothing on the wire ------------------------------------------------------
def test_default_dialects_put_the_same_bytes_on_the_wire_as_before_dialects_existed(conn):
    """The golden file was written by the adapters as they were before this layer (same scenarios)."""
    golden = json.loads((FIXTURES / "request_golden.json").read_text(encoding="utf-8"))
    mock = Mock()
    try:
        now = dialect_scenarios.build_all(PEnv(conn, mock))
    finally:
        mock.close()
    assert set(now) == set(golden) and len(golden) == 48
    for name in golden:
        assert now[name] == golden[name], name


def test_each_adapter_kind_has_a_default_dialect_that_fits_it():
    assert DEFAULT_FOR_KIND == {"openai_compat": "openai_generic", "anthropic": "anthropic", "grok": "grok"}
    for kind, name in DEFAULT_FOR_KIND.items():
        assert default_dialect(kind).name == name


def test_naming_the_default_dialect_changes_nothing(conn):
    mock = Mock()
    try:
        env = PEnv(conn, mock)
        msgs = dialect_scenarios.conversation()
        for cls, name, mid in ((OpenAICompatProvider, "openai_generic", "m"), (AnthropicProvider, "anthropic", "m"),
                               (GrokProvider, "grok", "m")):
            plain = cls("prov", "cheap", mid, env.gw, env.ledger)
            named = cls("prov", "cheap", mid, env.gw, env.ledger, dialect=get_dialect(name))
            tools = plain.render_tools(dialect_scenarios.SPECS)
            assert plain._build(msgs, 50, tools, {"temperature": 0.1}) == named._build(msgs, 50, tools, {"temperature": 0.1})
    finally:
        mock.close()


def test_a_dialect_of_the_wrong_family_is_refused(conn):
    mock = Mock()
    try:
        env = PEnv(conn, mock)
        with pytest.raises(ValueError):
            AnthropicProvider("prov", "cheap", "m", env.gw, env.ledger, dialect=get_dialect("openai"))
        with pytest.raises(ValueError):
            OpenAICompatProvider("prov", "cheap", "m", env.gw, env.ledger, dialect=get_dialect("anthropic"))
    finally:
        mock.close()


# ---- the records themselves ---------------------------------------------------------------------------
def test_every_dialect_cites_a_source_and_date_and_names_what_it_could_not_confirm():
    assert len(BUILTIN) >= 14
    for name, d in BUILTIN.items():
        assert d.name == name and d.family in ("openai_chat", "anthropic_messages")
        assert d.source_url and d.unverified, name
        if name != "openai_generic":
            assert d.checked == "2026-11-18", name


def test_the_requested_dialects_exist():
    for want in ("openai", "anthropic", "grok", "openrouter", "gemini", "deepseek", "mistral", "groq",
                 "together", "llamacpp", "ollama", "vllm", "mlx_lm"):
        assert want in BUILTIN


def test_unknown_dialect_name_is_an_error_naming_the_choices():
    with pytest.raises(ValueError, match="known:"):
        get_dialect("nope")


def test_the_url_only_ever_suggests():
    assert suggest_dialect("https://api.groq.com/openai/v1/chat/completions") == "groq"
    assert suggest_dialect("https://openrouter.ai/api/v1/chat/completions") == "openrouter"
    assert suggest_dialect("http://127.0.0.1:11434/v1/chat/completions") == "ollama"
    assert suggest_dialect("https://my-own-host.example/v1/chat/completions") == ""
    assert suggest_dialect("not a url") == ""


# ---- fixture corpus -----------------------------------------------------------------------------------
def test_fixture_corpus_covers_every_dialect_and_case():
    assert len(FILES) >= 190
    for name in BUILTIN:
        have = {p.stem for p in (FIXTURES / name).glob("*.json")}
        for case in REQUIRED_CASES:
            assert case in have, (name, case)
        assert any(c.startswith("error_") for c in have), name
    adv = {p.stem for p in FILES if p.stem.startswith("adv_")}
    for need in ("adv_truncated_json_arguments", "adv_arguments_as_object", "adv_missing_usage",
                 "adv_unknown_finish_reason", "adv_unexpected_extra_fields", "adv_html_error_page_with_status_200",
                 "adv_empty_body", "adv_null_content_with_tool_calls_and_stop"):
        assert need in adv, need


def _keys(o, out):
    if isinstance(o, dict):
        for k, v in o.items():
            out.add(k)
            _keys(v, out)
    elif isinstance(o, list):
        for v in o:
            _keys(v, out)
    return out


def _leaf_strings(o, out):
    if isinstance(o, str):
        out.append(o)
    elif isinstance(o, dict):
        for k, v in o.items():
            _leaf_strings(v, out)
    elif isinstance(o, list):
        for v in o:
            _leaf_strings(v, out)
    return out


@pytest.mark.parametrize("path", FILES, ids=[f"{p.parent.name}/{p.stem}" for p in FILES])
def test_fixture(path):
    f = json.loads(path.read_text(encoding="utf-8"))
    assert f["provenance"] in ("documented-example", "from-documented-fields", "adversarial")
    assert f["source"] and f["checked"], "every fixture cites a source and a date"
    d = BUILTIN[f["dialect"]]
    body = f["body_text"].encode() if "body_text" in f else json.dumps(f["body"]).encode()
    e = f["expect"]
    keys = _keys(f.get("body"), set())
    strings = [s for s in _leaf_strings(f.get("body"), []) if len(s) >= 8 and s not in keys]
    if e["kind"] == "http_error":
        assert classify_http(d, f["status"], body) == e["error_kind"]
        shape = shape_of(body)
        assert not any(s in shape for s in strings), "the shape must carry no value"
        return
    parse = parse_anthropic if d.family == "anthropic_messages" else parse_openai
    if e["kind"] == "rejected":
        with pytest.raises(ReplyRejected) as ei:
            parse(d, body)
        r = ei.value
        assert (r.kind, r.had_reply, r.usage_reported) == (e["error_kind"], e["had_reply"], e["usage_reported"])
        u = r.usage
        assert [u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens] == e["usage"]
        assert not any(s in r.shape for s in strings) and SENTINEL not in str(r)
        return
    reply = parse(d, body)
    u = reply.usage
    assert reply.text == e["text"]
    assert reply.end_reason == e["end_reason"]
    assert [u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens] == e["usage"]
    assert reply.usage_reported is e["usage_reported"]
    assert reply.reasoning_seen is e["reasoning_seen"]
    calls = normalise_calls(d, reply)
    assert [(c.name, c.arguments) for c in calls] == [(c["name"], c["arguments"]) for c in e["calls"]]
    assert sum(c.name == "__invalid__" for c in calls) == e["invalid_calls"]
    assert len({c.id for c in calls}) == len(calls) and all(c.id for c in calls)
    assert unusable_kind(reply) == e["unusable"]
    assert SENTINEL not in reply.text and SENTINEL not in repr(calls) and SENTINEL not in repr(reply.usage)


# ---- requests under named dialects ---------------------------------------------------------------------
def _provider(conn, cls, dialect, model="model-x", tier="cheap"):
    mock = Mock()
    env = PEnv(conn, mock)
    mock.close()
    return cls("prov", tier, model, env.gw, env.ledger, dialect=get_dialect(dialect))


def _body(p, opts=None, tools=True, max_tokens=50):
    t = p.render_tools(dialect_scenarios.SPECS) if tools else ()
    return json.loads(p._build(dialect_scenarios.conversation(), max_tokens, t, dict(opts or {})))


def test_openai_dialect_sends_max_completion_tokens(conn):
    b = _body(_provider(conn, OpenAICompatProvider, "openai"))
    assert b["max_completion_tokens"] == 50 and "max_tokens" not in b


def test_model_regex_picks_the_parameter(conn):
    from dataclasses import replace
    d = replace(get_dialect("openai_generic"), completion_param_models=r"o\d")
    assert d.token_param_for("o3-example") == "max_completion_tokens"
    assert d.token_param_for("gpt-example") == "max_tokens"


def test_deepseek_dialect_turns_thinking_off_because_reasoning_cannot_be_sent_back(conn):
    b = _body(_provider(conn, OpenAICompatProvider, "deepseek"))
    assert b["thinking"] == {"type": "disabled"} and b["max_tokens"] == 50
    assert "thinking" not in _body(_provider(conn, OpenAICompatProvider, "openai_generic"))


def test_a_dialect_default_body_never_leaks_between_requests(conn):
    p = _provider(conn, OpenAICompatProvider, "deepseek")
    b = _body(p)
    b["thinking"]["type"] = "enabled"
    assert _body(p)["thinking"] == {"type": "disabled"} and get_dialect("deepseek").default_body["thinking"]["type"] == "disabled"


def test_ollama_drops_tool_choice_and_groq_uses_max_completion_tokens(conn):
    assert "tool_choice" not in _body(_provider(conn, OpenAICompatProvider, "ollama"), {"tool_choice": "auto"})
    assert "tool_choice" in _body(_provider(conn, OpenAICompatProvider, "openai"), {"tool_choice": "auto"})
    assert _body(_provider(conn, OpenAICompatProvider, "groq"))["max_completion_tokens"] == 50


def test_grok_dialect_on_the_generic_adapter_matches_the_grok_adapter(conn):
    opts = {"stop": ["x"], "temperature": 0.3}
    a = _provider(conn, OpenAICompatProvider, "grok")
    g = _provider(conn, GrokProvider, "grok")
    assert a._build(dialect_scenarios.conversation(), 50, (), dict(opts)) == g._build(dialect_scenarios.conversation(), 50, (), dict(opts))


def test_parallel_calls_can_be_switched_off_where_the_dialect_has_a_switch(conn):
    assert _body(_provider(conn, OpenAICompatProvider, "openai"), {"parallel_tool_calls": False})["parallel_tool_calls"] is False
    assert "parallel_tool_calls" not in _body(_provider(conn, OpenAICompatProvider, "ollama"), {"parallel_tool_calls": False})
    b = _body(_provider(conn, AnthropicProvider, "anthropic"), {"parallel_tool_calls": False})
    assert b["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    b = _body(_provider(conn, AnthropicProvider, "anthropic"), {"parallel_tool_calls": False, "tool_choice": {"type": "any"}})
    assert b["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    assert "tool_choice" not in _body(_provider(conn, AnthropicProvider, "anthropic"), {"parallel_tool_calls": False}, tools=False)


def test_system_role_is_rewritten_only_when_a_dialect_says_so(conn):
    from dataclasses import replace
    p = _provider(conn, OpenAICompatProvider, "openai")
    p.dialect = replace(p.dialect, system_role="developer")
    assert _body(p)["messages"][0]["role"] == "developer"
    assert _body(_provider(conn, OpenAICompatProvider, "openai"))["messages"][0]["role"] == "system"


# ---- classification of error answers ------------------------------------------------------------------
@pytest.mark.parametrize("status,body,kind", [
    (429, {"error": {"type": "insufficient_quota"}}, "billing"),
    (429, {"error": {"type": "rate_limit_error"}}, "rate_limit"),
    (400, {"error": {"code": "context_length_exceeded"}}, "context_length"),
    (400, {"error": {"message": "prompt is too long: 5 tokens > 3"}}, "context_length"),
    (413, {}, "context_length"), (401, {}, "auth"), (403, {}, "auth"), (404, {}, "invalid_request"),
    (500, {}, "server"), (503, {}, "overloaded"), (529, {}, "overloaded"), (504, {}, "timeout"),
    (402, {}, "billing"), (418, {}, "invalid_request"), (302, {}, "http_error")])
def test_http_classification(status, body, kind):
    assert classify_http(get_dialect("openai_generic"), status, json.dumps(body).encode()) == kind


def test_classification_survives_garbage_bodies():
    for body in (b"", b"<html>", b"[1,2]", b'{"error": 5}', b'{"error": {"type": null, "message": 7}}', b"\xff\xfe"):
        assert classify_http(get_dialect("openai"), 400, body) == "invalid_request"


def test_shape_is_keys_and_types_only():
    s = shape_of(json.dumps({"choices": [{"message": {"content": "my secret text", "tool_calls": []}}],
                             "usage": {"prompt_tokens": 12345}, "weird key with spaces and secret": 1}).encode())
    assert "secret" not in s and "12345" not in s and "choices" in s and "prompt_tokens:num" in s and "<key>" in s
    assert shape_of(b"") == "empty body" and shape_of(b"<html>x</html>").startswith("HTML page")
    assert shape_of(b"hello").startswith("not JSON")
    assert len(shape_of(json.dumps({f"k{i}": {"a": {"b": {"c": {"d": {"e": 1}}}}} for i in range(100)}).encode())) <= 600


# ---- billing of replies that cannot be used -------------------------------------------------------------
@pytest.fixture
def mock():
    m = Mock()
    yield m
    m.close()


@pytest.fixture
def env(conn, mock):
    return PEnv(conn, mock)


def _go(env, tier="cheap", **kw):
    return env.openai(tier=tier).complete([env.msg("user", "u", "q")], max_tokens=100, task_id="t", **kw)


def test_a_reply_that_cannot_be_read_but_reported_usage_is_billed_as_reported(env, mock):
    mock.json(choices=[{"message": {"content": {"a": 1}}}], usage={"prompt_tokens": 30, "completion_tokens": 9})
    with pytest.raises(ProviderError) as ei:
        _go(env)
    assert ei.value.kind == "malformed" and "a" not in str(ei.value).replace("malformed provider response", "")
    (row,) = env.calls()
    assert row["purpose"] == "implement:rejected:malformed" and (row["input_tokens"], row["output_tokens"]) == (30, 9)


def test_a_billed_reply_with_unreadable_usage_is_billed_the_estimate_not_zero(env, mock):
    mock.json(choices=[], usage={"prompt_tokens": "lots"})
    with pytest.raises(ProviderError) as ei:
        _go(env)
    assert ei.value.kind == "no_reply"
    (row,) = env.calls()
    assert row["purpose"] == "implement:rejected:no_reply:estimated" and row["output_tokens"] == 100 and row["usd"] > 0


def test_local_tier_estimate_is_free(conn, mock):
    e = PEnv(conn, mock, local=True)
    mock.json(choices=[], usage={"prompt_tokens": "lots"})
    with pytest.raises(ProviderError):
        e.openai(tier="local").complete([e.msg("user", "u", "q")], max_tokens=100)
    assert e.calls()[0]["usd"] == 0


@pytest.mark.parametrize("raw,kind", [(b"", "empty_body"), (b"<html>gateway</html>", "html_body"), (b"nope", "not_json"),
                                      (b'{"error": {"message": "x"}}', "error_body")])
def test_a_body_that_is_not_a_model_reply_leaves_a_zero_row_and_a_typed_error(env, mock, raw, kind):
    mock.status, mock.reply = 200, raw
    with pytest.raises(ProviderError) as ei:
        _go(env)
    assert ei.value.kind == kind and ei.value.status == 200
    (row,) = env.calls()
    assert row["purpose"] == "implement:unparsed" and row["usd"] == 0


def test_refusal_is_recorded_first_and_then_raised(env, mock):
    mock.json(choices=[{"message": {"content": None, "refusal": "No."}, "finish_reason": "stop"}],
              usage={"prompt_tokens": 30, "completion_tokens": 3})
    with pytest.raises(ReplyRejected) as ei:
        _go(env)
    assert ei.value.kind == "refusal" and "No." not in str(ei.value)
    (row,) = env.calls()
    assert row["purpose"] == "implement" and (row["input_tokens"], row["output_tokens"]) == (30, 3)


def test_length_with_nothing_visible_is_a_truncation_error_after_billing(env, mock):
    mock.json(choices=[{"message": {"content": ""}, "finish_reason": "length"}], usage={"prompt_tokens": 30, "completion_tokens": 100})
    with pytest.raises(ReplyRejected) as ei:
        _go(env)
    assert ei.value.kind == "truncated" and env.calls()[0]["output_tokens"] == 100


def test_unreported_usage_with_hidden_reasoning_is_billed_the_whole_limit(env, mock):
    mock.json(choices=[{"message": {"content": "<think>long long long</think>ok"}}])
    reply = _go(env)
    assert reply.text == "ok" and reply.reasoning_seen
    (row,) = env.calls()
    assert row["purpose"] == "implement:estimated" and row["output_tokens"] == 100


def test_unreported_usage_without_reasoning_keeps_todays_estimate(env, mock):
    mock.json(choices=[{"message": {"content": "x" * 40}}])
    _go(env)
    assert env.calls()[0]["output_tokens"] == 14    # ceil(40/3): the conservative pre-call rate


def test_http_errors_carry_a_kind_and_a_shape_but_no_text(env, mock):
    mock.json(status=429, error={"message": "private thoughts here", "type": "rate_limit_error"})
    with pytest.raises(ProviderError) as ei:
        _go(env)
    e = ei.value
    assert (e.status, e.kind) == (429, "rate_limit") and e.shape == "{error:{message:str,type:str}}"
    assert "private" not in e.shape


def test_reasoning_text_never_reaches_the_ledger_the_logs_or_the_reply(conn, env, mock):
    mock.json(choices=[{"message": {"content": "answer", "reasoning_content": SENTINEL, "reasoning": SENTINEL}}],
              usage={"prompt_tokens": 3, "completion_tokens": 3})
    reply = _go(env)
    assert reply.text == "answer" and reply.reasoning_seen and SENTINEL not in repr(reply)
    assert SENTINEL not in "\n".join(conn.iterdump())


def test_a_reply_with_content_parts_is_read_not_rejected(env, mock):
    mock.json(choices=[{"message": {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}}],
              usage={"prompt_tokens": 3, "completion_tokens": 3})
    assert _go(env).text == "ab"


def test_anthropic_refusal_and_thinking(env, mock):
    mock.json(content=[{"type": "thinking", "thinking": SENTINEL, "signature": "s"}], stop_reason="refusal",
              usage={"input_tokens": 4, "output_tokens": 2})
    with pytest.raises(ReplyRejected) as ei:
        env.anthropic().complete([env.msg("user", "u", "q")], max_tokens=10)
    assert ei.value.kind == "refusal" and SENTINEL not in str(ei.value) + ei.value.shape


def test_the_loop_treats_a_rejected_reply_as_a_provider_error(conn, toy):
    import test_agent_loop as tal
    llm = ScriptedLLM("openai", [])
    try:
        env = tal.make_env(conn, toy, llm)

        def refuse(*a, **k):
            raise ReplyRejected("the provider refused the request", status=200, kind="refusal")
        env.provider.complete = refuse
        res = env.run()
        assert res.status == "provider_error" and res.reason == "provider error (HTTP 200)"
    finally:
        llm.close()


def test_a_whole_attempt_runs_on_replies_in_a_quirky_shape(conn, toy):
    """No call ids, arguments as an object, thinking in tags and in reasoning_content: the loop still
    runs the tool, answers with HERA's own ids and never sends the reasoning back."""
    import test_agent_loop as tal
    quirky = {"model": "m", "choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "<think>" + SENTINEL + "</think>Looking.", "reasoning_content": SENTINEL,
        "tool_calls": [{"type": "function", "function": {"name": "list_files", "arguments": {"path": "."}}}]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                  "completion_tokens_details": {"reasoning_tokens": 5}, "total_tokens": 125}}
    done = {"model": "m", "choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "Done."}],
        "tool_calls": [{"id": "x", "type": "function", "function": {
            "name": "submit", "arguments": json.dumps({"summary": "s", "declared_scope": []})}}]}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 10}}
    llm = ScriptedLLM("openai", [quirky, done])
    try:
        env = tal.make_env(conn, toy, llm)
        res = env.run()
        assert res.status == "submitted" and res.turns == 2
        second = llm.requests[1]["messages"]
        assert second[-2]["role"] == "assistant" and second[-2]["tool_calls"][0]["id"] == "call_0"
        assert second[-2]["content"] == "Looking." and second[-1]["tool_call_id"] == "call_0"
        assert SENTINEL not in json.dumps(llm.requests) and SENTINEL not in "\n".join(conn.iterdump())
        rows = env.calls()
        assert (rows[0]["input_tokens"], rows[0]["output_tokens"]) == (100, 25)      # reasoning tokens added: total says so
    finally:
        llm.close()


# ---- selection from hera.toml ---------------------------------------------------------------------------
def test_config_accepts_a_dialect_name_and_refuses_bad_ones(tmp_path):
    def load(body):
        p = tmp_path / "c.toml"
        p.write_text(body)
        return config.load(p)
    assert load("[providers.a]\nkind='openai_compat'\ndialect='groq'\n").providers["a"].dialect == "groq"
    assert load("[providers.a]\nkind='openai_compat'\n").providers["a"].dialect == ""
    for body in ("[providers.a]\nkind='openai_compat'\ndialect='nope'\n",
                 "[providers.a]\nkind='openai_compat'\ndialect='anthropic'\n",
                 "[providers.a]\nkind='anthropic'\ndialect='openai'\n",
                 "[providers.a]\nkind='openai_compat'\ndialect=5\n"):
        with pytest.raises(ValueError):
            load(body)


def test_registry_builds_the_named_dialect_and_defaults_otherwise(conn):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
    ledger = Ledger(conn, Budget(), PRICES)
    c = Config(Budget(), PRICES, "", {}, {}, {
        "a": ProviderSpec(name="a", kind="openai_compat", url="https://x.example.invalid/v1/chat/completions", model="m",
                          key_env="K", tier="cheap", dialect="deepseek"),
        "b": ProviderSpec(name="b", kind="openai_compat", url="https://x.example.invalid/v1/chat/completions", model="m",
                          key_env="K", tier="cheap"),
        "c": ProviderSpec(name="c", kind="anthropic", url="https://x.example.invalid/v1/messages", model="m", key_env="K",
                          tier="cheap"),
        "d": ProviderSpec(name="d", kind="grok", model="m", key_env="K", tier="cheap")})
    got = build_providers(c, gw, ledger, {"K": SECRET})
    assert [got[n].dialect.name for n in "abcd"] == ["deepseek", "openai_generic", "anthropic", "grok"]


def test_a_named_anthropic_dialect_supplies_the_version_header_unless_the_entry_sets_it():
    spec = ProviderSpec(name="a", kind="anthropic", url="https://x.example.invalid/v1/messages", model="m", dialect="anthropic")
    assert _headers(spec, {})["anthropic-version"] == "2023-06-01"
    mine = ProviderSpec(name="a", kind="anthropic", model="m", dialect="anthropic", extra_headers={"Anthropic-Version": "9"})
    h = _headers(mine, {})
    assert h["Anthropic-Version"] == "9" and "anthropic-version" not in h
    plain = ProviderSpec(name="a", kind="anthropic", model="m")
    assert "anthropic-version" not in _headers(plain, {})          # today's behaviour: nothing is added


def test_example_config_documents_the_dialect_key():
    text = (Path(__file__).resolve().parents[1] / "config" / "hera.example.toml").read_text()
    assert "dialect" in text


# ---- hera providers check ------------------------------------------------------------------------------
def _write(tmp_path, monkeypatch, url, extra=""):
    write_home(tmp_path, monkeypatch, f"""
[providers.p]
kind = "openai_compat"
url = "{url}"
model = "mock-model"
key_env = "P_KEY_VAR"
tier = "cheap"
{extra}
""")
    monkeypatch.setenv("P_KEY_VAR", SECRET)


def test_plain_check_reports_what_it_saw_and_what_it_did_not_test(tmp_path, monkeypatch, capsys):
    llm = ScriptedLLM("openai", [step("ready", usage=(30, 3))])
    try:
        _write(tmp_path, monkeypatch, llm.url)
        capsys.readouterr()
        assert cli.main(["providers", "check", "p"]) == 0
        out = capsys.readouterr().out
        assert "reply: ready" in out and "this check makes 1 call(s)" in out and "ceiling about $" in out
        assert "dialect: openai_generic (the default for this kind)" in out and "never exercised" in out
        rows = {l.split("  ")[1].strip(): l.split("  ", 2)[2].strip() for l in out.splitlines() if l.startswith("  ") and "pass" in l or "not tested" in l}
        assert "plain reply" in out and "usage present and parseable" in out
        assert out.count("not tested") == 2 and "run with --full" in out and SECRET not in out
        assert len(llm.requests) == 1
    finally:
        llm.close()


def test_full_check_runs_four_tiny_calls_and_passes_a_working_provider(tmp_path, monkeypatch, capsys):
    llm = ScriptedLLM("openai", [step("ready", usage=(30, 3)), step("1 2 3 4 5 6 7 8", usage=(30, 8)),
                                 step("", ("echo", {"text": "hello"}), usage=(40, 12)),
                                 step("The tool said hello.", usage=(50, 6))])
    try:
        _write(tmp_path, monkeypatch, llm.url)
        capsys.readouterr()
        assert cli.main(["providers", "check", "p", "--full"]) == 0
        out = capsys.readouterr().out
        assert "this check makes 4 call(s)" in out and len(llm.requests) == 4
        for cap in ("plain reply", "usage present and parseable", "token limit honoured", "tool call round trip", "thinking absent"):
            assert any(l.strip().startswith(cap) and " pass" in l for l in out.splitlines()), cap
        assert llm.requests[1]["max_tokens"] == 8 and llm.requests[2]["tools"][0]["function"]["name"] == "echo"
        last = llm.requests[3]["messages"]
        assert last[-1]["role"] == "tool" and last[-1]["content"] == "hello" and last[-2]["tool_calls"][0]["function"]["name"] == "echo"
        from hera.store import db
        conn = db.connect(paths.db_path())
        rows = conn.execute("SELECT purpose, usd FROM model_calls").fetchall()
        assert len(rows) == 4 and {r["purpose"] for r in rows} == {"provider-check"}
        total = sum(r["usd"] for r in rows)
        assert f"${total:.6f}" in out
        assert [r["decision"] for r in conn.execute("SELECT decision FROM transmissions")] == ["sent"] * 4
        conn.close()
    finally:
        llm.close()


def test_full_check_fails_a_provider_that_ignores_the_limit_or_cannot_call_tools(tmp_path, monkeypatch, capsys):
    llm = ScriptedLLM("openai", [step("ready", usage=(30, 3)), step("1 2 3 4 5 6 7 8 9 10 11 12", usage=(30, 40)),
                                 step("I would use the tool.", usage=(40, 12))])
    try:
        _write(tmp_path, monkeypatch, llm.url)
        capsys.readouterr()
        assert cli.main(["providers", "check", "p", "--full"]) == 4
        out = capsys.readouterr().out
        assert any(l.strip().startswith("token limit honoured") and "fail" in l and "40 output tokens" in l for l in out.splitlines())
        assert any(l.strip().startswith("tool call round trip") and "fail" in l and "0 call(s)" in l for l in out.splitlines())
        assert "answered in plain text" in out and "model =" in out      # the hint names the likely cause
        assert len(llm.requests) == 3
    finally:
        llm.close()


def test_full_check_stops_cleanly_at_a_budget_cap(tmp_path, monkeypatch, capsys):
    llm = ScriptedLLM("openai", [step("ready", usage=(30, 3))] * 4)
    try:
        write_home(tmp_path, monkeypatch, f"""
[budget]
per_day_usd = 0.0006
[providers.p]
kind = "openai_compat"
url = "{llm.url}"
model = "m"
key_env = "P_KEY_VAR"
tier = "cheap"
""")
        monkeypatch.setenv("P_KEY_VAR", SECRET)
        capsys.readouterr()
        rc = cli.main(["providers", "check", "p", "--full"])
        out = capsys.readouterr()
        assert rc in (0, 4) and "cap reached" in out.out and "Traceback" not in out.err
        assert 1 <= len(llm.requests) < 4
    finally:
        llm.close()


def test_check_prints_the_shape_of_a_reply_it_could_not_read_and_never_a_value(tmp_path, monkeypatch, capsys):
    m = Mock()
    try:
        m.json(choices=[], usage={"prompt_tokens": 5}, weird="private thoughts", id="resp-secret-value")
        _write(tmp_path, monkeypatch, m.url)
        capsys.readouterr()
        assert cli.main(["providers", "check", "p"]) == 3
        err = capsys.readouterr().err
        assert "response shape" in err and "choices:[empty]" in err and "usage:{prompt_tokens:num}" in err
        assert "private thoughts" not in err and "resp-secret-value" not in err and SECRET not in err
        assert "what it looks like: no_reply" in err
        m.status, m.reply = 200, b"<html><body>captive portal</body></html>"
        assert cli.main(["providers", "check", "p"]) == 3
        err = capsys.readouterr().err
        assert "HTML page" in err and "captive portal" not in err and "html_body" in err
    finally:
        m.close()


def test_check_suggests_a_dialect_from_the_url_but_does_not_apply_it(tmp_path, monkeypatch, capsys):
    llm = ScriptedLLM("openai", [step("ready", usage=(30, 3))])
    try:
        _write(tmp_path, monkeypatch, llm.url)
        from hera import cli as c
        c._print_dialect_notes(ProviderSpec(name="p", kind="openai_compat", url="https://api.groq.com/openai/v1/chat/completions"),
                               default_dialect("openai_compat"), "api.groq.com")
        out = capsys.readouterr().out
        assert 'dialect = "groq"' in out and "nothing is changed automatically" in out
    finally:
        llm.close()


def test_check_warns_about_the_anthropic_version_header_when_missing(tmp_path, monkeypatch, capsys):
    llm = ScriptedLLM("anthropic", [step("ready", usage=(30, 3))])
    try:
        write_home(tmp_path, monkeypatch, f"""
[providers.p]
kind = "anthropic"
url = "{llm.url}"
model = "m"
key_env = "P_KEY_VAR"
tier = "cheap"
""")
        monkeypatch.setenv("P_KEY_VAR", SECRET)
        capsys.readouterr()
        assert cli.main(["providers", "check", "p"]) == 0
        assert "needs the header anthropic-version" in capsys.readouterr().out
    finally:
        llm.close()
