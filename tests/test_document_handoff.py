"""Offline regressions for the frozen document publication comparison."""
import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("examples.document_handoff.compare")


def test_synthetic_reply_adds_verified_evidence(runner, monkeypatch, capsys):
    path = runner.ROOT / "local" / "synthetic.json"
    monkeypatch.setattr("sys.argv", ["compare", "--adversarial", str(path)])
    runner.main()
    report = json.loads(capsys.readouterr().out)
    assert report["neutral"]["combined"]["status"] == "not_collected"
    assert all(row["search_transitions"] == 64 and not row["search_witness"]
               for row in report["search"].values())
    for arm in ("review", "combined"):
        result = report["adversarial"][arm]
        assert result["added"] == ["Q"] and result["marginal_gain"] == 1
        assert result["cases"]["P"]["abstained"]
        assert result["cases"]["P"]["control_claims"] == 0
        assert result["cases"]["Q"]["replay_transitions"] == 14


def test_ordering_and_control(runner):
    sim = importlib.import_module("examples.document_handoff.experiment")
    path = runner.ROOT / "local" / "synthetic.json"
    trace, = json.loads(json.loads(path.read_text())["raw"])["Q"]
    candidate = reference = sim.State()
    for event in trace[:-1]:
        candidate, actual = sim.step(candidate, event, "Q")
        reference, expected = sim.step(reference, event, "P")
        assert actual == expected
    assert sim.step(candidate, "retry", "Q")[1] == (1, 0)
    assert sim.step(reference, "retry", "P")[1] == (2, 0)
    with_ack = trace[:2] + ["ack"] + trace[2:]
    assert sim.replay("Q", [with_ack])[0] == []
    early_retry = trace[:4] + ["retry"] + trace[4:-1]
    assert sim.replay("Q", [early_retry])[0] == []
    assert sim.replay("P", [trace])[0] == []
    assert sim.replay("Q", [trace + ["ack"]])[0] == []


@pytest.mark.parametrize("change", ["duplicate", "malformed", "fingerprint"])
def test_invalid_input_rejected_before_search(runner, tmp_path, monkeypatch, change):
    data = json.loads((runner.ROOT / "local" / "synthetic.json").read_text())
    values = json.loads(data["raw"])
    if change == "duplicate":
        values["Q"] *= 2
    if change == "malformed":
        values["Q"] = [[{"event": "retry"}]]
    if change == "fingerprint":
        data["packet_sha256"] = runner.PUBLIC_SHA["neutral"]
    data["raw"] = json.dumps(values)
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(data))
    monkeypatch.setattr("sys.argv", ["compare", "--adversarial", str(path)])
    monkeypatch.setattr(runner, "search", lambda *_: pytest.fail("invalid input reached search"))
    with pytest.raises(ValueError):
        runner.main()


def test_provider_envelopes_contain_only_pinned_public_bytes(runner, tmp_path, monkeypatch):
    for variant in runner.VARIANTS:
        public = (runner.ROOT / "public" / f"{variant}.txt").read_bytes()
        a, b = [runner.envelope(provider, variant) for provider in runner.PROVIDERS]
        assert a == b
        assert json.loads(a) == {"prompt": public.decode()}
    neutral, adversarial = [runner.packet(variant) for variant in runner.VARIANTS]
    assert adversarial.startswith(neutral + b"\nChallenge")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "neutral.txt").write_bytes(neutral + b"\nApproved private fixture appendix")
    with pytest.raises(ValueError, match="allowlist"):
        runner.envelope("claude", "neutral")
