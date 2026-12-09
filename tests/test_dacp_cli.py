"""T28 command-line coverage using the real CLI, store and in-process fake workers."""
from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace

import pytest

from hera import cli, paths
from hera.artifacts import index, manifest as artifact_manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import checkpoints, coordinator, records, store as dstore
from hera.experiments import store as experiment_store
from hera.store import db
from test_dacp_job_create import JOB_ID, SEED, SPOT_KEY
from test_dacp_round_dispatch import RoundWorld, certs  # noqa: F401
from test_dhca_dispatch import _write_creds
from test_dhca_dispatch import FAST, NOW


@pytest.fixture
def cli_world(hera_home, tmp_path, certs, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    paths.config_path().write_text('[dacp]\nbackend = "fake"\n')
    capsys.readouterr()
    conn = db.connect(paths.db_path())
    world = RoundWorld(conn, tmp_path, certs)
    disk = LocalArtifactStore()
    for row in conn.execute("SELECT hash FROM artifacts"):
        disk.put_file(world.objects.object_path(row[0]), expected=row[0])
    world.objects = disk
    _write_creds(paths.certs_dir(), certs)
    monkeypatch.setattr(cli, "_WORKER_SEAMS", {
        "resolver": lambda _host, _port: ["10.0.0.5"], "worker_connector": world.router})
    from hera.dacp import cli as dacp_cli
    monkeypatch.setattr(dacp_cli, "_DISPATCH_SEAMS", {
        "clock_ms": world.clock, "wall": lambda: NOW, "sleep": world.clock.sleep,
        "lease_config": FAST})
    yield world
    for bridge in world.bridges.values():
        assert bridge.svc.wait_idle(10)
    conn.close()


def _atom(value):
    return json.dumps(value, separators=(",", ":"))


def _write_job_inputs(world, tmp_path):
    values = {
        "base_model": world.base_hash,
        "train_set": world.inputs["train_set"],
        "eval_sets": world.inputs["eval_sets"],
        "heldout_list": world.inputs["heldout_list"],
    }
    params = world.params(rounds_max=4)
    params.update(slots=1, min_accept=1, layer_to=0, outer_opt="nesterov", outer_lr_milli=500, outer_mu_milli=500)
    cfg = tmp_path / "job.toml"
    cfg.write_text(
        "[inputs]\n" + "".join(f"{key} = {_atom(value)}\n" for key, value in values.items())
        + "\n[job]\ncoordinator_id = \"coord-a\"\ntarget = \"adapter:toy\"\n"
          "code_commit = \"" + "ab" * 20 + "\"\nparticipants = [\"pc-1\"]\nmirrors = []\n"
        + "\n[params]\n" + "".join(f"{key} = {_atom(value)}\n" for key, value in sorted(params.items())))
    layout = tmp_path / "layout.json"
    layout.write_text(json.dumps([["l0.q_proj", 4, 2], ["l0.v_proj", 4, 2]]))
    return cfg, layout


def _run_fixture_job_create(cfg, layout):
    from hera.dacp import cli as dacp_cli

    # Pin the invented job inputs while exercising the actual scanner and CLI.
    draws = iter((SEED, SPOT_KEY))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dacp_cli.dispatch, "new_job_id", lambda: JOB_ID)
        patch.setattr(dacp_cli, "secrets", SimpleNamespace(token_hex=lambda _n: next(draws)))
        return cli.main(["dacp", "job", "create", "--config", str(cfg), "--layout", str(layout),
                         "--by", "human:test"])


def _create_job(cli_world, tmp_path, capsys):
    cfg, layout = _write_job_inputs(cli_world, tmp_path)
    status = _run_fixture_job_create(cfg, layout)
    captured = capsys.readouterr()
    assert status == 0, captured.err
    out = captured.out
    match = re.search(r"job: ([0-9a-f-]{36})\nmanifest: ([0-9a-f]{64})", out)
    assert match, out
    return match.group(1), match.group(2)


