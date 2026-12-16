"""Artifact gc bugs found by the second hunt (OPEN-BUGS.md, GC-<n>). A bug's test is marked xfail(strict=True)
while the bug is open and runs unmarked once it is fixed. Hashes, ids and bytes are invented."""
from __future__ import annotations

import json
import os
import shutil
import time

import pytest

from hera import cli, paths
from hera.artifacts import gc, index, manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import coordinator
from hera.dhca import dispatch
from hera.dhca import scheduler as S
from hera.dhca.dispatch import parse_record
from hera.store import db
from test_dacp_job_create import JOB_ID
from test_dacp_round_commit import start
from test_dacp_round_dispatch import certs, world  # noqa: F401
from test_dacp_run import run, train_offers
from test_dhca_dispatch import Crash, FakeClock, one, results  # noqa: F401
from test_dhca_scheduler import JOB, to_collecting


def _collect_later(conn, store) -> set[str]:
    """`hera artifact gc --apply` run more than a day after the last write, with no DACP run holding the lock."""
    removed, _skipped = gc.apply(conn, gc.plan(conn, store, now=time.time() + 2 * gc.GRACE_SECONDS))
    return {c.ident for c in removed}


def _age(store, *hashes):
    """Set the objects' mtime past the grace period."""
    t = time.time() - 3 * gc.GRACE_SECONDS
    for h in hashes:
        os.utime(store.object_path(h), (t, t), follow_symlinks=False)


def _old(conn, store, *hashes):
    """Index invented worker outputs and age their files past the grace period."""
    for h in hashes:
        if index.get(conn, h) is None:
            index.record(conn, store, h, kind="worker-output", label="public", origin="worker:pc-1")
    _age(store, *hashes)


