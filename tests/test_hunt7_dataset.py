"""Bug hunt 7: hera.dataset. All data here is invented; HERA_HOME is under tmp_path."""
import json

import pytest

from hera import cli, paths
from hera import dataset as ds
from hera.agent.loop import _reply_json
from hera.artifacts.store import LocalArtifactStore
from hera.providers.base import ModelReply, Usage, make_tool_call
from hera.store import db
from test_cli_run import OBJECTIVE, attempt, freeze, hash_of, world  # noqa: F401  (fixture)
from test_dataset import _attempt
from toyrepo import CORRECT_CALC


@pytest.mark.xfail(strict=True, reason='repo_policy is never written by real runs; needs a design decision')
def test_real_run_in_a_public_repo_has_a_repo_class(world, capsys, tmp_path):  # noqa: F811
    world.configure(default=attempt(CORRECT_CALC), strong=[])
    assert freeze(world, "ds1") == 0
    h = hash_of(capsys.readouterr().out)
    assert cli.main(["run", "--task", "ds1", "--checkset", h, "--objective", OBJECTIVE,
                     "--allow-unsandboxed"]) == 0
    conn = db.connect(paths.db_path())
    try:
        aid = conn.execute("SELECT id FROM attempts WHERE task_id='ds1'").fetchone()[0]
        counts = ds.export_dataset(conn, LocalArtifactStore(tmp_path / "out"),
                                   include_in_process_only=True).counts
        policy_rows = conn.execute("SELECT COUNT(*) FROM repo_policy").fetchone()[0]
        got = ds._repo_class(conn, "ds1", aid)
    finally:
        conn.close()
    assert got is not None, f"policy.toml says public; repo_policy rows={policy_rows}; counts={counts}"


def test_jsonl_stays_strict_json_when_model_sends_nan(conn, tmp_path):
    aid = _attempt(conn, "t1")
    call = make_tool_call(0, "c1", "read_file", '{"path": "a", "limit": NaN}', set())
    reply = ModelReply(text="", usage=Usage(0, 0, 0, 0), tool_calls=(call,), model_id="m")
    conn.execute("UPDATE turns SET reply_json=? WHERE attempt_id=? AND seq=1",
                 (_reply_json(reply, (call,)), aid))
    store = LocalArtifactStore(tmp_path / "a")
    res = ds.export_dataset(conn, store, heldout_fraction=0.0)
    assert res.counts["exported"] == 1

    def refuse(name):
        raise AssertionError(f"train.jsonl holds the non-JSON constant {name}")

    for line in store.get(res.train_hash).splitlines():
        json.loads(line, parse_constant=refuse)