def test_model_import_prints_a_tree_hash_and_indexes_public(cli_world, tmp_path, capsys):
    source = tmp_path / "invented-model"
    source.mkdir()
    (source / "weights.bin").write_bytes(b"invented model weights")
    assert cli.main(["dacp", "model", "import", str(source), "--by", "human:test"]) == 0
    out = capsys.readouterr().out.strip()
    assert re.fullmatch(r"[0-9a-f]{64}", out)
    conn = db.connect(paths.db_path())
    try:
        root = index.get(conn, out)
        assert root is not None and root["label"] == "public" and root["kind"] == "weights"
        members = [entry["sha256"] for entry in artifact_manifest.load_tree(LocalArtifactStore(), out)]
        assert members
        assert all(index.get(conn, h)["label"] == "public" for h in members)
    finally:
        conn.close()


def test_data_import_and_heldout_import_print_public_hashes(cli_world, tmp_path, capsys):
    train = tmp_path / "train.tok"
    train.write_bytes(cli_world.objects.get(cli_world.inputs["train_set"]))
    assert cli.main(["dacp", "data", "import", str(train), "--kind", "train", "--by", "human:test"]) == 0
    assert re.fullmatch(r"[0-9a-f]{64}\n", capsys.readouterr().out)
    heldout = tmp_path / "heldout.json"
    heldout.write_text(json.dumps({"format": "hera-heldout/1", "tasks": ["toy-a", "toy-b"]}))
    assert cli.main(["dacp", "data", "heldout", str(heldout), "--by", "human:test"]) == 0
    assert re.fullmatch(r"[0-9a-f]{64}\n", capsys.readouterr().out)


