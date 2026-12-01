"""Regression tests for bugs found in the oracle adapters (cheap-work review)."""
import importlib.util
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from hera.oracle.adapters import pytest_adapter as pa
from hera.types import CheckStatus


# ---- pytest 9 summary lines with subtests ----------------------------------------------------
@pytest.mark.parametrize("line, expected", [
    ("2 failed, 1 subtests passed in 0.02s", {"failed": 2, "subtests passed": 1}),
    ("1 passed, 2 subtests passed in 0.01s", {"passed": 1, "subtests passed": 2}),
    ("2 failed, 1 skipped, 1 subtests passed in 0.02s",
     {"failed": 2, "skipped": 1, "subtests passed": 1}),
    ("==== 3 passed, 4 subtests passed in 1.20s ====", {"passed": 3, "subtests passed": 4}),
])
def test_summary_with_subtests_is_parsed(line, expected):
    assert pa._summary_counts(f"....\n{line}\n".encode(), False) == expected


def test_summary_without_subtests_unchanged():
    assert pa._summary_counts(b"1 failed, 3 passed, 1 warning in 0.12s\n", False) == \
        {"failed": 1, "passed": 3, "warning": 1}
    assert pa._summary_counts(b"1 passed in 0.1s\n", True) is None
    assert pa._summary_counts(b"1 passed, 2 subtests in 0.1s garbage\n", False) is None


def test_subtest_counts_do_not_hide_a_mismatch():
    """A 'subtests' item is ignored, never used to make other counts line up."""
    counts = pa._summary_counts(b"1 passed, 1 subtests failed in 0.1s\n", False)
    assert counts == {"passed": 1, "subtests failed": 1}
    assert counts.get("failed", 0) == 0


_SUBTEST_SOURCES = {
    "fixture_pass": '''
def test_a(subtests):
    for i in range(2):
        with subtests.test(i=i):
            assert True
''',
    "fixture_fail": '''
def test_a(subtests):
    for i in range(2):
        with subtests.test(i=i):
            assert i == 0
''',
    "fixture_skip": '''
import pytest
def test_a(subtests):
    for i in range(3):
        with subtests.test(i=i):
            if i == 1:
                pytest.skip("s")
            assert i != 2
''',
    "unittest_pass": '''
import unittest
class T(unittest.TestCase):
    def test_a(self):
        for i in range(2):
            with self.subTest(i=i):
                self.assertEqual(i, i)
''',
}


@pytest.mark.parametrize("name", sorted(_SUBTEST_SOURCES))
def test_real_pytest_subtests_run_is_consistent(tmp_path, name):
    """The same summary-vs-JUnit cross-check _parse and _parse_project use agrees for an honest
    run that uses subtests (before the fix the summary was unparsable, so the run was 'inconsistent'
    and the verdict TAMPER)."""
    if importlib.util.find_spec("_pytest.subtests") is None:
        pytest.skip("pytest without built-in subtests")
    (tmp_path / "test_x.py").write_text(_SUBTEST_SOURCES[name])
    p = subprocess.run([sys.executable, "-P", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-o", "junit_family=xunit2", "--junitxml=j.xml", "test_x.py"],
                       cwd=tmp_path, capture_output=True)
    root = ET.fromstring((tmp_path / "j.xml").read_bytes())
    tally = {"pass": 0, "fail": 0, "skip": 0}
    for _tc, parts in pa._outcomes(root):
        for st, _t in parts:
            tally["pass" if st is CheckStatus.PASS else "skip" if st is CheckStatus.SKIP else "fail"] += 1
    counts = pa._summary_counts(p.stdout, False)
    assert counts is not None, p.stdout.decode()[-300:]
    assert counts.get("passed", 0) + counts.get("xpassed", 0) == tally["pass"]
    assert counts.get("failed", 0) + counts.get("error", 0) + counts.get("errors", 0) == tally["fail"]
    assert counts.get("skipped", 0) + counts.get("xfailed", 0) == tally["skip"]
