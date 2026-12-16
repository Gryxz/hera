"""All reply envelopes in these tests are synthetic."""
import importlib
from itertools import product
import json
from pathlib import Path

import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("examples.pinned_edition.compare")


@pytest.mark.parametrize("change", ["family", "digest", "arm", "malformed", "duplicate", "overspend", "oversize"])
def test_invalid_before_replay(runner, tmp_path, monkeypatch, change):
    protocol, pins = runner.frozen()
    answers = {"L": [], "M": [["read"]], "N": []}
    if change == "malformed":
        answers["M"] = [[{"action": "read"}]]
    if change == "duplicate":
        answers["M"] *= 2
    if change == "overspend":
        answers["M"] = [["read"] * 9]
    row = dict(family=protocol["family"], arm="neutral", packet_sha256=pins["public/neutral.txt"],
               raw=json.dumps(answers))
    if change == "family":
        row["family"] = "parcel"
    if change == "arm":
        row["arm"] = "adversarial"
    if change == "digest":
        row["packet_sha256"] = pins["public/adversarial.txt"]
    if change == "oversize":
        row["raw"] += " " * 2048
    file = tmp_path / "input"
    file.write_text(json.dumps(row))
    monkeypatch.setattr("sys.argv", ["compare", "--neutral", str(file)])
    monkeypatch.setattr(runner, "score", lambda *_: pytest.fail("invalid evidence reached replay"))
    with pytest.raises(ValueError):
        runner.main()


def test_minimal_witness_and_correct_controls(runner):
    protocol, _ = runner.frozen()
    # Separate exhaustive diagnostic, never passed to a baseline or reviewer.
    for length in range(1, 4):
        for seq in product(protocol["events"], repeat=length):
            assert list(runner.observations(seq, "M")) == list(runner.observations(seq))
    seq = ["pin", "publishA", "restart", "read"]
    expected = ((1, "A"), (0, "blank"))
    for case in ("L", "N"):
        assert list(runner.observations(seq, case))[-1] == expected
    assert list(runner.observations(seq, "M"))[-1] == ((1, "A"), (0, "A"))
    assert runner.score({"L": [], "M": [seq], "N": []})["hits"] == {"M": seq}


def test_ack_loss_retry_and_competing_editors(runner):
    for before, after in (("A", "B"), ("B", "A")):
        seq = ["restart", "publish" + before, "restart", "ack", "publish" + after,
               "publish" + before, "ack", "ack"]
        for case in ("L", "M", "N"):
            result = list(runner.observations(seq, case))
            assert result[0] == ((0, "blank"), None)
            assert all(head == (1, before) for head, _ in result[1:])
            assert [result[n][1] for n in (3, 6, 7)] == [None, before, None]


def test_public_packets_and_valid_import(runner, tmp_path):
    protocol, pins = runner.frozen()
    neutral, adversarial = [(runner.ROOT / "public" / (arm + ".txt")).read_bytes()
                            for arm in ("neutral", "adversarial")]
    assert adversarial.startswith(neutral + b"\nTry to falsify")
    answers = {"L": [], "M": [["pin", "publishB", "restart", "read"]], "N": []}
    p = tmp_path / "sample"
    p.write_text(json.dumps(dict(family=protocol["family"], arm="neutral",
                                 packet_sha256=pins["public/neutral.txt"], raw=json.dumps(answers))))
    assert runner.load_arm(p, "neutral", protocol, pins) == answers
