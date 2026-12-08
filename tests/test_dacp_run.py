"""T25 job orchestration, crash recovery, locking and metrics with fake workers."""
from __future__ import annotations

import json

import pytest

from hera import cli, compat
from hera.artifacts import gc
from hera.dacp import coordinator, labels, records, rounds, seeds, store as dstore, tensorfile
from hera.experiments import store as experiment_store
from hera.inference import parse_job_spec
from test_dacp_job_create import JOB_ID
from test_dacp_round_commit import LOCAL, start
from test_dacp_round_dispatch import certs, world  # noqa: F401
from test_dhca_dispatch import NOW, Crash, FakeClock


def run(world, **kw):
    driver = world.dispatcher
    return coordinator.run_job(
        world.conn, world.objects, world.gateway, driver, JOB_ID, LOCAL,
        clock_ms=world.clock, wall=lambda: NOW + world.clock() / 1000,
        sleep=world.clock.sleep, **kw)


def job(world):
    return dstore.get_job(world.conn, JOB_ID)


def event_payloads(world, typ):
    return [json.loads(row["payload_json"]) for row in
            experiment_store.events(world.conn, job(world)["experiment_id"]) if row["type"] == typ]


def train_offers(world):
    return [(worker, m.job_id, m.epoch, m.job_spec_hash)
            for worker, bridge in world.bridges.items() for m in bridge.requests
            if m.KIND == "offer" and world.spec_for(worker, m).params["entry"] == "train"]


def add_heldout_40(world):
    tasks = [f"heldout-{i:02d}" for i in range(40)]
    world.inputs["heldout_list"] = world.artifact(
        "heldout", kind="dataset",
        data=json.dumps({"format": "hera-heldout/1", "tasks": tasks}, indent=2).encode())
    sets, _ = tensorfile.decode_tokens(world.objects.get(world.inputs["eval_sets"]))
    sets["heldout"] = [tensorfile.Example(i, i % 2, (1, 2)) for i in range(len(tasks))]
    world.inputs["eval_sets"] = world.artifact("eval", data=tensorfile.encode_tokens(sets), kind="dataset")


def test_ten_rounds_fake_workers_finish_and_final_gate_promotes(world, hera_home, monkeypatch):
    add_heldout_40(world)
    start(world, monkeypatch, rounds_max=10, spot_num=0)
    assert run(world) == "finished"
    assert job(world)["status"] == "finished"
    assert world.conn.execute("SELECT MAX(round) FROM dacp_rounds WHERE job_id=?", (JOB_ID,)).fetchone()[0] == 10
    final = [p["final_gate"] for p in event_payloads(world, "note") if "final_gate" in p]
    assert len(final) == 1 and final[0]["action"] == "promote"
    links = experiment_store.links(world.conn, job(world)["experiment_id"], "output")
    assert sum(row["name"] == "adapter" for row in links) == 1
    assert len(event_payloads(world, "finished")) == 1
    assert not list(world.conn.execute("SELECT 1 FROM decisions"))
    offers = train_offers(world)
    assert run(world) == "finished"
    assert train_offers(world) == offers and len(event_payloads(world, "finished")) == 1
    assert experiment_store.verify(world.conn) == (True, None)


def test_three_abandoned_rounds_stall_the_job(world, hera_home):
    world.driver()
    for worker in ("pc-1", "pc-2"):
        world.bridges[worker].svc.eligible = lambda: False
    assert run(world) == "stalled"
    states = world.conn.execute("SELECT state FROM dacp_rounds WHERE job_id=? ORDER BY round", (JOB_ID,))
    assert [row[0] for row in states] == ["ABANDONED"] * 3
    assert len(event_payloads(world, "started")) == 1
    assert not event_payloads(world, "finished")


