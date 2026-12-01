"""Hunt 9: read.usable must bind the held-out PASS to the output it is asked about."""
import json

from hera.artifacts import LocalArtifactStore, index
from hera.experiments import read, records
from hera.experiments import store as ledger
from hera.store import db

COMMIT = "cd" * 20


def test_usable_requires_the_evaluated_output_not_a_sibling_output(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    objects = LocalArtifactStore(tmp_path / "artifacts")

    def art(kind, data):
        h = objects.put(data)
        index.record(conn, objects, h, kind=kind, label="public", origin="local:test")
        return h

    heldout = art("dataset", json.dumps({"format": "hera-heldout/1", "tasks": ["t1"]}).encode())
    cfg, base, ds = art("config", b"c"), art("weights", b"b"), art("dataset", b"d")
    good, planted = art("weights", b"good adapter"), art("weights", b"never evaluated")
    e = ledger.create(conn, kind="baseline", target="adapter:toy", code_commit=COMMIT, config_hash=cfg,
                      base_model_hash=base, dataset_hash=ds, heldout_hash=heldout)
    ledger.link(conn, e, "output", "adapter", good)
    ledger.link(conn, e, "output", "extra", planted)
    ledger.append(conn, e, "started")
    ledger.append(conn, e, "finished")
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                 "subject_hash) VALUES('r1','t1','c0ffee','cs','{}',1000.0,?)", (good,))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES('r1','PASS','[]')")
    records.add_evaluation(conn, e, subject_hash=good, purpose="heldout", task_id="t1", receipt_id="r1",
                           objects=objects)
    records.add_decision(conn, "promote", experiment_id=e, actor="human:alex", override=True, objects=objects)
    assert read.usable(conn, good, "routing", e) is True
    assert read.usable(conn, planted, "routing", e) is False      # never judged by any receipt
    conn.close()
