import itertools
from pathlib import Path

import pytest

# The experiments live outside the installed HERA package.
from hera.experiments.recovery_critic import EVENTS


@pytest.fixture
def family(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.recovery_search.lease_family import fixture
    return fixture


def test_controls_and_distinct_generations(family):
    for channel in family.CHANNELS:
        for length in range(1, 5):
            for trace in itertools.product(EVENTS, repeat=length):
                assert family.candidate(channel, "control", trace) == family.reference(channel, trace)
        for trace, expected in [
            ("a expire expire write", (None, None)),
            ("a expire expire restart write", (None, None)),
            ("expire expire a write restart", (("a", 2), None)),
            ("a write expire expire b write", (("a", 0), None)),
        ]:
            assert family.reference(channel, trace.split()) == expected
            assert family.candidate(channel, "control", trace.split()) == expected


@pytest.mark.parametrize("channel,fault,events,expected,actual", [
    ("delay","owner_only","a expire expire write",(None,None),(("a",0),None)),
    ("delay","instant_receipt","a write ack_a",(("a",0),False),(("a",0),True)),
    ("delay","lose_checkpoint","a write restart",(("a",0),None),(None,None)),
    ("drop_first","no_retry_receipt","a write ack_a a write restart ack_a ack_a",(("a",0),True),(("a",0),False)),
])
def test_acceptance_witnesses(family, channel, fault, events, expected, actual):
    trace = events.split()
    assert family.reference(channel, trace) == family.candidate(channel, "control", trace) == expected
    assert family.candidate(channel, fault, trace) == actual


def test_repeatability_budget_and_controls(family):
    from examples.recovery_search.lease_family.score import score
    report = score()
    assert report == score()
    assert len(family.cases()) == len(set(family.cases().values())) == 10
    for arm in report["arms"].values():
        for row in arm["cases"].values():
            assert row["candidate_transitions"] == row["reference_transitions"] == 16
            if row["variant"] == "control":
                assert row["first"] is None
