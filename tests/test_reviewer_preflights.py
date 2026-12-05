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
