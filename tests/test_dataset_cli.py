"""W3b.2: `hera dataset build/show` and its ledger record. All data here is invented."""
import json

import pytest

from hera import cli, paths
from hera import dataset
from hera.artifacts.store import LocalArtifactStore
from hera.experiments import store as xs
from hera.privacy.policy import record_repo_class
from hera.store import db
from hera.types import RepoClass

COMMIT = "a" * 40


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def _attempt(conn, task, repo, cls):
    conn.execute("INSERT OR IGNORE INTO repo_policy(repo_id,class,set_at) VALUES(?,?,1)", (repo, cls))
    conn.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at)"
                 " VALUES(?,?,'invented objective','new',1,1)", (task, repo))
    aid = f"{task}-a1"
    conn.execute("INSERT INTO attempts(id,task_id,seq,status,tier,provider,model_id) VALUES(?,?,1,'submitted',"
                 "'default','prov-x','model-x')", (aid, task))
    conn.execute("INSERT INTO turns(attempt_id,seq,request_sha256,reply_json) VALUES(?,1,'s1',?)",
                 (aid, json.dumps({"text": "done", "calls": []})))
    cs, rid = f"cs-{aid}", f"rc-{aid}"
    conn.execute("INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at) VALUES(?,?,'run','{}',1)",
                 (cs, task))
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                 " VALUES(?,?,'c0ffee',?,?,1)", (rid, task, cs, json.dumps({"evidence": {"in_process_only": [], "mechanism": "sandbox-exec"}})))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,'PASS','[]')", (rid,))
    conn.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES(?,1,1,'verified',?)",
                 (task, json.dumps({"attempt": 1, "receipt_id": rid, "verdict": "PASS"})))


@pytest.fixture
def seeded(home):
    _write_policy(home, **{"repo-pub": "public", "repo-pers": "personal"})
    conn = db.connect(paths.db_path())
    for i in range(6):
        _attempt(conn, f"t-pub-{i}", "repo-pub", "public")
    _attempt(conn, "t-pers", "repo-pers", "personal")
    conn.commit()
    conn.close()
    return home


def _write_policy(home, **classes):
    (home / "policy" / "policy.toml").write_text("".join(
        f'[[repo]]\nid = "{repo}"\npath = {json.dumps(str(home / repo))}\nclass = "{cls}"\n'
        for repo, cls in classes.items()), encoding="utf-8")


