"""Offline synthetic controls and budget checks for Elm tickets."""
import importlib
import json
from itertools import product
from pathlib import Path

import pytest


@pytest.fixture
def suite(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("examples.tagged_ack.compare")


def test_search_and_combined_count_both_machines(suite, monkeypatch):
    sim = importlib.import_module("examples.tagged_ack.experiment")
    step = sim.step
    calls = []

    def counted(state, event, case):
        calls.append(event)
        return step(state, event, case)

    monkeypatch.setattr(sim, "step", counted)
    protocol, _ = suite.frozen()
    proposals = {"E": [["issue"] * 16], "F": [], "G": [["issue", "restart"]]}
    for arm in protocol["arms"]:
        calls.clear()
        rows = sim.score(protocol, arm, proposals)
        assert len(calls) == sum(r["transitions"] for r in rows.values())
        assert all(r["transitions"] + r["unused"] == 64 for r in rows.values())
        assert not rows["F"]["search_witness"] and not rows["F"]["control_claims"]
    with pytest.raises(ValueError):
        sim.replay("F", [["ack"] * 17], 32)
    assert sim.score(protocol, "combined") == {"status": "not_collected"}


def test_shortest_stale_ack_and_restart(suite):
    sim = importlib.import_module("examples.tagged_ack.experiment")
    protocol, _ = suite.frozen()
    witness = ("issue", "send", "send", "ack", "issue", "ack")
    for length in range(1, len(witness)):
        for seq in product(protocol["events"], repeat=length):
            assert not sim.replay("E", [seq], 64)[0]
    assert sim.replay("E", [witness], 64) == ([witness], 12)
    assert not sim.replay("F", [witness], 64)[0]
    assert sim.search("G", protocol["events"], 64)[0] == ("issue", "restart")


def test_import_and_explicit_control_claim(suite, monkeypatch, tmp_path, capsys):
    _, pins = suite.frozen()
    answers = {"E": [], "F": [["issue"]], "G": [["issue", "restart"]]}
    path = tmp_path / "synthetic.json"
    row = dict(family="elm-ack-v1", arm="neutral", packet_sha256=pins["public/neutral.txt"], raw=json.dumps(answers))
    path.write_text(json.dumps(row))
    monkeypatch.setattr("sys.argv", ["compare", "--neutral", str(path)])
    suite.main()
    result = json.loads(capsys.readouterr().out)
    assert result["neutral"]["combined"]["cases"]["F"]["control_claims"] == 1
    assert result["neutral"]["review"]["new_vs_search"] == []
    answers["F"] *= 2
    row["raw"] = json.dumps(answers)
    path.write_text(json.dumps(row))
    monkeypatch.setattr(suite, "score", lambda *a: pytest.fail("unvalidated replay"))
    with pytest.raises(ValueError, match="duplicate"):
        suite.main()
