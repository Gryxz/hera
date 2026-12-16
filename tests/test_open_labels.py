"""Open bugs in privacy/labels.py, privacy/policy.py and privacy/translog.py, and in the never-leaving-labels test
(strict xfail)."""
import json
from dataclasses import replace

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


def test_the_minting_test_holds_when_check_durations_differ(toy, monkeypatch):
    # verify keeps the durations out of the receipt id and the Receipt (docs/ORACLE.md, step 7), and minting
    # writes only label rows, so two runs that differ only in how long the checks took have the same verdict output.
    runs = _durations_differ_per_run(monkeypatch)
    never_leaving.test_verdict_output_is_byte_identical_with_and_without_minting(toy, monkeypatch)
    if len(runs) < 2:            # a trigger that never fired proves nothing
        pytest.fail("the checks did not run in both verifications, so this test proves nothing")


def test_the_minting_comparison_leaves_out_only_the_durations():
    def row(text):
        return ("r-invented", "toy", "c" * 40, "d" * 64, "e" * 64, text, None)

    def stored(doc):
        return row(json.dumps(doc, sort_keys=True, separators=(",", ":")))
    doc = {"evidence": {"notes": ["invented"]}, "receipt": {"task_id": "toy"}, "timing": {"chk-a": 0.0, "chk-b": 0.0}}
    same = never_leaving._without_durations(stored(doc))
    assert never_leaving._without_durations(stored({**doc, "timing": {"chk-a": 0.001, "chk-b": 2.5}})) == same
    assert never_leaving._without_durations(stored({**doc, "timing": {"chk-a": 0.0}})) != same     # one check untimed
    assert never_leaving._without_durations(stored({**doc, "evidence": {"notes": ["other"]}})) != same
    with pytest.raises(AssertionError):          # text that is not canonical could hide a difference in its bytes
        never_leaving._without_durations(row(json.dumps(doc)))