def _json(store, **fields) -> str:
    return store.put(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii"))


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


# -- GC-1 (fixed): the delivered output trees of an unfinished DACP round ------------------------------------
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


# -- GC-2 (fixed): everything an accepted job's output record names ------------------------------------------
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


def test_an_offline_gc_keeps_the_output_tree_of_an_accepted_lease_whose_slot_is_not_delivered(
        world, hera_home, monkeypatch):
    start(world, monkeypatch, rounds_max=2, spot_num=0)

    def crash(driver, outcome, expected_size):     # stops after the lease is ACCEPTED, before the slot is DELIVERED
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(coordinator.RoundDriver, "_delivered", crash)
        with pytest.raises(Crash):
            run(world, max_rounds=1)
    accepted = world.conn.execute(
        "SELECT s.slot FROM dacp_slots s JOIN job_leases l ON l.job_id=s.lease_job_id "
        "WHERE s.job_id=? AND s.state='LEASED' AND l.state='ACCEPTED'", (JOB_ID,)).fetchall()
    assert len(accepted) == 1
    offers = train_offers(world)

    _collect_later(world.conn, world.objects)
    assert run(world, max_rounds=1) == "running"
    assert train_offers(world) == offers        # the accepted result is read back, never dispatched again
    slots = world.conn.execute(
        "SELECT slot, state, reason FROM dacp_slots WHERE job_id=? AND round=1 AND state<>'OPEN' "
        "ORDER BY slot", (JOB_ID,)).fetchall()
    assert [tuple(row) for row in slots] == [(0, "ACCEPTED", ""), (1, "ACCEPTED", "")]
    assert world.conn.execute("SELECT state FROM dacp_rounds WHERE job_id=? AND round=1",
                              (JOB_ID,)).fetchone()[0] == "COMMITTED"


def test_a_result_accepted_after_the_plan_keeps_what_its_record_names(conn, store, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "result.txt").write_bytes(b"invented result\n")
    tree = store.put_tree(out)
    (member,) = [e["sha256"] for e in manifest.load_tree(store, tree)]
    stdout, stderr = store.put(b"invented stdout\n"), store.put(b"")
    record = _json(store, exit=0, stderr=stderr, stdout=stdout, timed_out=False, tree=tree, truncated=False)
    assert parse_record(store.get(record))["tree"] == tree
    named = {record, stdout, stderr, tree, member}
    _old(conn, store, *named)
    plan = gc.plan(conn, store)
    assert named <= {c.ident for c in plan.candidates}             # nothing roots them yet
    to_collecting(conn)                                            # the job's result is accepted now
    assert S.accept_result(conn, job_id=JOB, epoch=1, output_manifest_hash=record, at=5.0) is True
    removed, _skipped = gc.apply(conn, plan)
    assert not named & {c.ident for c in removed}
    assert all(store.has(h) and index.get(conn, h) is not None for h in named)


def test_a_record_without_a_tree_keeps_its_stdout_and_stderr(conn, store):
    stdout, stderr = store.put(b"invented partial stdout\n"), store.put(b"invented stderr\n")
    record = _json(store, exit=None, stderr=stderr, stdout=stdout, timed_out=True, tree=None, truncated=True)
    assert parse_record(store.get(record))["tree"] is None
    _old(conn, store, record, stdout, stderr)
    index.pin(conn, record, "keep", actor="human:test")
    assert not {record, stdout, stderr} & {c.ident for c in gc.plan(conn, store).candidates}


def test_json_that_is_not_an_output_record_names_nothing(conn, store):
    stdout, stderr = store.put(b"invented stdout\n"), store.put(b"invented stderr\n")
    other = _json(store, exit=0, note="invented", stderr=stderr, stdout=stdout, timed_out=False, tree=None,
                  truncated=False)
    _old(conn, store, other, stdout, stderr)
    index.pin(conn, other, "keep", actor="human:test")
    candidates = {c.ident for c in gc.plan(conn, store).candidates}
    assert other not in candidates and {stdout, stderr} <= candidates


def test_gc_reads_the_record_the_dispatcher_writes():
    assert gc._RECORD_KEYS == dispatch.RECORD_KEYS
    assert gc._RECORD_CAP_BYTES == dispatch.RECORD_CAP_BYTES


# -- GC-3 (fixed): an object file that another process removes while this one lists the store ---------------
def _removed_once_listed(monkeypatch, victim) -> list:
    """Another process (a concurrent `hera artifact gc --apply`) unlinks `victim` after this one listed its
    directory and just before this one lstat()s it."""
    real = os.lstat
    fired = []

    def lstat(path, *args, **kwargs):
        if not fired and os.fspath(path) == os.fspath(victim):
            fired.append(True)
            os.unlink(victim)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(gc.os, "lstat", lstat)
    return fired


def test_gc_plan_skips_an_object_removed_after_the_listing(conn, store, monkeypatch):
    kept, gone = store.put(b"invented object one"), store.put(b"invented object two")
    _age(store, kept, gone)
    fired = _removed_once_listed(monkeypatch, store.object_path(gone))
    plan = gc.plan(conn, store)
    assert fired
    assert [c.ident for c in plan.candidates] == [kept]


def test_gc_apply_skips_an_object_removed_while_it_lists_the_store(conn, store, monkeypatch):
    kept, gone = store.put(b"invented object one"), store.put(b"invented object two")
    _age(store, kept, gone)
    plan = gc.plan(conn, store)
    assert {c.ident for c in plan.candidates} == {kept, gone}
    fired = _removed_once_listed(monkeypatch, store.object_path(gone))
    removed, skipped = gc.apply(conn, plan)
    assert fired and not skipped
    assert {c.ident for c in removed} == {kept, gone}
    assert not store.has(kept) and not store.has(gone)


@pytest.mark.parametrize("argv", [["gc"], ["gc", "--apply"], ["verify", "--all"]])
def test_artifact_commands_survive_an_object_removed_while_they_list_the_store(hera_home, monkeypatch, capsys,
                                                                                argv):
    assert cli.main(["init"]) == 0
    store = LocalArtifactStore()
    kept, gone = store.put(b"invented object one"), store.put(b"invented object two")
    _age(store, kept, gone)
    capsys.readouterr()
    fired = _removed_once_listed(monkeypatch, store.object_path(gone))
    assert cli.main(["artifact", *argv]) == 0
    out = capsys.readouterr().out
    assert fired and kept in out and gone not in out


def test_gc_plan_still_drops_the_row_of_an_indexed_object_removed_after_the_listing(conn, store, monkeypatch):
    gone = store.put(b"invented indexed object")
    _old(conn, store, gone)
    fired = _removed_once_listed(monkeypatch, store.object_path(gone))
    plan = gc.plan(conn, store)
    assert fired
    assert [(c.kind, c.ident) for c in plan.candidates] == [("indexed", gone)]


def test_verify_all_reports_an_indexed_object_removed_while_it_lists_the_store(hera_home, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    store = LocalArtifactStore()
    kept, gone = store.put(b"invented object one"), store.put(b"invented object two")
    conn = db.connect(paths.db_path())
    try:
        for h in (kept, gone):
            index.record(conn, store, h, kind="dataset", label="public", origin="local:test")
    finally:
        conn.close()
    capsys.readouterr()
    fired = _removed_once_listed(monkeypatch, store.object_path(gone))
    assert cli.main(["artifact", "verify", "--all"]) == 1
    assert fired
    assert sorted(capsys.readouterr().out.splitlines()) == sorted([f"{kept} ok", f"{gone} missing"])


# -- GC-4 (fixed): a command output record's stdout and stderr are byte streams, never read as trees -----------
def _large_and_starts_like_a_manifest(store) -> str:
    """An object one byte over the manifest size limit that starts as every canonical manifest does. A remote
    worker may return one as its stdout or stderr: the dispatcher accepts an output object up to 512 MiB."""
    return store.put(b'{"entries":[' + b" " * (manifest.MAX_MANIFEST_BYTES - 11))


def _nested_tree(store, tmp_path) -> tuple[str, str]:
    """(a tree manifest, its one member)."""
    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / "deep.txt").write_bytes(b"invented deep file\n")
    tree = store.put_tree(inner)
    (member,) = [e["sha256"] for e in manifest.load_tree(store, tree)]
    return tree, member


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_large_output_stream_that_starts_like_a_manifest_does_not_stop_gc(conn, store, tmp_path, stream):
    out = tmp_path / "out"
    out.mkdir()
    (out / "result.txt").write_bytes(b"invented result\n")
    tree = store.put_tree(out)
    (member,) = [e["sha256"] for e in manifest.load_tree(store, tree)]
    large, small = _large_and_starts_like_a_manifest(store), store.put(b"invented stream\n")
    streams = {"stdout": large, "stderr": small} if stream == "stdout" else {"stdout": small, "stderr": large}
    record = _json(store, exit=0, timed_out=False, tree=tree, truncated=False, **streams)
    assert parse_record(store.get(record))[stream] == large
    spare = store.put(b"invented unreferenced output")
    named = {record, large, small, tree, member}
    _old(conn, store, *named, spare)
    to_collecting(conn)
    assert S.accept_result(conn, job_id=JOB, epoch=1, output_manifest_hash=record, at=5.0) is True

    plan = gc.plan(conn, store)
    assert {c.ident for c in plan.candidates} == {spare}
    removed, skipped = gc.apply(conn, plan)
    assert [c.ident for c in removed] == [spare] and not skipped
    assert all(store.has(h) and index.get(conn, h) is not None for h in named)


def test_a_result_with_a_large_stdout_accepted_after_the_plan_does_not_stop_apply(conn, store):
    large, stderr = _large_and_starts_like_a_manifest(store), store.put(b"")
    record = _json(store, exit=0, stderr=stderr, stdout=large, timed_out=False, tree=None, truncated=False)
    spare = store.put(b"invented unreferenced output")
    _old(conn, store, record, large, stderr, spare)
    plan = gc.plan(conn, store)
    assert {c.ident for c in plan.candidates} == {record, large, stderr, spare}
    to_collecting(conn)                                            # the job's result is accepted now
    assert S.accept_result(conn, job_id=JOB, epoch=1, output_manifest_hash=record, at=5.0) is True
    removed, skipped = gc.apply(conn, plan)
    assert [c.ident for c in removed] == [spare]
    assert {c.ident for c, _why in skipped} == {record, large, stderr}
    assert all(store.has(h) and index.get(conn, h) is not None for h in (record, large, stderr))


def test_a_stream_that_is_also_a_member_of_the_output_tree_is_still_read_as_a_tree(conn, store, tmp_path):
    inner, deep = _nested_tree(store, tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "inner.json").write_bytes(store.get(inner))   # the job wrote that manifest into its workspace...
    tree = store.put_tree(out)
    assert [e["sha256"] for e in manifest.load_tree(store, tree)] == [inner]
    stderr = store.put(b"")
    record = _json(store, exit=0, stderr=stderr, stdout=inner, timed_out=False, tree=tree,
                   truncated=False)                      # ...and printed it
    named = {record, stderr, tree, inner, deep}
    _old(conn, store, *named)
    to_collecting(conn)
    assert S.accept_result(conn, job_id=JOB, epoch=1, output_manifest_hash=record, at=5.0) is True
    assert not named & {c.ident for c in gc.plan(conn, store).candidates}


def test_a_stream_pinned_as_a_tree_after_the_plan_keeps_its_members(conn, store, tmp_path):
    inner, deep = _nested_tree(store, tmp_path)
    stderr = store.put(b"")
    record = _json(store, exit=0, stderr=stderr, stdout=inner, timed_out=False, tree=None, truncated=False)
    _old(conn, store, record, stderr, inner, deep)
    to_collecting(conn)
    assert S.accept_result(conn, job_id=JOB, epoch=1, output_manifest_hash=record, at=5.0) is True
    plan = gc.plan(conn, store)
    assert [c.ident for c in plan.candidates] == [deep]          # a stdout is kept, never read as a tree
    index.pin(conn, inner, "keep", actor="human:test")           # the same bytes, pinned as a tree now
    removed, skipped = gc.apply(conn, plan)
    assert not removed
    assert [(c.ident, why) for c, why in skipped] == [(deep, "member of a tree rooted since gc plan")]
    assert store.has(deep) and index.get(conn, deep) is not None


# -- GC-5 (open, waits for the owner): a large object that starts like a manifest in an accepted output tree ----
@pytest.mark.xfail(strict=True, raises=gc.GcError, reason="OPEN BUG GC-5: a file over 64 MiB that starts like a "
                   "manifest in an accepted job's output tree, or such an object as its tree, stops every later "
                   "gc; the fix changes the ARTIFACTS-3 refusal and waits for the owner")
@pytest.mark.parametrize("part", ["file", "tree"])
def test_a_large_part_of_an_output_tree_that_starts_like_a_manifest_does_not_stop_gc(conn, store, tmp_path, part):
    large = _large_and_starts_like_a_manifest(store)
    if part == "file":         # a repository file left in the workspace, or a file a worker lists as an output
        out = tmp_path / "out"
        out.mkdir()
        shutil.copyfile(store.object_path(large), out / "data.json")
        (out / "result.txt").write_bytes(b"invented result\n")
        tree = store.put_tree(out)
        files = {e["path"]: e["sha256"] for e in manifest.load_tree(store, tree)}
        assert files["data.json"] == large
    else:                      # a worker lists its tree among its outputs, which are capped at 512 MiB, not 64
        tree, files = large, {}
    stdout, stderr = store.put(b"invented stdout\n"), store.put(b"")
    record = _json(store, exit=0, stderr=stderr, stdout=stdout, timed_out=False, tree=tree, truncated=False)
    spare = store.put(b"invented unreferenced output")
    named = {record, stdout, stderr, tree, large, *files.values()}
    _old(conn, store, *named, spare)
    to_collecting(conn)
    assert S.accept_result(conn, job_id=JOB, epoch=1, output_manifest_hash=record, at=5.0) is True

    plan = gc.plan(conn, store)
    assert {c.ident for c in plan.candidates} == {spare}
    removed, skipped = gc.apply(conn, plan)
    assert [c.ident for c in removed] == [spare] and not skipped
    assert all(store.has(h) and index.get(conn, h) is not None for h in named)
