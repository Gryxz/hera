"""Open bugs in artifact gc found by the second hunt (OPEN-BUGS.md, "Second hunt, Dec 9 2026: artifact gc").
Each test is marked xfail(strict=True) until the bug is fixed. Hashes, ids and bytes are invented."""
from __future__ import annotations

import time

import pytest

from hera.artifacts import gc, index, manifest
from hera.dacp import coordinator
from hera.dhca.dispatch import parse_record
from test_dacp_job_create import JOB_ID
from test_dacp_round_commit import start
from test_dacp_round_dispatch import certs, world  # noqa: F401
from test_dacp_run import run
from test_dhca_dispatch import Crash, FakeClock, one, results  # noqa: F401


def _collect_later(conn, store) -> set[str]:
    """`hera artifact gc --apply` run more than a day after the last write, with no DACP run holding the lock."""
    removed, _skipped = gc.apply(conn, gc.plan(conn, store, now=time.time() + 2 * gc.GRACE_SECONDS))
    return {c.ident for c in removed}


# -- GC-1: the delivered output trees of an unfinished DACP round --------------------------------------------
@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="OPEN BUG GC-1: gc roots an accepted lease's output record (job_results) but not the "
                          "output tree it names, so an offline gc between a crash and the resume deletes the "
                          "delivered trees and the resumed round rejects both honest deliveries ('receipt')")
def test_an_offline_gc_keeps_the_delivered_outputs_of_an_unfinished_round(world, hera_home, monkeypatch):
    start(world, monkeypatch, rounds_max=2, spot_num=0)

    def crash(driver, round_, cfg):          # `hera dacp run` stops after both deliveries (crash, Ctrl-C)
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(coordinator.RoundDriver, "finish_round", crash)
        with pytest.raises(Crash):
            run(world, max_rounds=1)
    delivered = world.delivered()
    assert len(delivered) == 2
    trees = {parse_record(world.objects.get(row[0]))["tree"] for row in world.conn.execute(
        "SELECT r.output_manifest_hash FROM job_results r JOIN dacp_slots s ON s.lease_job_id=r.job_id "
        "WHERE s.job_id=? AND s.state='DELIVERED'", (JOB_ID,))}
    assert len(trees) >= 1

    # The run lock went with the process, so a routine `hera artifact gc --apply` may run before the resume.
    removed = _collect_later(world.conn, world.objects)
    assert not trees & removed, "gc removed the output tree of a delivered slot"

    assert run(world, max_rounds=1) == "running"
    slots = world.conn.execute(
        "SELECT slot, state, reason FROM dacp_slots WHERE job_id=? AND round=1 AND state<>'OPEN' "
        "ORDER BY slot", (JOB_ID,)).fetchall()
    assert [tuple(row) for row in slots] == [(0, "ACCEPTED", ""), (1, "ACCEPTED", "")]
    assert world.conn.execute("SELECT state FROM dacp_rounds WHERE job_id=? AND round=1",
                              (JOB_ID,)).fetchone()[0] == "COMMITTED"


# -- GC-2: everything an accepted job's output record names --------------------------------------------------
@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="OPEN BUG GC-2: gc keeps an accepted job's output record (job_results) but deletes the "
                          "stdout, stderr and output tree it names, and the tree's files")
def test_gc_keeps_everything_an_accepted_job_record_names(one):
    c, _svc, _bridge, _router = one
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)
    assert out.state == "ACCEPTED"
    assert results(c.conn) == [(job.job_id, 1, out.record_hash)]      # the record, not the tree
    record = parse_record(c.store.get(out.record_hash))
    files = {e["sha256"] for e in manifest.load_tree(c.store, record["tree"])}
    named = {record["stdout"], record["stderr"], record["tree"], *files}

    removed = _collect_later(c.conn, c.store)
    assert out.record_hash not in removed
    assert not named & removed, "gc removed objects that an accepted job's output record names"
    assert all(c.store.has(h) and index.get(c.conn, h) is not None for h in named)
    assert manifest.verify_tree(c.store, record["tree"]) is True
