import json
from pathlib import Path

import pytest


@pytest.fixture
def replay(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.receipt_review import replay
    return replay


def envelope():
    return dict.fromkeys("JKLM")


def test_valid_manual_import_and_regression(tmp_path, replay):
    data = envelope()
    data["J"] = dict(events=["stage", "print", "lose", "retry", "poll"], invariant="receipt")
    raw = tmp_path / "manual"
    raw.write_text(json.dumps(data))
    out = tmp_path / "slots"
    replay.install(raw, out, "claude")
    replay.install(raw, out, "claude")
    report = replay.compare(out)
    assert report["claude"]["hits"]["J"] == dict(events=data["J"]["events"], step=5,
                                                invariant="receipt", observed=False, expected=True)
    assert report["claude"]["candidate_transitions"] == 5
    assert report["local"]["hits"] == report["claude"]["hits"]
    assert report["codex"]["status"] == "missing"
    raw.write_text(json.dumps(envelope()))
    with pytest.raises(ValueError):
        replay.install(raw, out, "claude")
    assert replay.compare(out) == report


@pytest.mark.parametrize("data", [b'{"J":', b'{"J":null,"J":null,"K":null,"L":null,"M":null}',
                                  b'{"J":{"events":["private appendix"],"invariant":"ticket"},"K":null,"L":null,"M":null}'])
def test_malformed_or_interrupted_import(tmp_path, replay, data):
    raw = tmp_path / "input"
    raw.write_bytes(data)
    with pytest.raises(ValueError):
        replay.install(raw, tmp_path/"slots", "codex")
    assert not (tmp_path/"slots").exists()


def test_reject_late_or_incorrect_prediction(replay):
    expected = envelope()
    expected["K"] = dict(events=["stage","rotate","rotate","print","reboot"], invariant="ticket")
    expected["L"] = dict(events=["stage"], invariant="receipt")
    r = replay.score(expected)
    assert r["unconfirmed"] == ["K"] and r["false_alarms"] == ["L"] and not r["hits"]


def test_claude_tool_free_stream_and_unknown_tool(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.recovery_critics.collect_public import claude_result
    init = {"type":"system","subtype":"init","tools":[],"mcp_servers":[]}
    output = json.dumps(envelope())
    message = {"type":"assistant","message":{"content":[{"type":"text","text":output}]}}
    final = {"type":"result","subtype":"success","result":output,"num_turns":1}
    def encode(*rows):
        return b"\n".join(json.dumps(row).encode() for row in rows)
    assert claude_result(encode(init,message,final), {})["result"] == output
    record = {}
    message["message"]["content"].insert(0,{"type":"tool_use","name":"private appendix"})
    with pytest.raises(ValueError):
        claude_result(encode(init,message,final), record)
    assert record == {"status":"rejected","reason":"unverified assistant item"}
