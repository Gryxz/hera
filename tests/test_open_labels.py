"""Open bugs in privacy/labels.py, privacy/policy.py and privacy/translog.py, and in the never-leaving-labels test
(strict xfail)."""
import json
import traceback
from dataclasses import replace
from pathlib import Path

import pytest
from hera.oracle.adapters.pytest_adapter import PytestAdapter
from hera.privacy import translog
from hera.privacy.policy import load_policy
from hera.types import RepoClass
import test_never_leaving_labels as never_leaving


def _write(tmp_path, text):
    p = tmp_path / "policy.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_duplicate_repo_id_does_not_downgrade_class(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    text = (f'[[repo]]\nid = "r"\npath = "{repo.as_posix()}"\nclass = "sensitive"\n'
            f'[[repo]]\nid = "r"\npath = "{repo.as_posix()}"\nclass = "public"\n')
    try:
        pol = load_policy(_write(tmp_path, text))
    except ValueError:
        return                       # rejecting the duplicate is fine too
    assert pol.repo_class("r") is RepoClass.SENSITIVE


def test_relative_repo_path_does_not_depend_on_cwd(tmp_path, monkeypatch):
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    p = policy_dir / "policy.toml"
    p.write_text('[[repo]]\nid = "r"\npath = "code"\nclass = "public"\n', encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    try:
        pol = load_policy(p)
    except ValueError:
        return                       # rejecting a relative path is fine too
    # Whatever the anchor, it must not be the caller's working directory.
    assert pol.repo_for_path(elsewhere / "code" / "f.py") is None


def test_verify_reports_blob_tamper_instead_of_crashing(conn):
    translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"x", at=1.0)
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                "AND tbl_name='transmissions'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("UPDATE transmissions SET reason=? WHERE seq=1", (b"\x00edited",))
    assert translog.verify(conn) == (False, 1)


# LABELS-5 ------------------------------------------------------------------------------------------------------
class OutcomesDiffer(Exception):
    """The minting test failed at ``assert minted == plain`` with outcomes that differ only in the stored check
    durations, the one failure LABELS-5 is about."""


def _durations_differ_per_run(monkeypatch) -> list:
    """Each check run reports per-check durations of its own, as the wall clock does on a busy machine (a trivial
    check's JUnit ``time`` reads 0.0 on one run and 0.001 on the next): run n reports n ms for every check.
    Nothing else about a run changes."""
    real, runs = PytestAdapter.run, []

    def run(self, *a, **kw):
        report = real(self, *a, **kw)
        runs.append(len(runs) + 1)
        return replace(report, results=tuple(replace(r, duration_s=runs[-1] / 1000) for r in report.results))
    monkeypatch.setattr(PytestAdapter, "run", run)
    return runs


def _keep_the_outcomes(monkeypatch) -> list:
    """Record what the minting test's ``_outcome`` returns for each of its two runs, minted first."""
    real, outcomes = never_leaving._outcome, []

    def outcome(*a, **kw):
        outcomes.append(real(*a, **kw))
        return outcomes[-1]
    monkeypatch.setattr(never_leaving, "_outcome", outcome)
    return outcomes


def _zero_durations(outcome: tuple) -> tuple:
    """``outcome`` with each duration in its stored receipt_json "timing" member set to 0; the check ids stay."""
    *head, (receipts, *rest) = outcome
    rows = []
    for r in receipts:
        doc = json.loads(r[5])
        doc["timing"] = dict.fromkeys(doc["timing"], 0.0)
        rows.append((*r[:5], json.dumps(doc, sort_keys=True), r[6]))
    return (*head, (rows, *rest))


def _failed_at_the_comparison(err: AssertionError) -> bool:
    frames = [f for f in traceback.extract_tb(err.__traceback__)
              if Path(f.filename).name == Path(never_leaving.__file__).name]
    return bool(frames) and frames[-1].name == "test_verdict_output_is_byte_identical_with_and_without_minting" \
        and frames[-1].line == "assert minted == plain"


@pytest.mark.xfail(strict=True, raises=OutcomesDiffer,
                   reason="OPEN BUG LABELS-5: test_verdict_output_is_byte_identical_with_and_without_minting compares "
                          "the stored receipt_json as it is, and that text holds each check's wall-clock duration "
                          "(oracle/verify.py:483, outside the hashed body), so two runs whose durations differ fail it")
def test_the_minting_test_holds_when_check_durations_differ(toy, monkeypatch):
    # verify keeps the durations out of the receipt id and the Receipt (docs/ORACLE.md, step 7), and minting
    # writes only label rows, so two runs that differ only in how long the checks took have the same verdict output.
    runs, outcomes = _durations_differ_per_run(monkeypatch), _keep_the_outcomes(monkeypatch)
    try:
        never_leaving.test_verdict_output_is_byte_identical_with_and_without_minting(toy, monkeypatch)
    except AssertionError as e:
        # The xfail accepts only ``minted == plain`` failing on outcomes that are equal once the durations are
        # zeroed. Any other failed assert stays an AssertionError, which the marker does not accept: the test fails.
        if len(outcomes) == 2 and _failed_at_the_comparison(e) \
                and _zero_durations(outcomes[0]) == _zero_durations(outcomes[1]):
            timings = [json.loads(o[8][0][0][5])["timing"] for o in outcomes]
            raise OutcomesDiffer(f"the outcomes differ only in the stored durations: {timings[0]} != {timings[1]}"
                                 ) from e
        raise
    if len(runs) < 2:            # not an AssertionError: a trigger that never fired must fail, not xfail
        pytest.fail("the checks did not run in both verifications, so this test proves nothing")