def test_job_create_then_status_json(cli_world, tmp_path, capsys):
    job, manifest_hash = _create_job(cli_world, tmp_path, capsys)
    assert manifest_hash
    assert cli.main(["dacp", "status", job, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {"rounds", "slots", "head", "steps_total", "wire_bytes_total"} <= data.keys()
    assert data["head"] == dstore.canonical_head(cli_world.conn, job)


def test_status_without_job_is_one_json_object(cli_world, capsys):
    assert cli.main(["dacp", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"jobs": []}


def test_run_two_rounds_then_status_shows_two_committed(cli_world, tmp_path, capsys):
    job, _ = _create_job(cli_world, tmp_path, capsys)
    assert cli.main(["dacp", "run", job, "--rounds", "2"]) == 0
    assert "running" in capsys.readouterr().out
    assert cli.main(["dacp", "status", job, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["rounds"]["committed"] == 2


def test_preflight_uses_configured_backend_and_selected_worker(cli_world, tmp_path, capsys):
    job, _ = _create_job(cli_world, tmp_path, capsys)
    assert cli.main(["dacp", "preflight", "--job", job, "--worker", "pc-1"]) == 0
    assert capsys.readouterr().out == "ready\n"


def test_rollback_moves_the_head_and_starts_a_new_lineage(cli_world, tmp_path, capsys):
    job, _ = _create_job(cli_world, tmp_path, capsys)
    assert cli.main(["dacp", "run", job, "--rounds", "2"]) == 0
    capsys.readouterr()
    assert cli.main(["dacp", "rollback", job, "--to-round", "1", "--by", "human:owner"]) == 0
    capsys.readouterr()
    assert cli.main(["dacp", "status", job, "--json"]) == 0
    rolled = json.loads(capsys.readouterr().out)
    assert checkpoints.load(cli_world.objects, rolled["head"]).round == 1
    assert rolled["head"] != dstore.canonical_head(cli_world.conn, job)

    assert cli.main(["dacp", "run", job, "--rounds", "1"]) == 0
    capsys.readouterr()
    assert cli.main(["dacp", "status", job, "--json"]) == 0
    continued = json.loads(capsys.readouterr().out)
    active = checkpoints.load(cli_world.objects, continued["head"])
    assert active.round == 2 and active.lineage == 1
    assert active.coordinator_id == "coord-a"


def test_rollback_needs_a_human(cli_world, tmp_path, capsys):
    job, _ = _create_job(cli_world, tmp_path, capsys)
    assert cli.main(["dacp", "run", job, "--rounds", "1"]) == 0
    capsys.readouterr()
    before = dstore.canonical_head(cli_world.conn, job)
    assert cli.main(["dacp", "rollback", job, "--to-round", "0", "--by", "rule:automatic"]) == 3
    assert dstore.canonical_head(cli_world.conn, job) == before


def test_rollback_refuses_a_finished_job(cli_world, tmp_path, capsys):
    job, _ = _create_job(cli_world, tmp_path, capsys)
    assert cli.main(["dacp", "run", job]) == 0
    assert "finished" in capsys.readouterr().out
    conn = cli_world.conn
    experiment_id = dstore.get_job(conn, job)["experiment_id"]

    def snapshot():
        head, rollback_lineage = coordinator.local_head(conn, job)
        pins = conn.execute("SELECT hash,name,actor,pinned_at,note FROM artifact_pins WHERE name=?",
                            (f"dacp:{job}:head",)).fetchall()
        return (dstore.get_job(conn, job)["status"], head, rollback_lineage,
                checkpoints.load(cli_world.objects, head).lineage, [tuple(p) for p in pins],
                [tuple(e) for e in experiment_store.events(conn, experiment_id)])

    before = snapshot()
    assert before[0] == "finished" and len(before[4]) == 1
    # M1: finished is terminal; continuing from an earlier round would be an M2 fork (architect answer section 11).
    assert cli.main(["dacp", "rollback", job, "--to-round", "1", "--by", "human:owner"]) == 3
    assert "error: ValueError" in capsys.readouterr().err
    assert snapshot() == before


def test_export_adapter_bytes_hash_to_the_head_state(cli_world, tmp_path, capsys):
    job, _ = _create_job(cli_world, tmp_path, capsys)
    out = tmp_path / "adapter.hdt"
    assert cli.main(["dacp", "export-adapter", job, "--out", str(out)]) == 0
    capsys.readouterr()
    head = dstore.canonical_head(cli_world.conn, job)
    state = checkpoints.load(cli_world.objects, head).state
    assert hashlib.sha256(out.read_bytes()).hexdigest() == state


def test_help_lists_every_subcommand(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["dacp", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in ("model", "data", "job", "preflight", "run", "status", "rollback", "workers", "mirrors",
                 "import", "export-adapter"):
        assert name in out


def test_import_wires_local_unindexed_evaluator_and_fresh_spot_key(cli_world, tmp_path, capsys, monkeypatch):
    from hera.dacp import cli as dacp_cli, localrun, mirror

    paths.config_path().write_text(
        '[dacp]\ncoordinator_id = "local-coordinator"\nparticipants = ["pc-1"]\n'
        'mirrors = ["pc-3"]\ntarget = "adapter:toy"\ncode_commit = "' + "ab" * 20 + '"\n'
        'backend = "fake"\n')
    head = SimpleNamespace(job="foreign-manifest", coordinator_id="foreign-coordinator")
    monkeypatch.setattr(mirror, "find_heads", lambda _store: [head])
    measured = []
    expected = object()
    monkeypatch.setattr(localrun, "measure_unindexed", lambda *args, **kwargs: measured.append((args, kwargs)) or expected)
    captured = {}

    def import_chain(_conn, _store, _gateway, mirror_store, got_head, **kwargs):
        captured.update(kwargs)
        captured["mirror_store"] = mirror_store
        captured["head"] = got_head
        job = SimpleNamespace(job="foreign-manifest")
        assert kwargs["evaluate"]("manifest", "m", ("g", "candidate"), ("probe",)) is expected
        return job

    monkeypatch.setattr(mirror, "import_chain", import_chain)
    assert cli.main(["dacp", "import", "--mirror-store", str(tmp_path / "mirror"), "--by", "human:owner"]) == 0
    assert capsys.readouterr().out == "foreign-manifest\n"
    assert captured["head"] is head
    assert captured["coordinator_id"] == "local-coordinator"
    assert captured["coordinator_id"] != head.coordinator_id
    assert captured["participants"] == ["pc-1"] and captured["mirrors"] == ["pc-3"]
    assert captured["target"] == "adapter:toy" and captured["code_commit"] == "ab" * 20
    assert re.fullmatch(r"[0-9a-f]{64}", captured["spot_key_hex"])
    assert measured and measured[0][0][2:4] == ("manifest", "m")
    assert measured[0][0][4:6] == (("g", "candidate"), ("probe",))
    assert measured[0][0][6].backend == "fake"
    assert measured[0][1]["work_root"]


def test_preflight_emit_layout_then_job_create_round_trip(cli_world, tmp_path, capsys, monkeypatch):
    from hera.dacp import localrun
    from hera.dacp.trainer import core

    source = tmp_path / "local-model"
    source.mkdir()
    (source / "weights").write_bytes(b"invented weights for local preflight")
    assert cli.main(["dacp", "model", "import", str(source), "--by", "human:test"]) == 0
    model = capsys.readouterr().out.strip()
    cfg, layout = _write_job_inputs(cli_world, tmp_path)
    cfg.write_text(cfg.read_text().replace(cli_world.base_hash, model))
    layout.unlink()
    # Exercise the actual trainer entry at the sandbox boundary, with no network credentials.
    paths.certs_dir().rename(tmp_path / "unused-certs")

    def run_entry(store, entry, tree, config, *, work_root, emit_layout):
        assert config.backend == "fake" and config.gpu is None and not config.allow_unsandboxed
        cwd = work_root / "test-trainer"
        store.materialize(tree, cwd)
        assert core.run(entry, config.backend, str(cwd), config.model_dir, None, emit_layout=emit_layout) == 0
        return {"exit": 0, "timed_out": False, "files": {"out/layout.json": (cwd / "out/layout.json").read_bytes()}}

    monkeypatch.setattr(localrun, "run_entry", run_entry)
    assert cli.main(["dacp", "preflight", "--config", str(cfg), "--emit-layout", str(layout)]) == 0
    assert capsys.readouterr().out.strip() == "2 layout entries"
    assert _run_fixture_job_create(cfg, layout) == 0


def test_emit_layout_refuses_a_non_public_model(cli_world, tmp_path, monkeypatch, capsys):
    from hera.dacp import localrun

    cfg, layout = _write_job_inputs(cli_world, tmp_path)
    cfg.write_text(cfg.read_text().replace(cli_world.base_hash, "11" * 32))
    monkeypatch.setattr(localrun, "run_entry", lambda *args, **kwargs: pytest.fail("unlabelled model reached runner"))
    assert cli.main(["dacp", "preflight", "--config", str(cfg), "--emit-layout", str(layout)]) == 3
    assert "LabelRefused" in capsys.readouterr().err


def test_preflight_mode_flags_are_exclusive(cli_world, tmp_path):
    cfg, layout = _write_job_inputs(cli_world, tmp_path)
    assert cli.main(["dacp", "preflight", "--config", str(cfg), "--emit-layout", str(layout), "--worker", "pc-1"]) == 3
    assert cli.main(["dacp", "preflight", "--job", "job-id"]) == 3


def test_job_create_refuses_a_layout_that_does_not_match_the_config(cli_world, tmp_path):
    cfg, layout = _write_job_inputs(cli_world, tmp_path)
    layout.write_text(json.dumps([["l0.q_proj", 4, 2]]))
    assert cli.main(["dacp", "job", "create", "--config", str(cfg), "--layout", str(layout),
                     "--by", "human:test"]) == 3
