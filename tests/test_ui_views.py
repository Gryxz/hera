"""UX-T02: the view layer and the golden output of the five commands it was extracted from (invented data)."""
import dataclasses
import re
from pathlib import Path

import pytest

from hera import cli, paths
from hera.ui import readonly, views
from ui_fixtures import build

GOLDEN = {
    ("status",):
        'model calls: 1  spend: $0.0123\ntransmissions: 0 sent, 0 blocked\ntransmission log chain: intact\n',
    ("task", "status", "t-1"):
        'summary: none (the check set was frozen without a requirements summary)\n'
        '[1] routing: implementer runs on `prov` (repository class public)\n'
        '[2] attempt 1 started: candidate c-1 on `prov` (cheap)\n'
        '[3] attempt 1 ended: done after 3 turn(s), $0.0123\n'
        '[4] stopped: PASSED\nstatus: passed\n',
    ("jobs", "list"): 'job-1  t-1  pc-1  OFFERED  attempt=1\n',
    ("worker", "list"):
        'pc-1  on  https://pc-1.lan.invented:8443/v1/dhca  abababababab...  public  running=1\n',
    ("exp", "list"): '  exp-00000000000000000000000000000001 group - 2023-11-14 22:13:20 created\n',
}
EMPTY_GOLDEN = {
    ("jobs", "list"): "no jobs yet\n",
    ("worker", "list"): "no workers registered; add one with `hera worker add`\n",
}
SECRET_COLUMNS = ("spot_key", "lease_nonce", "receipt_json", "key", "client_key")
PLAIN = (str, int, float, bool, type(None))


@pytest.fixture
def full(hera_home, monkeypatch):
    build(monkeypatch)
    return hera_home


