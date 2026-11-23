"""W2.4: `hera exp list/show/lineage/promote/rollback` (docs/EXPERIMENTS.md section 9). Invented data."""
import json

import pytest

from hera import cli, paths
from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.experiments import records
from hera.experiments import store as xs
from hera.store import db

COMMIT = "ab" * 20
TASKS = [f"h{i:02d}" for i in range(20)]
INC = "P" * 10 + "F" * 10


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


class World:
    def __init__(self):
        self.c = db.connect(paths.db_path())
        self.objects = LocalArtifactStore()
        self.n = 0
        self.config = self.art("config", "lr=0.3")
        self.base = self.art("weights", "toy base")
        self.data = self.art("dataset", "train rows")
        self.heldout = self.art("dataset", json.dumps({"format": "hera-heldout/1", "tasks": TASKS},
                                                      sort_keys=True, separators=(",", ":")).encode())

    def art(self, kind, data):
        data = data if isinstance(data, bytes) else f"invented {kind}: {data}\n".encode()
        h = self.objects.put(data)
        index.record(self.c, self.objects, h, kind=kind, label="public", origin="local:test")
        return h

    def exp(self, name, kind="lora", parent=None):
        e = xs.create(self.c, kind=kind, target="adapter:toy", code_commit=COMMIT, config_hash=self.config,
                      base_model_hash=self.base, dataset_hash=self.data, heldout_hash=self.heldout, parent=parent)
        a = self.art("weights", f"adapter {name}")
        xs.link(self.c, e, "output", "adapter", a)
        xs.append(self.c, e, "started")
        xs.append(self.c, e, "finished")
        return e, a

    def grade(self, e, adapter, verdicts, purpose="heldout"):
        names = {"P": "PASS", "F": "FAIL"}
        for task, v in zip(TASKS, verdicts):
            self.n += 1
            rid = f"r-{self.n:04d}"
            self.c.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                           "subject_hash) VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", float(self.n), adapter))
            self.c.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, names[v], "[]"))
            records.add_evaluation(self.c, e, subject_hash=adapter, purpose=purpose, task_id=task, receipt_id=rid,
                                   objects=self.objects)


@pytest.fixture
def w(home):
    world = World()
    yield world
    world.c.close()


def run(capsys, *args):
    code = cli.main(["exp", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def seed(w):
    """A promoted baseline and one held candidate (3 gains: p 0.125, so decide holds it)."""
    b, ba = w.exp("base", kind="baseline")
    w.grade(b, ba, INC)
    records.add_decision(w.c, "promote", actor="human:alex", experiment_id=b, override=True, objects=w.objects)
    e, ea = w.exp("cand", parent=b)
    w.grade(e, ea, "P" * 13 + "F" * 7)
    return b, ba, e, ea


def test_lineage_reaches_base_model_dataset_config_and_commit(w, capsys):
    b, ba, e, ea = seed(w)
    code, out, _ = run(capsys, "lineage", ea)
    assert code == 0
    for needle in (e, w.base, w.data, w.config, COMMIT, w.heldout):
        assert needle in out
    assert "(root)" in out and b in out                       # the parent chain is followed
    code, out, _ = run(capsys, "lineage", e, "--json")
    tree = json.loads(out)["experiments"][0]
    roles = {i["role"] for i in tree["inputs"]}
    assert {"base_model", "dataset", "config"} <= roles and tree["code_commit"] == COMMIT
    assert tree["parent_node"]["experiment"] == b
    assert run(capsys, "lineage", "exp-nothing")[0] == 1


def test_show_prints_chain_status_and_head(w, capsys):
    b, _, e, _ = seed(w)
    xs.append(w.c, e, "metric", {"step": 1, "name": "loss", "value": 2.0})
    xs.append(w.c, e, "metric", {"step": 2, "name": "loss", "value": 1.0})
    code, out, _ = run(capsys, "show", e)
    assert code == 0
    assert "chain: ok" in out and f"chain head: {xs.head(w.c)}" in out
    assert "loss: first=2.0 last=1.0" in out and "verdict=PASS" in out and "status: finished" in out
    assert run(capsys, "show", "exp-nothing")[0] == 1


def test_list_marks_incumbents_and_shows_history(w, capsys):
    b, _, e, _ = seed(w)
    code, out, _ = run(capsys, "list")
    lines = {ln.lstrip("* ").split()[0]: ln for ln in out.splitlines()}
    assert code == 0 and lines[b].startswith("*") and not lines[e].startswith("*")
    assert "finished" in lines[e]
    assert run(capsys, "list", "--kind", "baseline")[1].count("exp-") == 1
    code, out, _ = run(capsys, "promote", e, "--by", "human:alex", "--override")
    assert code == 0
    code, out, _ = run(capsys, "list", "--target", "adapter:toy")
    rows = [ln for ln in out.splitlines() if ln.lstrip("* ").startswith("#")]
    assert len(rows) == 2
    assert rows[0].lstrip("* ").split()[2] == b and rows[1].lstrip("* ").split()[2] == e and rows[1].startswith("*")


def test_promote_needs_a_human_by(w, capsys):
    _, _, e, _ = seed(w)
    before = len(records.decisions(w.c))
    for by in ([], ["--by", "rule:promote-v1"], ["--by", "alex"]):
        code, _, err = run(capsys, "promote", e, *by)
        assert code == 3 and "human:" in err
    assert len(records.decisions(w.c)) == before


def test_held_candidate_needs_override_and_reasons_are_printed(w, capsys):
    b, _, e, _ = seed(w)
    code, out, err = run(capsys, "promote", e, "--by", "human:alex")
    assert code == 3 and "hold" in err and "override" in err and "sign test" in err
    assert records.incumbent(w.c, "adapter:toy") == b


def test_promote_then_rollback_changes_incumbent_and_back(w, capsys):
    b, _, e, _ = seed(w)
    code, out, _ = run(capsys, "promote", e, "--by", "human:alex", "--override", "--note", "invented")
    assert code == 0 and "decide: hold" in out and "thresholds:" in out
    assert records.incumbent(w.c, "adapter:toy") == e
    code, out, _ = run(capsys, "rollback", "adapter:toy", "--by", "human:alex")
    assert code == 0 and records.incumbent(w.c, "adapter:toy") == b
    code, _, _ = run(capsys, "rollback", "adapter:toy", "--to", e, "--by", "human:alex")
    assert code == 0 and records.incumbent(w.c, "adapter:toy") == e
    assert xs.verify(w.c) == (True, None)


def test_rollback_refusals_record_nothing(w, capsys):
    b, _, e, _ = seed(w)
    before = len(records.decisions(w.c))
    for args in (["adapter:toy", "--by", "human:alex"],               # no previous incumbent
                 ["adapter:toy", "--by", "rule:rollback-v1"],
                 ["adapter:toy", "--to", e, "--by", "human:alex"],     # e was never promoted
                 ["adapter:none", "--by", "human:alex"]):
        assert run(capsys, "rollback", *args)[0] == 3
    assert len(records.decisions(w.c)) == before


def test_not_initialised(hera_home, capsys):
    assert run(capsys, "list")[0] == 1