def test_restart_mid_training_continues_the_same_leases(world, hera_home, monkeypatch):
    start(world, monkeypatch, rounds_max=2, spot_num=0)
    old = world.clock

    def crash():
        held = world.conn.execute(
            "SELECT 1 FROM dacp_slots s JOIN job_leases l ON l.job_id=s.lease_job_id "
            "WHERE s.job_id=? AND l.state='RUNNING'", (JOB_ID,)).fetchone()
        if held is not None:
            raise Crash()

    old.hooks.append(crash)
    with pytest.raises(Crash):
        run(world, max_rounds=1)
    before = train_offers(world)
    assert len(before) == 2
    rows = world.conn.execute("SELECT job_id, state FROM job_leases WHERE job_id IN (?, ?)",
                              tuple(o[1] for o in before)).fetchall()
    assert len(rows) == 2 and all(row["state"] == "RUNNING" for row in rows)
    old_objects = {h for _, _, _, h in before}
    tree_objects = {parse_job_spec(world.objects.get(h)).inputs[0] for h in old_objects}
    plan = gc.plan(world.conn, world.objects, now=10**10, grace=0)
    assert not (old_objects | tree_objects).intersection(c.ident for c in plan.candidates)
    old.hooks.clear()
    world.clock = FakeClock(start=4)
    world.dispatcher.clock_ms = world.clock
    world.dispatcher.sleep = world.clock.sleep
    assert run(world, max_rounds=1, backend_for={"pc-1": "mlx", "pc-2": "mlx"}) == "running"
    assert train_offers(world) == before
    replayed = {row["job_id"]: row["epoch"] for row in
                world.conn.execute("SELECT job_id, epoch FROM job_results")}
    assert all(replayed[lease] == epoch for _, lease, epoch, _ in before)
    assert not world.conn.execute("SELECT 1 FROM artifact_pins WHERE name LIKE 'dacp-lease:%'").fetchall()
    assert len(event_payloads(world, "started")) == 1


@pytest.mark.parametrize("state", ["SCREENING", "AGGREGATED"])
def test_restart_after_delivery_before_commit_commits_once(world, hera_home, monkeypatch, state):
    start(world, monkeypatch, rounds_max=2, spot_num=0)
    original_finish = coordinator.RoundDriver.finish_round

    def crash(driver, round_, cfg):
        assert round_.state == rounds.RoundState.SCREENING
        if state == "AGGREGATED":
            world.conn.execute("UPDATE dacp_rounds SET state='AGGREGATED' WHERE job_id=?", (JOB_ID,))
            world.conn.execute("UPDATE dacp_slots SET state='ACCEPTED' WHERE job_id=? AND state='DELIVERED'",
                               (JOB_ID,))
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(coordinator.RoundDriver, "finish_round", crash)
        with pytest.raises(Crash):
            run(world, max_rounds=1)
    assert coordinator.RoundDriver.finish_round == original_finish
    before = train_offers(world)
    assert len(before) == 2
    assert run(world, max_rounds=1) == "running"
    assert train_offers(world) == before
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_checkpoints WHERE job_id=? AND round=1",
                              (JOB_ID,)).fetchone()[0] == 1
    assert len(event_payloads(world, "checkpoint")) == 1


def test_gc_apply_is_refused_while_the_lock_is_held(hera_home, capsys):
    assert cli.main(["init"]) == 0
    path = hera_home / "dacp" / "run.lock"
    path.parent.mkdir(exist_ok=True)
    with compat.try_lock_exclusive(path):
        assert cli.main(["artifact", "gc", "--apply"]) == 3
    assert "error: a DACP run is active; artifact gc --apply is refused until it stops" in capsys.readouterr().err


def test_gc_plan_still_works_while_dacp_holds_the_lock(hera_home, capsys):
    assert cli.main(["init"]) == 0
    path = hera_home / "dacp" / "run.lock"
    path.parent.mkdir(exist_ok=True)
    with compat.try_lock_exclusive(path):
        assert cli.main(["artifact", "gc"]) == 0
    assert "dry run" in capsys.readouterr().out


def test_metrics_are_integers_and_consistent(world, hera_home, monkeypatch):
    start(world, monkeypatch, rounds_max=3, spot_num=0)
    original_eval = coordinator.localrun.evaluate

    def timed(*args, **kwargs):
        world.clock.t += 11
        return original_eval(*args, **kwargs)

    monkeypatch.setattr(coordinator.localrun, "evaluate", timed)
    assert run(world, max_rounds=1) == "running"
    result = coordinator.metrics(world.conn, JOB_ID)
    assert all(type(value) is int for value in result.values())
    assert result["steps_total"] > 0
    assert result["bytes_per_step"] * result["steps_total"] <= result["wire_bytes_total"]
    assert result["verify_wall_ms"] == 22
    assert result["verify_share_milli"] == 22_000 // max(1, result["train_wall_ms"])
    assert result["scan_share_milli"] == 1000 * result["scan_wall_ms"] // max(1, result["train_wall_ms"])
    timings = {row["name"]: row["value"] for row in event_payloads(world, "metric")}
    assert timings["verify_wall_ms"] == result["verify_wall_ms"]