@pytest.fixture
def empty(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def test_golden_output_unchanged(full, capsys):
    for argv, expected in GOLDEN.items():
        capsys.readouterr()
        assert cli.main(list(argv)) == 0
        assert capsys.readouterr().out == expected, argv


def test_golden_empty_output_unchanged(empty, capsys):
    for argv, expected in EMPTY_GOLDEN.items():
        capsys.readouterr()
        assert cli.main(list(argv)) == 0
        assert capsys.readouterr().out == expected, argv


def _all_views(conn):
    return [views.overview(conn), views.task_events(conn, "t-1"), views.jobs(conn), views.workers(conn),
            views.experiments(conn), views.dacp_jobs(conn), views.dacp_rounds(conn, "x" * 36)]


def test_views_work_on_a_readonly_connection(full):
    conn = readonly.open_readonly()
    try:
        ov, te, jb, wk, ex, dj, dr = _all_views(conn)
    finally:
        conn.close()
    assert (ov.model_calls, ov.chain_ok) == (1, True)
    assert te.status == "passed" and [e.seq for e in te.events] == [1, 2, 3, 4]
    assert [j.job_id for j in jb] == ["job-1"]
    assert [(w.worker_id, w.jobs_running, w.fingerprint_prefix) for w in wk] == [("pc-1", 1, "abababababab")]
    assert len(ex) == 1 and ex[0].status == "created"
    assert dj == () and dr == ()


def _walk(v, path="view"):
    if dataclasses.is_dataclass(v):
        assert type(v).__dataclass_params__.frozen, path
        for f in dataclasses.fields(v):
            yield from _walk(getattr(v, f.name), f"{path}.{f.name}")
    elif isinstance(v, tuple):
        for i, x in enumerate(v):
            yield from _walk(x, f"{path}[{i}]")
    else:
        assert isinstance(v, PLAIN), (path, type(v))
        yield path, v


def test_views_hold_only_plain_values(full):
    conn = readonly.open_readonly()
    try:
        for v in _all_views(conn):
            list(_walk(v))
    finally:
        conn.close()


def test_task_events_paging(full):
    conn = readonly.open_readonly()
    try:
        assert [e.seq for e in views.task_events(conn, "t-1", after_seq=2).events] == [3, 4]
        assert [e.seq for e in views.task_events(conn, "t-1", limit=2).events] == [1, 2]
        assert views.jobs(conn, task_id="other") == ()
        assert len(views.jobs(conn, limit=1)) == 1
        assert views.experiments(conn, kind="lora") == ()
        assert views.latest_task(conn) == ("t-1", 4)
    finally:
        conn.close()


def test_empty_store_gives_empty_views(empty):
    conn = readonly.open_readonly()
    try:
        ov, te, jb, wk, ex, dj, dr = _all_views(conn)
        assert (ov.model_calls, ov.spend_usd, ov.sent, ov.blocked, ov.chain_ok) == (0, 0.0, 0, 0, True)
        assert (te.status, te.events) == (None, ())
        assert (jb, wk, ex, dj, dr) == ((), (), (), (), ())
        assert views.latest_task(conn) == (None, 0)
    finally:
        conn.close()


def test_dacp_views_are_empty_when_the_tables_are_absent():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    assert views.dacp_jobs(conn) == () and views.dacp_rounds(conn, "x") == ()


def test_dacp_views_read_the_v15_tables(full):
    from hera.dacp import rounds as RD, store as ds
    from hera.store import db
    job = "1" * 8 + "-" + "2" * 4 + "-" + "3" * 4 + "-" + "4" * 4 + "-" + "5" * 12
    c = db.connect(paths.db_path())
    exp = c.execute("SELECT id FROM experiments").fetchone()[0]
    from hera.artifacts import index
    from hera.artifacts.store import LocalArtifactStore
    objects = LocalArtifactStore()
    m = objects.put(b"invented manifest\n")
    index.record(c, objects, m, kind="config", label="public", origin="local:test")
    ds.insert_job(c, job_id=job, manifest_hash=m, experiment_id=exp, task_id="t-1", spot_key="9" * 64, at=1.0)
    newer_job = "1" * 8 + "-" + "2" * 4 + "-" + "3" * 4 + "-" + "4" * 4 + "-" + "6" * 12
    ds.insert_job(c, job_id=newer_job, manifest_hash=m, experiment_id=exp, task_id="t-1",
                  spot_key="8" * 64, at=2.0)
    c.execute("INSERT INTO dacp_rounds(job_id,lineage,round,state,base_checkpoint,reason) "
              "VALUES (?,0,0,'TRAINING',?, '')", (job, m))
    c.execute("INSERT INTO dacp_slots(job_id,lineage,round,slot,attempt,worker_id,state,reason) "
              "VALUES (?,0,0,0,1,'pc-1','LEASED','')", (job,))
    c.close()
    conn = readonly.open_readonly()
    try:
        delimited = views.dacp_jobs(conn, limit=1)
        assert [row.job_id for row in delimited] == [newer_job]
        newer, j = views.dacp_jobs(conn)
        assert newer.job_id == newer_job
        assert (j.job_id, j.status, j.head_round, j.rounds_by_state) == (job, "created", None, (("TRAINING", 1),))
        (r,) = views.dacp_rounds(conn, job)
        assert (r.round, r.state) == (0, "TRAINING")
        assert [(s.worker_id, s.state, s.reason) for s in r.slots] == [("pc-1", "LEASED", "")]
        list(_walk(j)), list(_walk(r))
    finally:
        conn.close()


def test_views_never_return_secret_columns():
    text = (Path(views.__file__)).read_text(encoding="utf-8")
    for col in SECRET_COLUMNS:
        assert not re.search(rf"\b{col}\b", text), col
    for cls in (views.Overview, views.TaskView, views.TaskEvent, views.JobLease, views.WorkerRow,
                views.ExperimentRow, views.DacpJob, views.DacpRound, views.DacpSlot):
        assert not {f.name for f in dataclasses.fields(cls)} & set(SECRET_COLUMNS)
