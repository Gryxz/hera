"""Synthetic admissibility checks for the separately frozen Elm v2 protocol."""
import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def compare(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("examples.tagged_ack_fair.compare")


def write_reply(compare, path, proposals):
    protocol, pins = compare.frozen()
    path.write_text(json.dumps({
        "family": protocol["family"],
        "arm": "neutral",
        "packet_sha256": pins["public/neutral.txt"],
        "raw": json.dumps(proposals),
    }))
    return protocol, pins


def test_full_allowance_through_import(compare, tmp_path, monkeypatch):
    sim = importlib.import_module("examples.tagged_ack.experiment")
    path = tmp_path / "synthetic.json"
    # Use two distinct traces and fill the envelope for every case.
    traces = [["restart"] * 16, ["restart"] * 15 + ["issue"]]
    protocol, pins = write_reply(compare, path, dict.fromkeys("EFG", traces))
    answers = compare.validate_arm(path, "neutral", protocol, pins)
    step = sim.step
    calls = []

    def counted(*args):
        calls.append(args[1])
        return step(*args)

    monkeypatch.setattr(sim, "step", counted)
    measured = {}
    for arm in protocol["arms"]:
        calls.clear()
        rows = compare.score(protocol, arm, answers)
        assert len(calls) == sum(row["search_transitions"] + row["replay_transitions"] for row in rows.values())
        control = rows["F"]
        measured[arm] = (control["search_transitions"], control["replay_transitions"])
        assert control["search_witness"] is None
    assert measured == {"search": (64, 0), "review": (0, 64), "combined": (32, 32)}
    assert control["deferred_traces"] == 1


def test_budget_stops_before_partial_work(compare, monkeypatch):
    sim = importlib.import_module("examples.tagged_ack.experiment")
    monkeypatch.setattr(sim, "edge", lambda *_: pytest.fail("partial edge executed"))
    assert sim.search("F", ["issue"], 1) == (None, 0)
    assert compare.scheduled([["issue", "send"], ["ack"]], 3) == []
    with pytest.raises(ValueError, match="budget"):
        sim.replay("F", [["issue"]], 1)
    assert sim.replay("F", [], 0) == ([], 0)


@pytest.mark.parametrize("traces", [
    [["issue"], ["issue"]],
    [[{"event": "issue"}]],
    [["issue"] * 17],
])
def test_invalid_input_cannot_reach_any_scoring(compare, monkeypatch, tmp_path, traces):
    path = tmp_path / "synthetic.json"
    write_reply(compare, path, {"E": traces, "F": [], "G": []})
    monkeypatch.setattr("sys.argv", ["compare", "--neutral", str(path)])
    monkeypatch.setattr(compare, "score", lambda *_: pytest.fail("invalid input reached scoring"))
    with pytest.raises(ValueError):
        compare.main()


def test_replay_evidence_is_distinct_from_abstention_and_absence(compare, tmp_path, monkeypatch, capsys):
    path = tmp_path / "synthetic.json"
    write_reply(compare, path, {"E": [], "F": [], "G": [["issue", "restart"]]})
    monkeypatch.setattr("sys.argv", ["compare", "--neutral", str(path)])
    compare.main()
    report = json.loads(capsys.readouterr().out)
    assert report["adversarial"]["review"] == {"status": "not_collected"}
    for arm in ("review", "combined"):
        rows = report["neutral"][arm]
        assert rows["F"]["review_status"] == "abstained"
        assert rows["F"]["control_claims"] == 0
        assert rows["G"]["review_status"] == "verified"
        assert rows["G"]["verified_traces"] == [["issue", "restart"]]
