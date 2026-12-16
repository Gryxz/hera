from pathlib import Path
import runpy

from hera.experiments import recovery_critic as frozen

SCRIPT = Path(__file__).resolve().parents[1] / "examples/recovery_search/compare.py"


def test_every_transition_is_charged_even_after_a_hit():
    ns = runpy.run_path(str(SCRIPT))
    for paths in (ns["lifecycle_paths"](), frozen.search_slots()):
        executed = [[], []]
        def observe(events):
            executed[0].append(events)
            return True
        def reference(events):
            executed[1].append(events)
            return False
        record = ns["bounded_search"]([*paths, ("a",), ("a",)*9], observe, reference)
        assert executed[0] == executed[1] == list(paths)
        assert sum(map(len, executed[0])) == record["candidate_transitions"] == 16
        assert record["reference_transitions"] == 16
        assert record["first"]["events"] == paths[0]


def test_original_matches_saved_search_and_controls_hold():
    import json
    report = runpy.run_path(str(SCRIPT))["compare"]()
    historical = json.loads((SCRIPT.parents[1] / "recovery_critics/results.json").read_text())
    assert report["arms"]["original"]["found"] == list(historical["arms"]["search"]["hits"])
    assert all(not set(arm["found"]) & set("AE") for arm in report["arms"].values())
