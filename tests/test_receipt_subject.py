"""receipts.subject_hash: the oracle binds a receipt to the artifact it judged (docs/EXPERIMENTS.md
section 3, receipt-to-subject binding). The subject is part of the hashed receipt content, so it is
covered by the receipt id; without a subject the receipt is exactly what it was before. Invented data."""
import dataclasses
import hashlib
import json
import sqlite3

import pytest

from hera.artifacts import LocalArtifactStore, index
from hera.experiments import records
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.oracle.adapters.pytest_adapter import PytestAdapter
from hera.oracle.checkstore import freeze
from hera.oracle.verify import load_receipt, run_baseline, verify
from hera.types import Verdict as V
from toyrepo import CANDIDATES, CHECK_FILES, CHECKS, REQUIREMENTS

AD = PytestAdapter()
_BASELINE = []
COMMIT = "ef" * 20


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


@pytest.fixture
def cs(conn, hera_home):
    return freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))


def run(conn, toy, cs, commit, **kw):
    if not _BASELINE:
        _BASELINE.append(run_baseline(toy.repo, AD, allow_unsandboxed=True))
    return verify(conn, toy.repo, cs, commit, allow_unsandboxed=True, baseline=_BASELINE[0], **kw)


def stored(conn, rid):
    row = conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    return row, json.loads(row["receipt_json"])


def hashed_content(doc):
    return {k: v for k, v in doc.items() if k != "timing"}


def test_without_a_subject_the_receipt_is_unchanged(conn, toy, cs):
    out = run(conn, toy, cs, toy.candidate(CANDIDATES["correct"]))
    row, doc = stored(conn, out.receipt_id)
    assert row["subject_hash"] is None
    assert set(doc) == {"receipt", "evidence", "timing"}
    # the id is the pre-v9 formula: the hash of exactly {"receipt", "evidence"}
    legacy = {"receipt": doc["receipt"], "evidence": doc["evidence"]}
    assert out.receipt_id == hashlib.sha256(_canon(legacy)).hexdigest()


def test_subject_is_written_and_covered_by_the_receipt_id(conn, toy, cs):
    subject = "5a" * 32
    out = run(conn, toy, cs, toy.candidate(CANDIDATES["correct"]), subject_hash=subject)
    row, doc = stored(conn, out.receipt_id)
    assert row["subject_hash"] == subject and doc["subject_hash"] == subject
    assert out.receipt_id == hashlib.sha256(_canon(hashed_content(doc))).hexdigest()
    swapped = {**hashed_content(doc), "subject_hash": "6b" * 32}
    assert hashlib.sha256(_canon(swapped)).hexdigest() != out.receipt_id
    with pytest.raises(sqlite3.IntegrityError, match="set on insert only"):
        conn.execute("UPDATE receipts SET subject_hash=? WHERE id=?", ("6b" * 32, out.receipt_id))
    assert load_receipt(conn, out.receipt_id) == out.receipt


@pytest.mark.parametrize("name", ["correct", "hardcoded"])
def test_the_verdict_is_byte_for_byte_unchanged_by_a_subject(conn, toy, cs, name):
    commit = toy.candidate(CANDIDATES[name])
    plain = run(conn, toy, cs, commit)
    bound = run(conn, toy, cs, commit, subject_hash="5a" * 32)
    other = run(conn, toy, cs, commit, subject_hash="6b" * 32)
    assert len({plain.receipt_id, bound.receipt_id, other.receipt_id}) == 3
    strip = {"receipt_id"}
    for out in (bound, other):
        assert {k: v for k, v in dataclasses.asdict(out).items() if k not in strip} == \
            {k: v for k, v in dataclasses.asdict(plain).items() if k not in strip}
    rows = conn.execute("SELECT receipt_id, verdict, reasons_json FROM verdicts").fetchall()
    assert len(rows) == 3 and len({(r["verdict"], r["reasons_json"]) for r in rows}) == 1
    _, p = stored(conn, plain.receipt_id)
    _, b = stored(conn, bound.receipt_id)
    assert _canon(p["receipt"]) == _canon(b["receipt"]) and _canon(p["evidence"]) == _canon(b["evidence"])
    if name == "correct":
        assert plain.verdict is V.PASS
    else:
        assert plain.verdict is not V.PASS


@pytest.mark.parametrize("bad", ["", "ABC", "5A" * 32, "5a" * 31, 7])
def test_a_malformed_subject_is_refused_before_anything_runs(conn, toy, cs, bad):
    commit = toy.candidate(CANDIDATES["correct"])
    with pytest.raises(ValueError, match="subject_hash"):
        run(conn, toy, cs, commit, subject_hash=bad)
    assert conn.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0


def test_an_evaluation_cites_only_a_receipt_for_its_artifact(conn, toy, cs, tmp_path):
    objects = LocalArtifactStore(tmp_path / "artifacts")

    def art(kind, data):
        h = objects.put(data)
        index.record(conn, objects, h, kind=kind, label="public", origin="local:test")
        return h
    heldout = art("dataset", b'{"format":"hera-heldout/1","tasks":["toy"]}')
    adapter, other = art("weights", b"invented adapter a\n"), art("weights", b"invented adapter b\n")
    e = ledger.create(conn, kind="lora", target="adapter:toy", code_commit=COMMIT,
                      config_hash=art("config", b"invented config\n"),
                      base_model_hash=art("weights", b"invented base\n"), heldout_hash=heldout)
    ledger.link(conn, e, "output", "adapter", adapter)
    ledger.link(conn, e, "output", "adapter", other)
    commit = toy.candidate(CANDIDATES["correct"])
    plain = run(conn, toy, cs, commit)
    for_other = run(conn, toy, cs, commit, subject_hash=other)
    bound = run(conn, toy, cs, commit, subject_hash=adapter)

    def cite(rid):
        return records.add_evaluation(conn, e, subject_hash=adapter, purpose="heldout", task_id="toy",
                                      receipt_id=rid, objects=objects)
    with pytest.raises(LedgerError, match="not bound"):
        cite(plain.receipt_id)
    with pytest.raises(LedgerError, match="different artifact"):
        cite(for_other.receipt_id)
    row = cite(bound.receipt_id)
    assert (row["receipt_id"], row["subject_hash"]) == (bound.receipt_id, adapter)
    assert [(r["receipt_id"], r["verdict"]) for r in records.newest_per_task(conn, e)] == [
        (bound.receipt_id, "PASS")]
    assert ledger.verify(conn) == (True, None)
