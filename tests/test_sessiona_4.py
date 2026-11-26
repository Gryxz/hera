"""Task ids that differ only in case must not share one workspace (case-insensitive filesystems)."""
import json
import os
import subprocess

import pytest

from hera import paths
from hera.workspace import TaskRepo, WorkspaceError, _git_env

ENV = {**_git_env()}


def git(cwd, *args):
    cmd = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=T", "-c", "user.email=t@example.invalid",
           "-c", "commit.gpgsign=false", *args]
    r = subprocess.run(cmd, cwd=cwd, env=ENV, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "hera"))
    paths.ensure_layout()
    return tmp_path / "hera"


def make_repo(d, text):
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    (d / "a.txt").write_text(text)
    git(d, "add", "-A")
    git(d, "commit", "-q", "-m", "init")
    return d


def test_case_variant_id_is_refused(home, tmp_path):
    a = make_repo(tmp_path / "a", "alpha\n")
    b = make_repo(tmp_path / "b", "beta\n")
    TaskRepo.create("abc", a)
    with pytest.raises((FileNotFoundError, WorkspaceError)):
        TaskRepo.open("ABC")
    with pytest.raises(FileExistsError):
        TaskRepo.create("ABC", b)
    assert os.listdir(paths.work_dir()) == ["abc"]
    assert TaskRepo.open("abc").base_commit == git(a, "rev-parse", "HEAD")


def test_meta_records_task_id(home, tmp_path):
    a = make_repo(tmp_path / "a", "alpha\n")
    r = TaskRepo.create("abc", a)
    assert json.loads((r.root / "meta.json").read_text())["task_id"] == "abc"


def test_open_refuses_meta_for_other_id(home, tmp_path):
    a = make_repo(tmp_path / "a", "alpha\n")
    r = TaskRepo.create("abc", a)
    meta = r.root / "meta.json"
    data = json.loads(meta.read_text())
    data["task_id"] = "other"
    meta.write_text(json.dumps(data))
    with pytest.raises(WorkspaceError):
        TaskRepo.open("abc")
