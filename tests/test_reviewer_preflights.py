import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest


@pytest.fixture
def client(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.recovery_critics import collect_public
    return collect_public


def test_only_one_inert_render_notice_before_init(client):
    notice = dict(type="system", subtype="ui_invalidate", event="ui.render",
                  uuid=str(UUID(int=1)), session_id=str(UUID(int=2)))
    init = dict(type="system", subtype="init", tools=[], mcp_servers=[])
    message = dict(type="assistant", message={"content":[{"type":"text","text":"{}"}]})
    end = dict(type="result", subtype="success", result="{}", num_turns=1)
    def stream(*rows):
        return b"\n".join(json.dumps(r).encode() for r in rows)
    assert client.claude_result(stream(notice, init, message, end), {})["result"] == "{}"
    for prefix in [(notice,notice,init), (init,notice), (notice | {"text":"private"},init),
                   (notice | {"event":"tool.use"},init), (notice | {"uuid":"bogus"},init),
                   (notice, init | {"tools":["Read"]})]:
        with pytest.raises(ValueError):
            client.claude_result(stream(*prefix,message,end), {})


def test_codex_preview_rejects_tools_paths_and_skill_markers(client):
    root = Path("/synthetic/project")
    message = dict(type="message", role="user", content=[dict(type="input_text", text="public probe")])
    def check(rows):
        return client.preview_isolated(SimpleNamespace(stdout=json.dumps(rows).encode(), returncode=0),root)
    assert check([message])
    for prefix in [{"type":"tool_list","tools":[]}, message | {"tools":[]},
                   *(message | {"content":[{"text":s}]} for s in ["SKILL.md","/Users/example","/synthetic/project"])]:
        assert not check([prefix,message])
    assert not check([])


def test_unknown_event_diagnostic_contains_no_payload(client):
    record = {}
    with pytest.raises(ValueError):
        client.claude_result(b'{"type":"system","subtype":"synthetic_marker","text":"private data"}', record)
    assert record["rejected_phase"] == "before_init"
    assert record["subtype_tag"] == client.label_tag("synthetic_marker")
    assert "synthetic_marker" not in str(record) and "private data" not in str(record)


def test_pre_turn_completed_item_stays_rejected(client):
    record = {}
    stream = b'{"type":"thread.started"}\n{"type":"item.completed","item":{"type":"synthetic_marker"}}'
    with pytest.raises(ValueError):
        client.codex_reply(stream, record)
    assert record["rejected_phase"] == "thread" and record["rejected_event"] == "item.completed"
    assert record["item_kind_tag"] == client.label_tag("synthetic_marker")


def test_success_after_api_retry_stays_unscored(client):
    init = {"type":"system", "subtype":"init", "tools":[], "mcp_servers":[]}
    retry = {"type":"system", "subtype":"api_retry", "attempt":1, "max_retries":10,
             "retry_delay_ms":515, "error_status":529, "error":"synthetic payload"}
    message = {"type":"assistant", "message":{"content":[{"type":"text","text":"{}"}]}}
    end = {"type":"result", "subtype":"success", "result":"{}", "num_turns":1}
    record = {}
    with pytest.raises(ValueError, match="upstream retry reported"):
        client.claude_result(b"\n".join(json.dumps(r).encode() for r in (init,retry,message,end)), record)
    assert record == {"status":"rejected", "reason":"upstream retry reported", "attempt":1,
                      "max_retries":10, "retry_delay_ms":515, "error_status":529}


def test_local_thinking_count_notice_has_no_payload_or_authority(client):
    init = dict(type="system", subtype="init", tools=[], mcp_servers=[])
    notice = dict(type="system", subtype="thinking_tokens", uuid=str(UUID(int=3)),
                  session_id=str(UUID(int=4)), estimated_tokens=800, estimated_tokens_delta=800)
    answer = dict(type="assistant", message={"content":[{"type":"text","text":"{}"}]})
    end = dict(type="result", subtype="success", result="{}", num_turns=1)

    def parse(*rows):
        return client.claude_result(b"\n".join(json.dumps(row).encode() for row in rows), {})

    assert parse(init, notice, answer, end)["result"] == "{}"
    for changes in ({"text":"untrusted"}, {"estimated_tokens":True}, {"estimated_tokens_delta":801},
                    {"estimated_tokens_delta":-1}, {"uuid":"bad"}, {"estimated_tokens":1000001}):
        with pytest.raises(ValueError):
            parse(init, notice | changes, answer, end)
    for rows in ((notice, init, answer, end), (init, notice, end),
                 (init, notice, answer, end, notice), (init | {"tools":["Read"]}, notice, answer, end)):
        with pytest.raises(ValueError):
            parse(*rows)


@pytest.mark.parametrize("model, accepted", [("claude-sonnet-5-5", True), ("claude-opus-5-5", False)])
def test_explicit_sonnet_checks_resolved_model(client, monkeypatch, tmp_path, model, accepted):
    from types import SimpleNamespace

    def run(args, **kwargs):
        if args[-2:] == ["auth", "status"]:
            auth = dict(authMethod="claude.ai", subscriptionType="pro", apiProvider="firstParty")
            return SimpleNamespace(stdout=json.dumps(auth).encode())
        assert args[args.index("--model") + 1] == "sonnet"
        assert args[args.index("--tools") + 1] == ""
        rows = [
            dict(type="system", subtype="init", tools=[], mcp_servers=[], model=model),
            dict(type="assistant", message={"content": [{"type": "text", "text": "{}"}]}),
            dict(type="result", subtype="success", result="{}", num_turns=1),
        ]
        return SimpleNamespace(returncode=0, stdout=b"\n".join(json.dumps(row).encode() for row in rows))

    monkeypatch.setattr(client.shutil, "which", lambda _: "/invented/claude")
    monkeypatch.setattr(client.subprocess, "run", run)
    out = tmp_path / "collection"
    if accepted:
        client.collect("claude", out, claude_model="sonnet")
        assert (out / "reply.raw").read_text() == "{}"
    else:
        with pytest.raises(ValueError, match="did not report a Sonnet model"):
            client.collect("claude", out, claude_model="sonnet")
        assert not (out / "reply.raw").exists()
