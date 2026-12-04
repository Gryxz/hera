"""UX-T05 read-only DACP views, using invented rounds and metrics."""
from __future__ import annotations

import sqlite3

import pytest

from hera import cli, paths
from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import rounds, store as dstore
from hera.experiments import store as experiments
from hera.store import db
from hera.ui import html, readonly, render, views, watch
from ui_fixtures import build

JOB = "12345678-1234-1234-1234-123456789abc"
SECRET = "f8" * 32
UNKNOWN = "<private reason>"


@pytest.fixture
def job(hera_home, monkeypatch, capsys):
    build(monkeypatch)
    capsys.readouterr()
    artifacts = LocalArtifactStore()
    conn = db.connect(paths.db_path())
    exp_id = conn.execute("SELECT id FROM experiments").fetchone()[0]
    previous = artifacts.put(b"invented job manifest")
    index.record(conn, artifacts, previous, kind="config", label="public", origin="local:test")
    dstore.insert_job(conn, job_id=JOB, manifest_hash=previous, experiment_id=exp_id,
                      task_id="t-1", spot_key=SECRET, at=1.0)
    cases = (
        (1, rounds.RoundState.COMMITTED, "", (
            rounds.Slot(0, rounds.SlotState.ACCEPTED, 1, "pc-1"),
            rounds.Slot(1, rounds.SlotState.REJECTED, 1, "pc-2", reason="receipt"))),
        (2, rounds.RoundState.ROLLED_BACK, "drift", (
            rounds.Slot(0, rounds.SlotState.ACCEPTED, 1, "pc-2"),
            rounds.Slot(1, rounds.SlotState.REJECTED, 1, "pc-1", reason=UNKNOWN))),
        (3, rounds.RoundState.COMMITTED, "", (
            rounds.Slot(0, rounds.SlotState.ACCEPTED, 1, "pc-1"),
            rounds.Slot(1, rounds.SlotState.DROPPED, 1, "pc-2", reason="expired"))),
    )
    for step, state, reason, slots in cases:
        dstore.upsert_round(conn, JOB, 0, rounds.Round(step, state, slots),
                           base_checkpoint=previous, at=1.0, reason=reason)
        for slot in slots:
            if slot.state is not rounds.SlotState.DROPPED:
                dstore.upsert_slot(conn, JOB, 0, step, slot, delta_bytes=12)
        checkpoint = artifacts.put(f"invented checkpoint {step}".encode())
        index.record(conn, artifacts, checkpoint, kind="checkpoint", label="public", origin="local:test")
        if state == rounds.RoundState.COMMITTED:
            dstore.insert_checkpoint(conn, checkpoint_hash=checkpoint, job_id=JOB, lineage=0, round=step,
                                     predecessor=None if step == 1 else previous, state_hash=checkpoint,
                                     momentum_hash=checkpoint, bundle_hash=None, origin="own", at=1.0, verified=True)
            experiments.append(conn, exp_id, "checkpoint",
                               {"round": step, "hash": checkpoint, "steps_total": step * 4})
            previous = checkpoint
        for name, value in (("probe_loss_e6", step * 20), ("heldout_correct", step), ("heldout_n", 4)):
            experiments.append(conn, exp_id, "metric", {"step": step, "name": name, "value": value})
    conn.close()
    return JOB


def test_detail_counts_match_the_tables(job):
    conn = readonly.open_readonly()
    try:
        detail = views.dacp_detail(conn, job)
    finally:
        conn.close()
    assert (detail.head_round, detail.head_lineage) == (3, 0)
    assert [(r.round, r.state, r.accepted, r.rejected) for r in detail.rounds] == [
        (3, "COMMITTED", 1, 0), (2, "ROLLED_BACK", 1, 1), (1, "COMMITTED", 1, 1)]
    assert [(w.worker_id, w.delivered, w.accepted, w.rejected_by_reason, w.dropped)
            for w in detail.workers] == [
        ("pc-1", 3, 2, (("other", 1),), 0), ("pc-2", 2, 1, (("receipt", 1),), 1)]
    assert (detail.steps_total, detail.wire_bytes_total, detail.bytes_per_step) == (12, 60, 5)
    assert detail.probe_loss == ((1, 20), (2, 40), (3, 60))
    assert detail.heldout == ((1, 1, 4), (2, 2, 4), (3, 3, 4))


def test_rejection_reasons_are_from_the_closed_list(job, capsys):
    assert cli.main(["watch", "--dacp", job, "--once", "--plain"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("== DACP ")
    assert all(reason in out for reason in ("drift", "receipt", "other"))
    assert UNKNOWN not in out
    assert cli.main(["report", "--html", "dacp.html"]) == 0
    doc = (paths.hera_home() / "reports" / "dacp.html").read_text()
    assert doc.count("<svg") == 2 and UNKNOWN not in doc and "&lt;private reason&gt;" not in doc


def test_no_spot_key_in_any_view_or_output(job):
    denied = []

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table == "dacp_jobs" and column == "spot_key":
            denied.append(column)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn = readonly.open_readonly()
    conn.set_authorizer(authorize)
    try:
        data = watch.collect(conn, 0.0, dacp_job=job)
        report = html.collect_all(conn)
    finally:
        conn.close()
    assert not denied
    for output in (repr(data), repr(report), repr(render.sections(data)), html.render(report, generated_at=0.0)):
        assert SECRET not in output and "spot_key" not in output


@pytest.mark.xfail(strict=True, reason="OPEN BUG UI-1: DACP overview ignores the pinned rollback head")
def test_dacp_overview_and_detail_show_the_same_pinned_head(job):
    conn = db.connect(paths.db_path())
    try:
        (earlier,) = conn.execute("SELECT checkpoint_hash FROM dacp_checkpoints WHERE job_id=? AND round=1",
                                  (job,)).fetchone()
        index.pin(conn, earlier, f"dacp:{job}:head", actor="human:test")
        assert views.dacp_detail(conn, job).head_round == 1
        (summary,) = views.dacp_jobs(conn)
        assert summary.head_round == 1
    finally:
        conn.close()
