"""T35 read-only qualification reports from invented measurements."""
import importlib.util
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from hera import paths
from hera.artifacts import store as artifacts
from hera.dacp import records
from hera.experiments import store
from hera.store import db
from test_dacp_cli import certs, cli_world  # noqa: F401
from test_ui_dacp import job  # noqa: F401

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dacp_live.py"
SPEC = importlib.util.spec_from_file_location("dacp_live", SCRIPT)
live = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(live)


def test_report_marks_pass_fail_and_missing_from_recorded_measurements():
    metrics = {"train_wall_ms": 10_000, "verify_wall_ms": 3_500, "scan_share_milli": 2,
               "steps_total": 10, "wire_bytes_total": 201, "idle_ms": 15}
    final = {"action": "promote", "counts": {"gain": 0.05, "p_value": 0.1}}
    evidence = {"single_machine_gap_pp": 5, "wire_budget_per_step": 10,
                "churn_passed": True, "rollback_hash_matches": False}
    rows = live.qualify(metrics, final, evidence)
    assert {name: status for name, (status, _) in rows.items()} == {
        "M2": "PASS", "M3": "PASS", "M4": "PASS", "M5": "NOT RUN", "M6": "FAIL",
        "M7": "FAIL", "M8": "PASS", "M9": "NOT RUN", "M10": "NOT RUN"}


def test_unmeasured_timings_do_not_pass():
    result = live.qualify({"train_wall_ms": 0, "verify_wall_ms": 0, "steps_total": 0}, None, {})
    assert all(status == "NOT RUN" for status, _ in result.values())


def test_missing_wire_measurement_is_not_zero():
    metrics = {"steps_total": 10, "train_wall_ms": 1000, "idle_ms": 0}
    evidence = {"wire_budget_per_step": 10}
    assert live.qualify(metrics, None, evidence)["M7"][0] == "NOT RUN"
    metrics["wire_bytes_total"] = 0
    assert live.qualify(metrics, None, evidence)["M7"][0] == "PASS"


@pytest.mark.parametrize("bad", [-10, 0.5])
def test_invalid_verification_measurement_cannot_be_hidden_in_total(job, capsys, bad):
    with closing(db.connect(paths.db_path())) as conn:
        (experiment,) = conn.execute("SELECT experiment_id FROM dacp_jobs WHERE job_id=?", (job,)).fetchone()
        for name, value in (("train_wall_ms", 100), ("verify_wall_ms", 35), ("verify_wall_ms", bad)):
            store.append(conn, experiment, "metric", {"name": name, "value": value, "step": 1})
    assert live.main(["report", job]) == 2
    assert not capsys.readouterr().out


def test_malformed_final_gate_counts_are_invalid():
    with pytest.raises(ValueError):
        live.qualify({}, {"action": "promote", "counts": None}, {})


def test_invalid_latest_gate_never_falls_back_to_an_older_pass(job, capsys):
    with closing(db.connect(paths.db_path())) as conn:
        (experiment,) = conn.execute("SELECT experiment_id FROM dacp_jobs WHERE job_id=?", (job,)).fetchone()
        gate = {"action": "promote", "counts": {"gain": 0.1, "p_value": 0.05}}
        store.append(conn, experiment, "note", {"final_gate": gate})
        store.append(conn, experiment, "note", {"final_gate": None})
        conn.execute("UPDATE dacp_jobs SET status='finished' WHERE job_id=?", (job,))
        conn.commit()
    assert live.main(["report", job]) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("duplicate", ['"job":"other",', '"head":"other",', '"privacy_passed":false,'])
def test_conflicting_operator_evidence_is_refused(tmp_path, duplicate):
    path = tmp_path / "evidence.json"
    path.write_text('{' + duplicate + '"job":"job","head":"checkpoint","privacy_passed":true}')
    with pytest.raises(ValueError):
        live.read_evidence(path, "job", "checkpoint")