def test_scan_timing_counts_outer_operations_and_skips_unscanned_tensors(world):
    driver = world.driver()
    ticks = iter(range(100))
    elapsed = []
    created = records.EvalRequest(job=driver.job_hash, n_candidates=1, sets=("probe",), salt=0)
    parents = [f"artifact:{driver.job_hash}"]
    layout = (("test.b", (1, 1)),)
    with labels.measure_scans(lambda: next(ticks), elapsed.append):
        labels.put_record(world.conn, world.objects, world.gateway, created, kind="config", parents=parents)
        labels.put_tensors(world.conn, world.objects, world.gateway, tensorfile.zeros_like(layout),
                           kind="checkpoint", parents=parents, scan=False)
    labels.scan(world.conn, world.objects, world.gateway, driver.job_hash)
    assert elapsed == [1]


def test_metrics_read_steps_from_checkpoint_without_a_timing_metric(world):
    driver = world.driver()
    assert driver.finish_round(driver.run_training(1), LOCAL).state is rounds.RoundState.COMMITTED
    result = coordinator.metrics(world.conn, JOB_ID, store=world.objects)
    assert result["steps_total"] == 2 * driver.manifest.steps_h


def test_restart_reuses_the_recorded_spot_measurement(world, hera_home, monkeypatch):
    driver = start(world, monkeypatch, rounds_max=2, spot_num=1, spot_den=1)
    driver.run_training(1)
    slots = world.delivered()
    spot_key = job(world)["spot_key"]
    n = seeds.spot_draw(bytes.fromhex(spot_key), JOB_ID, 1, [0, 1], 1, 1)
    dstore.insert_spot_check(world.conn, JOB_ID, 0, 1, n, slots[n]["delta_hash"], 0, "ok")
    world.conn.execute("UPDATE dacp_rounds SET state='AGGREGATED' WHERE job_id=?", (JOB_ID,))
    world.conn.execute("UPDATE dacp_slots SET state='ACCEPTED' WHERE job_id=? AND state='DELIVERED'", (JOB_ID,))

    assert run(world, max_rounds=1) == "running"
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_spot_checks WHERE job_id=?", (JOB_ID,)).fetchone()[0] == 1
    assert len(event_payloads(world, "checkpoint")) == 1


def create_pre_fix_job(world, monkeypatch):
    """A job as create_job wrote it before the T25 follow-up: no experiment input link for eval_sets or a_file."""
    link = experiment_store.link

    def without_input_links(conn, experiment_id, role, name, content_hash):
        if role == "input" and name in ("eval-sets", "lora-a"):
            return None
        return link(conn, experiment_id, role, name, content_hash)

    with monkeypatch.context() as patch:
        patch.setattr(experiment_store, "link", without_input_links)
        world.driver()
    assert not experiment_store.links(world.conn, job(world)["experiment_id"], "input")
    return records.decode(world.objects.get(job(world)["manifest_hash"]), kind="dacp/job")


def test_run_refuses_when_an_input_was_collected(world, hera_home, monkeypatch):
    manifest = create_pre_fix_job(world, monkeypatch)
    removed, _ = gc.apply(world.conn, gc.plan(world.conn, world.objects, now=10**10, grace=0))
    assert manifest.eval_sets in {c.ident for c in removed}
    with pytest.raises(ValueError, match=manifest.eval_sets):
        run(world)
    assert job(world)["status"] == "created"
    assert not event_payloads(world, "started")
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_rounds WHERE job_id=?", (JOB_ID,)).fetchone()[0] == 0
    assert not train_offers(world)
    assert not world.objects.has(manifest.eval_sets)          # refused, not re-created


def test_run_links_inputs_of_a_pre_fix_job(world, hera_home, monkeypatch):
    manifest = create_pre_fix_job(world, monkeypatch)
    assert run(world, max_rounds=0) == "running"
    inputs = experiment_store.links(world.conn, job(world)["experiment_id"], "input")
    assert sorted((row["name"], row["hash"]) for row in inputs) == [
        ("eval-sets", manifest.eval_sets), ("lora-a", manifest.a_file)]
    assert run(world, max_rounds=0) == "running"              # linked once only
    assert len(experiment_store.links(world.conn, job(world)["experiment_id"], "input")) == 2
    plan = gc.plan(world.conn, world.objects, now=10**10, grace=0)
    assert {manifest.eval_sets, manifest.a_file}.isdisjoint(c.ident for c in plan.candidates)
    assert experiment_store.verify(world.conn) == (True, None)
