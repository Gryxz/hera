import json
from pathlib import Path

import pytest

from hera.cli import main
from hera.experiments import recovery_replay as rr


def blank():
    return {case: [] for case in rr.model.CASES}


def test_import_idempotent_and_interrupted(tmp_path, capsys):
    source = tmp_path / "input"
    dest = tmp_path / "out"
    args = ["recovery-critics", str(dest), "--source", str(source), "--import-reply", "claude"]
    source.write_text('{"A":')
    assert main(args) == 2 and not dest.exists()
    sample = blank()
    trace = dict(events=["a","write","restart"], invariant="ledger")
    sample["G"] = [trace, trace]
    source.write_text(json.dumps(sample))
    assert main(args) == main(args) == 0
    assert len(list(dest.iterdir())) == 1
    arm = rr.compare(dest)["claude"]
    assert arm["duplicates"] == 1 and set(arm["hits"]) == {"G"}
    source.write_text(json.dumps(blank()))
    assert main(args) == 2 and rr.compare(dest)["claude"] == arm


@pytest.mark.parametrize("data", [b"[]", b"{}", b'{"A":[],"A":[]}', b'{"A":NaN}', b'\xff'])
def test_invalid_envelope(data):
    with pytest.raises(ValueError):
        rr.decode(data)


def test_private_context_and_scoring(tmp_path):
    claims = blank()
    claims["A"] = [dict(events=["restart"], invariant="ledger")]
    claims["B"] = [dict(events=["a"], invariant="ledger")]
    claims["C"] = [dict(events=["a","restart","write"], invariant="ledger", context="private appendix")]
    claims["D"] = [dict(events=["private appendix"], invariant="ledger")]
    source = tmp_path / "raw"
    source.write_text(json.dumps(claims))
    rr.install(source, tmp_path, "codex")
    assert "private appendix" not in (tmp_path / "codex.json").read_text()
    result = rr.compare(tmp_path)
    arm = result["codex"]
    assert (arm["invalid"], arm["false_alarms"], arm["unreplayable"], arm["unused"]) == (2,1,1,12)
    assert result["search"]["executed"] == 16
    assert result["search+codex"]["used_slots"] == 12
    assert result["claude"]["status"] == "missing"


def test_oversize_extra_cases_and_slots(tmp_path):
    source = tmp_path / "raw"
    source.write_bytes(b"x" * (rr.LIMIT + 1))
    with pytest.raises(ValueError):
        rr.install(source, tmp_path, "claude")
    for changes in [{"other": []}, {"A":[None]*3}]:
        with pytest.raises(ValueError):
            rr.decode(json.dumps(blank() | changes).encode())


def test_public_collector_refuses_modified_input(tmp_path, monkeypatch):
    import runpy
    script = Path(__file__).resolve().parents[1] / "examples/recovery_critics/collect_public.py"
    ns = runpy.run_path(str(script))
    read_public = ns["public_input"]
    original = read_public()
    monkeypatch.setitem(read_public.__globals__, "HERE", tmp_path)
    (tmp_path / "public.txt").write_bytes(original + b"private note")
    with pytest.raises(ValueError, match="frozen bytes"):
        read_public()