def test_evidence_must_be_bound_to_exact_job_and_head(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_text('{"job":"other","head":"checkpoint","churn_passed":true}')
    with pytest.raises(ValueError, match="another job or checkpoint"):
        live.read_evidence(path, "job", "checkpoint")

    path.write_text('{"job":"job","head":"checkpoint","churn_passed":"false"}')
    with pytest.raises(ValueError, match="churn_passed"):
        live.read_evidence(path, "job", "checkpoint")


def test_report_reads_a_real_job_and_marks_incomplete_evidence(job, capsys):
    assert live.main(["report", job]) == 3
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"Job {job} | checkpoint ")
    assert len(lines) == 11
    assert lines[1].startswith("M2  NOT RUN")
    assert lines[-1] == "scan_share_milli NOT RUN"


def test_positive_train_time_without_verification_timing_does_not_pass():
    result = live.qualify({"train_wall_ms": 1000}, None, {})
    assert result["M8"][0] == "NOT RUN"


def _create_job(cli_world, tmp_path, enforce, rounds_max):
    from test_dacp_cli import _run_fixture_job_create, _write_job_inputs

    config, layout = _write_job_inputs(cli_world, tmp_path)
    config.write_text(config.read_text().replace("enforce = true", f"enforce = {str(enforce).lower()}")
                      .replace("rounds_max = 4", f"rounds_max = {rounds_max}"))
    assert _run_fixture_job_create(config, layout) == 0
    return cli_world.conn.execute("SELECT job_id,manifest_hash FROM dacp_jobs").fetchone()


def test_calibration_rejects_valid_manifest_bytes_with_a_wrong_hash(cli_world, tmp_path, capsys):
    job_id, digest = _create_job(cli_world, tmp_path, False, 10)
    objects = cli_world.objects
    manifest = records.decode(objects.get(digest), kind="dacp/job")
    path = objects.object_path(digest)
    path.chmod(0o600)
    path.write_bytes(records.encode(replace(manifest, rounds_max=11)))
    capsys.readouterr()
    assert live.main(["calibrate", job_id, "--check-only"]) == 2
    assert not capsys.readouterr().out


def test_calibration_stops_reading_an_oversized_manifest(cli_world, tmp_path, capsys, monkeypatch):
    job_id, digest = _create_job(cli_world, tmp_path, False, 10)
    path = cli_world.objects.object_path(digest)
    path.chmod(0o600)
    path.write_bytes(b"x" * artifacts.BLOCK_SIZE)
    read = artifacts._read
    sizes = []

    def measured_read(fd, size):
        data = read(fd, size)
        sizes.append(len(data))
        return data

    monkeypatch.setattr(artifacts, "_read", measured_read)
    capsys.readouterr()
    assert live.main(["calibrate", job_id, "--check-only"]) == 2
    assert not capsys.readouterr().out
    assert sum(sizes) < artifacts.BLOCK_SIZE


@pytest.mark.parametrize(("enforce", "rounds_max", "code", "message"), [
    (True, 10, 2, "requires enforce=false"),
    (False, 9, 2, "requires at least 10 rounds"),
    (False, 10, 0, "Calibration manifest ready"),
])
def test_calibration_check_reads_the_manifest_without_starting_a_job(
        cli_world, tmp_path, capsys, enforce, rounds_max, code, message):
    job_id, digest = _create_job(cli_world, tmp_path, enforce, rounds_max)
    capsys.readouterr()
    assert live.main(["calibrate", job_id, "--check-only"]) == code
    captured = capsys.readouterr()
    assert message in (captured.out if code == 0 else captured.err)
    if code == 0:
        assert digest in captured.out
    assert cli_world.conn.execute("SELECT status FROM dacp_jobs").fetchone()[0] == "created"
    assert cli_world.conn.execute("SELECT COUNT(*) FROM dacp_rounds").fetchone()[0] == 0
