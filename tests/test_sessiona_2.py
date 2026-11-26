"""Regression tests: a differently spelled path to a nested repo must still find that repo."""
import os
import unicodedata

import pytest
from hera.privacy.policy import load_policy


def _policy(tmp_path, outer, inner, extra=""):
    p = tmp_path / "policy.toml"
    p.write_text(f'''{extra}
[[repo]]
id = "pub-all"
path = "{outer.as_posix()}"
class = "public"
[[repo]]
id = "secret"
path = "{inner.as_posix()}"
class = "sensitive"
''', encoding="utf-8")
    return load_policy(p)


def _case_insensitive(tmp_path):
    probe = tmp_path / "caseprobe"
    probe.mkdir()
    return os.path.exists(str(tmp_path / "CASEPROBE"))


def test_other_case_of_nested_repo_finds_nested_repo(tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("file system is case-sensitive")
    outer, inner = tmp_path / "code", tmp_path / "code" / "secret"
    inner.mkdir(parents=True)
    pol = _policy(tmp_path, outer, inner)
    assert pol.repo_for_path(inner) == "secret"
    assert pol.repo_for_path(outer / "Secret") == "secret"
    assert pol.repo_for_path(outer / "SECRET" / "x.py") == "secret"
    assert pol.repo_for_path(tmp_path / "CODE" / "SECRET") == "secret"
    assert pol.repo_for_path(outer / "other.py") == "pub-all"


def test_other_unicode_form_of_nested_repo_finds_nested_repo(tmp_path):
    outer = tmp_path / "work"
    nfc = unicodedata.normalize("NFC", "café-private")
    nfd = unicodedata.normalize("NFD", "café-private")
    inner = outer / nfc
    inner.mkdir(parents=True)
    if not os.path.exists(str(outer / nfd)):
        pytest.skip("file system treats Unicode forms as different names")
    pol = _policy(tmp_path, outer, inner)
    assert pol.repo_for_path(outer / nfd) == "secret"


def test_missing_paths_still_match_by_name(tmp_path):
    outer, inner = tmp_path / "code", tmp_path / "code" / "secret"
    pol = _policy(tmp_path, outer, inner)   # nothing created on disk
    assert pol.repo_for_path(inner / "a.py") == "secret"
    assert pol.repo_for_path(outer / "a.py") == "pub-all"
    assert pol.repo_for_path(tmp_path / "elsewhere") is None


def test_same_directory_listed_twice_picks_strictest(tmp_path):
    outer, inner = tmp_path / "code", tmp_path / "code" / "secret"
    inner.mkdir(parents=True)
    pol = _policy(tmp_path, outer, inner, extra=f'''
[[repo]]
id = "alias"
path = "{inner.as_posix()}"
class = "public"
''')
    assert pol.repo_for_path(inner / "a.py") == "secret"
