"""A small invented store shared by the UI tests (no network, no real repository content)."""
import json
import sqlite3

from hera import cli, paths
from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.experiments import store as xs
from hera.store import db

URL = "https://pc-1.lan.invented:8443/v1/dhca"
FP = "ab" * 32
COMMIT = "ab" * 20


def build(monkeypatch, *, hostile=None):
    """Initialise HERA_HOME (already set by the hera_home fixture) and fill it. `hostile` is a string used as
    the task id's and worker's display text where the schema allows it."""
    assert cli.main(["init"]) == 0
    c = db.connect(paths.db_path())
    objects = LocalArtifactStore()
    c.execute("INSERT INTO model_calls(at, task_id, purpose, destination, tier, model_id, input_tokens, "
              "output_tokens, usd) VALUES (1.0,'t-1','implement','prov','strong','m-1',10,5,0.0123)")
    task = hostile or "t-1"
    c.execute("INSERT INTO tasks(id, repo_id, objective, status, created_at, updated_at) "
              "VALUES (?, 'r', 'o', 'passed', 1.0, 2.0)", (task,))
    evs = [("routing", {"impl": "prov", "repo_class": "public"}),
           ("attempt_started", {"attempt": 1, "candidate": "c-1", "provider_key": "prov", "kind": "cheap"}),
           ("attempt_ended", {"attempt": 1, "status": "done", "turns": 3, "usd": 0.0123}),
           ("stopped", {"status": "PASSED"})]
    for i, (k, d) in enumerate(evs, 1):
        c.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) VALUES (?,?,?,?,?)",
                  (task, i, 10.0 + i, k, json.dumps(d)))
    c.close()
    assert cli.main(["worker", "add", "pc-1", "--url", URL, "--fingerprint", FP, "--labels", "public"]) == 0
    from hera.dhca.scheduler import record_snapshot
    c = sqlite3.connect(paths.db_path())
    c.execute("PRAGMA foreign_keys=ON")
    h = record_snapshot(c, {"workers": [], "job": {}}, 5.0)
    c.execute("INSERT INTO job_leases (job_id, task_id, worker_id, epoch, attempt_no, state, lease_nonce, "
              "snapshot_hash, granted_at) VALUES ('job-1',?,?,1,1,'OFFERED',?,?,6.0)",
              (task, "pc-1", "c" * 64, h))
    c.commit()
    c.close()
    monkeypatch.setattr(xs, "new_id", lambda: "exp-" + "0" * 31 + "1")
    monkeypatch.setattr(xs.time, "time", lambda: 1_700_000_000.0)
    c = db.connect(paths.db_path())
    cfg = objects.put(b"invented config\n")
    index.record(c, objects, cfg, kind="config", label="public", origin="local:test")
    xs.create(c, kind="group", code_commit=COMMIT, config_hash=cfg)
    c.close()
