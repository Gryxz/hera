"""T32 tests exercise the CLI and the fake trainer through the sandbox seam."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hera import cli, paths
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import localrun, seeds, tensorfile
from hera.dacp.trainer import core
from hera.dacp.trainer.__main__ import main as trainer_main
from hera.experiments.read import heldout_tasks
from hera.store import db

SEED = bytes.fromhex("ab" * 32)


@pytest.fixture
def dataset(hera_home, tmp_path, capsys, monkeypatch):
    assert cli.main(["init"]) == 0
    capsys.readouterr()
    model = tmp_path / "model"
    model.mkdir()
    (model / "tokenizer.json").write_text("{}")
    assert cli.main(["dacp", "model", "import", str(model), "--by", "human:test"]) == 0
    model_hash = capsys.readouterr().out.strip()
    source, regress = tmp_path / "source.jsonl", tmp_path / "regress.jsonl"
    template, labels = tmp_path / "template.txt", tmp_path / "labels.txt"
    for path, start, count in ((source, 0, 12), (regress, 101, 5)):
        path.write_text("".join(json.dumps({"id": i, "text": f"sample-{i}",
                                            "label": ("Alpha", "Beta")[i % 2]}) + "\n"
                                for i in range(start, start + count)))
    template.write_text("Task {text}")
    labels.write_text("Alpha\nBeta\n")
    inputs = []

    def fake_sandbox(argv, *, cwd, read_only, allow_unsandboxed, env, **kwargs):
        assert not allow_unsandboxed
        assert env["PYTHONSAFEPATH"] == "1"
        assert argv[argv.index("--entry") + 1] == "tokenize"
        assert "--dataset-build" in argv
        model_dir = argv[argv.index("--model-dir") + 1]
        assert model_dir in read_only and Path(model_dir, "tokenizer.json").read_text() == "{}"
        texts = Path(cwd, "texts.jsonl")
        inputs.append((texts, texts.read_bytes()))
        with monkeypatch.context() as patch:
            patch.chdir(cwd)
            exit_code = trainer_main(argv[3:])
        return SimpleNamespace(returncode=exit_code, timed_out=False)

    monkeypatch.setattr(localrun.sandbox, "run", fake_sandbox)
    args = ["dacp", "data", "build", "--source", str(source), "--template", str(template),
            "--labels", str(labels), "--model", model_hash, "--backend", "fake", "--heldout-n", "2",
            "--probe-n", "3", "--canary-n", "2", "--regress-source", str(regress), "--regress-n", "2",
            "--seed", SEED.hex(), "--by", "human:test"]
    return args, labels, inputs


def build(dataset, capsys):
    assert cli.main(dataset[0]) == 0
    result = json.loads(capsys.readouterr().out)
    store = LocalArtifactStore()
    train = tensorfile.decode_tokens(store.get(result["train_set"]))[0]
    evaluation = tensorfile.decode_tokens(store.get(result["eval_sets"]))[0]
    return result, train, evaluation


def test_split_is_deterministic_and_disjoint(dataset, capsys):
    result, train, evaluation = build(dataset, capsys)
    order = seeds.order(SEED, 0, 12)
    expected = {"heldout": order[:2], "probe": order[2:5], "canary": order[5:7],
                "train": order[7:], "regress": [i + 101 for i in seeds.order(SEED, 1, 5)[:2]]}
    assert {k: [r.id for r in rows] for k, rows in (train | evaluation).items()} == {
        k: sorted(ids) for k, ids in expected.items()}
    assert set(train) == {"train"} and result["label_ids"] == [66, 67]
    assert all(ex.label == 0 and ex.tokens[0] == ord("T") + 1 for ex in evaluation["regress"])


def test_canary_labels_are_wrong_by_one(dataset, capsys):
    _, train, evaluation = build(dataset, capsys)
    assert all(ex.label == (ex.id % 2 + 1) % 2 for ex in evaluation["canary"])
    assert all(ex.label == ex.id % 2 for ex in (*train["train"], *evaluation["probe"]))


def test_heldout_list_matches_the_heldout_set_ids(dataset, capsys):
    result, _, evaluation = build(dataset, capsys)
    store = LocalArtifactStore()
    assert heldout_tasks(store, result["heldout_list"]) == {str(ex.id) for ex in evaluation["heldout"]}
    conn = db.connect(paths.db_path())
    try:
        assert {tuple(row) for row in conn.execute("SELECT hash,label FROM artifacts WHERE kind='dataset'")} == {
            (result[key], "public") for key in ("train_set", "eval_sets", "heldout_list")}
    finally:
        conn.close()


def test_duplicate_first_token_is_refused(dataset, capsys):
    args, classes, inputs = dataset
    source = Path(args[args.index("--source") + 1])
    source.write_text(source.read_text().replace('"Beta"', '"Another"'))
    classes.write_text("Alpha\nAnother\n")
    assert cli.main(args) == 3
    assert len(inputs) == 1 and capsys.readouterr().out == ""
    conn = db.connect(paths.db_path())
    try:
        assert conn.execute("SELECT COUNT(*) FROM artifacts WHERE kind='dataset'").fetchone()[0] == 0
    finally:
        conn.close()


def test_same_inputs_same_hashes(dataset, capsys):
    assert build(dataset, capsys)[0] == build(dataset, capsys)[0]


def test_raw_request_is_temporary_and_never_in_artifacts(dataset, capsys):
    build(dataset, capsys)
    inputs = dataset[2]
    assert len(inputs) == 1
    path, raw = inputs[0]
    assert not path.exists()
    store = LocalArtifactStore()
    for artifact in store.objects_dir.glob("*/*"):
        assert b"sample-" not in artifact.read_bytes()
    assert b"sample-" in raw


def test_standard_tokenize_still_requires_job_manifest(tmp_path):
    (tmp_path / "texts.jsonl").write_text(
        '{"id":0,"set":"train","text":"Task","label":0}\n'
        '{"id":0,"set":"labels","text":"Alpha","label":0}\n')
    assert core.run("tokenize", "fake", str(tmp_path), None, None) == core.BAD_INPUT
