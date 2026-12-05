import json
from pathlib import Path
import runpy

import pytest

parse = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                           "examples/recovery_critics/collect_public.py"))["codex_reply"]
START = [{"type": "thread.started"}, {"type": "turn.started"}]
ANSWER = {"type": "item.completed", "item": {"type": "agent_message", "id": "1", "text": "{}"}}
END = {"type": "turn.completed", "usage": {"output_tokens": 3, "extra": "private appendix"}}


def wire(rows):
    return b"\n".join(json.dumps(r).encode() for r in rows)


def test_one_answer_with_reasoning_and_sanitized_usage():
    item = {"type": "reasoning", "id": "0"}
    record = {}
    assert parse(wire([*START, {"type": "item.started", "item": item},
                       {"type": "item.completed", "item": item}, ANSWER, END]), record) == "{}"
    assert record["usage"] == {"output_tokens": 3}
    assert "private appendix" not in str(record)


@pytest.mark.parametrize("rows", [
    [*START, {"type": "item.started", "item": {"id": "t", "type": "command_execution"}}, ANSWER, END],
    [*START, ANSWER, {"type": "item.completed", "item": {"id": "t", "type": "mcp_tool_call"}}, END],
    [*START, ANSWER, {"type": "private appendix"}, END], [*START, ANSWER, {"type": "turn.failed"}, END],
    [*START, ANSWER, END, *START], [*START, ANSWER, ANSWER, END], [*START, ANSWER],
    [*START, {"type": "item.started", "item": {"id": "r", "type": "reasoning"}}, ANSWER, END],
    [*START, END], [ANSWER, END],
])
def test_unverified_lifecycle_is_rejected(rows):
    record = {}
    with pytest.raises(ValueError):
        parse(wire(rows), record)
    assert record["status"] == "rejected" and "private appendix" not in str(record)


@pytest.mark.parametrize("data", [b'{"type":"item.started","type":"thread.started"}', b'\xff', b' ' * 262145])
def test_invalid_wire(data):
    with pytest.raises(ValueError):
        parse(data, {})