def build(capsys, *args):
    code = cli.main(["dataset", "build", "--commit", COMMIT, *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def field(out, name):
    return next(line.split(": ", 1)[1] for line in out.splitlines() if line.startswith(name + ":"))


def ledger():
    conn = db.connect(paths.db_path())
    rows = conn.execute("SELECT id FROM experiments ORDER BY created, id").fetchall()
    return conn, [r[0] for r in rows]


def test_build_prints_and_records_one_ledger_entry(seeded, capsys):
    code, out, _ = build(capsys, "--heldout-fraction", "0.5")
    assert code == 0
    ds_id, held = field(out, "dataset id"), field(out, "heldout_hash")
    assert len(ds_id) == 64 and len(held) == 64 and "exported=6" in out
    conn, ids = ledger()
    assert len(ids) == 1
    row = xs.get(conn, ids[0])
    assert (row["kind"], row["dataset_hash"], row["heldout_hash"], row["code_commit"]) == (
        "dataset", ds_id, held, COMMIT)
    cfg = json.loads(LocalArtifactStore().get(row["config_hash"]))
    assert cfg["allow_classes"] == ["public"] and cfg["heldout_fraction"] == 0.5
    assert {l["name"] for l in xs.links(conn, ids[0], "output")} == {"train-split", "heldout", "heldout-tasks"}
    assert [e["type"] for e in xs.events(conn, ids[0])] == ["created", "linked", "linked", "linked", "finished"]
    assert xs.verify(conn) == (True, None)


def test_second_build_same_id_new_record(seeded, capsys):
    a = build(capsys)[1]
    b = build(capsys)[1]
    assert field(a, "dataset id") == field(b, "dataset id")
    conn, ids = ledger()
    assert len(ids) == 2
    assert {xs.get(conn, i)["dataset_hash"] for i in ids} == {field(a, "dataset id")}
    assert all(len(xs.events(conn, i)) == 5 for i in ids)


def test_non_public_only_with_allow_class(seeded, capsys):
    plain = build(capsys)[1]
    assert "exported=6" in plain and "class_not_allowed=1" in plain
    both = build(capsys, "--allow-class", "public", "--allow-class", "personal")[1]
    assert "exported=7" in both and field(both, "label") == "personal"
    assert field(both, "dataset id") != field(plain, "dataset id")


def test_build_uses_stricter_of_recorded_and_current_class(seeded, capsys):
    _write_policy(seeded, **{"repo-pub": "proprietary", "repo-pers": "public"})

    code, out, _ = build(capsys)
    assert code == 0 and "exported=0" in out
    code, out, _ = build(capsys, "--allow-class", "personal", "--allow-class", "proprietary")
    assert code == 0 and "exported=7" in out and field(out, "label") == "proprietary"


def test_build_defaults_to_sensitive_for_repo_missing_from_current_policy(seeded, capsys):
    _write_policy(seeded, **{"repo-pers": "personal"})

    code, out, _ = build(capsys, "--allow-class", "public", "--allow-class", "personal")
    assert code == 0 and "exported=1" in out


def test_build_rejects_invalid_policy_without_recording_export(seeded, capsys):
    (seeded / "policy" / "policy.toml").write_text("[[repo]\n", encoding="utf-8")

    code, _, err = build(capsys)
    assert code == 2 and "policy" in err
    conn, ids = ledger()
    conn.close()
    assert ids == []


def test_build_keeps_legacy_attempt_unlabelled_after_repo_is_classified(home, capsys):
    _write_policy(home, **{"repo-pub": "public"})
    conn = db.connect(paths.db_path())
    try:
        _attempt(conn, "legacy", "repo-pub", "public")
        conn.execute("DELETE FROM repo_policy WHERE repo_id='repo-pub'")
        record_repo_class(conn, "repo-pub", RepoClass.PUBLIC)
        _attempt(conn, "new", "repo-pub", "public")
        conn.execute("UPDATE attempts SET started_at=1e12 WHERE task_id='new'")
    finally:
        conn.close()

    code, out, _ = build(capsys)
    assert code == 0 and "exported=1" in out and "unlabelled=1" in out


def test_build_does_not_label_a_legacy_orchestrated_attempt_from_the_clock(seeded, capsys):
    conn = db.connect(paths.db_path())
    conn.execute("INSERT INTO task_events VALUES('t-pub-0', 2, 2, 'attempt_started', ?)", ('{"attempt":1}',))
    conn.close()

    code, out, _ = build(capsys)
    assert code == 0 and "exported=5" in out and "unlabelled=1" in out


def test_build_uses_one_classification_snapshot(seeded, capsys, monkeypatch):
    reader = dataset._repo_class
    updated = False

    def read_and_tighten(conn, task_id, attempt_id, policy):
        nonlocal updated
        result = reader(conn, task_id, attempt_id, policy)
        if task_id == "t-pub-0" and not updated:
            writer = db.connect(paths.db_path())
            try:
                record_repo_class(writer, "repo-pub", RepoClass.PROPRIETARY)
                updated = True
            finally:
                writer.close()
        return result

    monkeypatch.setattr(dataset, "_repo_class", read_and_tighten)
    code, out, _ = build(capsys)
    assert code == 0 and updated and "exported=6" in out
    code, out, _ = build(capsys)
    assert code == 0 and "exported=0" in out


def test_show_prints_counts_and_filters(seeded, capsys):
    out = build(capsys, "--heldout-fraction", "0.5")[1]
    ds_id = field(out, "dataset id")
    assert cli.main(["dataset", "show", ds_id]) == 0
    shown = capsys.readouterr().out
    assert "exported=6" in shown and "heldout_fraction=0.5" in shown and "allow_classes=public" in shown
    assert f"code commit: {COMMIT}" in shown and "ledger builds: 1" in shown
    assert field(shown, "heldout_hash") == field(out, "heldout_hash")


def test_show_unknown_id_and_bad_inputs(seeded, capsys):
    assert cli.main(["dataset", "show", "0" * 64]) == 1
    assert "no such dataset" in capsys.readouterr().err
    assert build(capsys, "--heldout-fraction", "2")[0] == 1
    assert cli.main(["dataset", "build", "--commit", "main"]) == 1
    capsys.readouterr()
    assert ledger()[1] == []
