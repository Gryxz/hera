"""`hera checks freeze` on a task that already exists must not let a different `--repo` relabel the task."""
import shutil

from hera import cli, paths
from hera.store import db
from test_cli_run import freeze, world  # noqa: F401
from toyrepo import approve_toy_summary


def task_repo_id(task):
    conn = db.connect(paths.db_path())
    try:
        return [tuple(r) for r in conn.execute("SELECT repo_id FROM tasks WHERE id=?", (task,))]
    finally:
        conn.close()


def freeze_from(world, task, repo, summary):
    return cli.main(["checks", "freeze", "--task", task, "--repo", str(repo), "--spec",
                     str(world.specdir / "spec.toml"), "--summary", summary, "--skip-validation"])


def test_refreezing_with_another_repo_is_refused_and_keeps_the_task_sensitive(world, tmp_path, capsys):
    secret = tmp_path / "secret-repo"                       # the same history, but not in the privacy policy
    shutil.copytree(world.toy.source, secret)
    summary = approve_toy_summary("sx1", world.specdir)
    assert freeze_from(world, "sx1", secret, summary) == 0
    assert "counts as sensitive" in capsys.readouterr().out
    assert task_repo_id("sx1") == [("",)]
    assert freeze_from(world, "sx1", world.toy.source, summary) == 2       # the public repository's path
    assert "different source repository" in capsys.readouterr().err
    assert task_repo_id("sx1") == [("",)]
    assert freeze_from(world, "sx1", secret, summary) == 0                 # the same source is still fine


def test_refreezing_with_the_same_repo_keeps_its_policy_id(world, capsys):
    summary = approve_toy_summary("sx2", world.specdir)
    assert freeze_from(world, "sx2", world.toy.source, summary) == 0
    assert freeze_from(world, "sx2", str(world.toy.source) + "/", summary) == 0
    assert task_repo_id("sx2") == [("toy-src",)]
    assert "sensitive" not in capsys.readouterr().out
