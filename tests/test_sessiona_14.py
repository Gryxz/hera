"""Session A bug 62: a requirement whose only checks are flaky or invalid has no counted check,
so it must not let the verdict reach PASS (docs/ORACLE.md step 5)."""
from hera.oracle.verdict import verdict
from hera.types import CheckHealth as H, CheckResult as C, CheckStatus as S, Receipt, Verdict as V


def receipt(results, **kw):
    return Receipt("t", "c0ffee", "cs", tuple(results), frozenset(c.check_id for c in results), **kw)


GOOD = C("c1", ("R-1",), S.PASS)


def test_requirement_covered_only_by_flaky_check_is_unverifiable():
    # the receipt verify.py builds today when c2 is the only check for R-2 (uncovered left empty)
    v, why = verdict(receipt([GOOD, C("c2", ("R-2",), S.FAIL, health=H.FLAKY)]))
    assert v is V.UNVERIFIABLE
    assert why == ["no executable check for R-2"]


def test_requirement_covered_only_by_invalid_check_is_unverifiable():
    v, why = verdict(receipt([GOOD, C("c2", ("R-2",), S.PASS, health=H.INVALID)]))
    assert (v, why) == (V.UNVERIFIABLE, ["no executable check for R-2"])


def test_flaky_check_beside_a_valid_one_for_the_same_requirement_is_still_ignored():
    rs = [GOOD, C("c2", ("R-1",), S.FAIL, health=H.FLAKY), C("c3", ("R-2",), S.PASS)]
    assert verdict(receipt(rs)) == (V.PASS, [])


def test_reported_and_derived_uncovered_requirements_are_merged_once():
    rs = [GOOD, C("c2", ("R-2",), S.FAIL, health=H.FLAKY)]
    v, why = verdict(receipt(rs, uncovered_requirements=("R-2", "R-9")))
    assert v is V.UNVERIFIABLE
    assert why == ["no executable check for R-2", "no executable check for R-9"]


def test_counted_failure_still_wins_over_uncovered():
    rs = [C("c1", ("R-1",), S.FAIL), C("c2", ("R-2",), S.FAIL, health=H.FLAKY)]
    assert verdict(receipt(rs))[0] is V.FAIL
