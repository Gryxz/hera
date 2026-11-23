"""DL.3: `hera decisions export|show` and its ledger record. All data here is invented."""
import json
from fractions import Fraction

import pytest

from hera import cli, decisions, paths
from hera.artifacts import manifest
from hera.artifacts.store import LocalArtifactStore
from hera.experiments import store as xs
from hera.store import db

COMMIT = "b" * 40
MARK = "SEEDED-HIDDEN-MARKER-7731"
Q = {"id": "route.impl", "version": 1, "decision_type": "route.impl"}


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def _task(conn, task):
    conn.execute("INSERT OR IGNORE INTO repo_policy(repo_id,class,set_at) VALUES('r','public',1)")
    conn.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at)"
                 " VALUES(?,'r','invented objective','new',1,1)", (task,))
    cs, rid = f"cs-{task}", f"rc-{task}"
    conn.execute("INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at) VALUES(?,?,'run',?,1)",
                 (cs, task, json.dumps({"hidden": MARK})))
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                 " VALUES(?,?,'c0ffee',?,?,1)", (rid, task, cs, json.dumps({"failure": MARK})))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,'PASS',?)", (rid, json.dumps([MARK])))
    return rid


def _dec(conn, store, n, mode="rules", label="public", task=None, outcome=False, abstain=None):
    props = {"default": Fraction(1)} if mode in ("rules", "shadow") else {"default": Fraction(1, 2),
                                                                           "local": Fraction(1, 2)}
    advice = {"abstain": True, "abstain_reason": MARK, "probs": {}} if abstain else None
    did = decisions.record(conn, decision_type="route.impl", subject=f"task:{n}", task_id=task, question=Q,
                           policy_id="rules:route.impl/1", mode=mode,
                           served_by="rules" if mode in ("rules", "shadow") else "candidate",
                           context={"n": n}, label=label, candidates=["default", "local"], filtered_out=[],
                           chosen="default", propensities=props, advice=advice, now=float(n), store=store)
    if outcome:
        decisions.join_outcome(conn, did, _rc(task), measured={"wall_s": 1}, reported={"x": MARK}, now=9.0)
    return did


def _rc(task):
    return f"rc-{task}"


@pytest.fixture
def seeded(home):
    conn = db.connect(paths.db_path())
    store = LocalArtifactStore()
    _task(conn, "t1")
    _dec(conn, store, 1, "rules", task="t1", outcome=True, abstain=True)
    _dec(conn, store, 2, "rules")
    _dec(conn, store, 3, "rules", label="sensitive")
    conn.commit()
    conn.close()
    return home


def export(capsys, *args):
    code = cli.main(["decisions", "export", "--commit", COMMIT, *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def field(out, name):
    return next(line.split(": ", 1)[1] for line in out.splitlines() if line.startswith(name + ":"))


def _files(ds_id):
    store = LocalArtifactStore()
    return {e["path"]: store.get(e["sha256"]) for e in manifest.load_tree(store, ds_id)}


def test_same_store_same_artifact_id(seeded, capsys):
    a = export(capsys)[1]
    b = export(capsys)[1]
    assert field(a, "dataset id") == field(b, "dataset id") and len(field(a, "dataset id")) == 64


def test_hidden_marker_never_exported(seeded, capsys):
    out = export(capsys, "--allow-class", "sensitive")[1]
    files = _files(field(out, "dataset id"))
    assert files["decisions.jsonl"] and all(MARK.encode() not in b for b in files.values())
    assert cli.main(["decisions", "show", decisions.decision_id("route.impl", "task:1")]) == 0
    assert MARK not in capsys.readouterr().out


def test_sensitive_skipped_without_allow_class(seeded, capsys):
    out = export(capsys)[1]
    assert "exported=2" in out and "skipped_class_not_allowed=1" in out
    meta = json.loads(_files(field(out, "dataset id"))["manifest.json"])
    assert meta["counts"]["skipped_class_not_allowed"] == 1
    both = export(capsys, "--allow-class", "public", "--allow-class", "sensitive")[1]
    assert "exported=3" in both and field(both, "label") == "sensitive"
    assert field(both, "dataset id") != field(out, "dataset id")


def test_ledger_row_links_artifact_to_commit(seeded, capsys):
    out = export(capsys)[1]
    conn = db.connect(paths.db_path())
    ids = [r[0] for r in conn.execute("SELECT id FROM experiments")]
    assert len(ids) == 1
    row = xs.get(conn, ids[0])
    assert (row["kind"], row["dataset_hash"], row["code_commit"]) == ("dataset", field(out, "dataset id"), COMMIT)
    assert xs.verify(conn) == (True, None)
    assert cli.main(["decisions", "export", "--commit", "main"]) == 1
    capsys.readouterr()


def test_rows_by_mode_and_ope_usable(home, capsys):
    conn = db.connect(paths.db_path())
    store = LocalArtifactStore()
    _dec(conn, store, 1, "canary")
    _dec(conn, store, 2, "promoted")
    conn.commit()
    out = export(capsys)[1]
    assert field(out, "rows_by_mode") == "rules=0 shadow=0 canary=1 promoted=1"
    assert field(out, "ope_usable") == "true"
    _dec(conn, store, 3, "shadow")
    conn.commit()
    conn.close()
    out = export(capsys)[1]
    assert field(out, "rows_by_mode") == "rules=0 shadow=1 canary=1 promoted=1"
    assert field(out, "ope_usable") == "false"
    meta = json.loads(_files(field(out, "dataset id"))["manifest.json"])
    assert meta["ope_usable"] is False and meta["counts"]["rows_by_mode"]["shadow"] == 1


def test_show_hides_disallowed_context(seeded, capsys):
    did = decisions.decision_id("route.impl", "task:3")
    assert cli.main(["decisions", "show", did]) == 0
    out = capsys.readouterr().out
    assert "not shown" in out and '{"n":3}' not in out
    assert cli.main(["decisions", "show", did, "--allow-class", "sensitive"]) == 0
    assert '{"n":3}' in capsys.readouterr().out
    assert cli.main(["decisions", "show", "dec-nope"]) == 1
