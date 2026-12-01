"""Bug hunt on hera.experiments.store. Invented data; everything lives under tmp_path."""
import pytest

from hera.artifacts import LocalArtifactStore, index
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.store import db

COMMIT = "ab" * 20


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "state.sqlite"
    conn = db.connect(path)
    objects = LocalArtifactStore(tmp_path / "artifacts")
    cfg = objects.put(b"invented config\n")
    index.record(conn, objects, cfg, kind="config", label="public", origin="local:test")

    def make():
        return ledger.create(conn, kind="group", code_commit=COMMIT, config_hash=cfg)

    yield path, conn, make
    conn.close()


def test_verify_is_not_fooled_by_a_concurrent_writer(env):
    path, conn, make = env
    make()
    other = db.connect(path)
    cfg = other.execute("SELECT hash FROM artifacts").fetchone()[0]
    fired = []

    def trace(sql):
        # another process commits one honest experiment after verify has read the events
        if sql == "SELECT * FROM experiments" and not fired:
            fired.append(True)
            ledger.create(other, kind="group", code_commit=COMMIT, config_hash=cfg)

    conn.set_trace_callback(trace)
    result = ledger.verify(conn)
    conn.set_trace_callback(None)
    assert fired and ledger.verify(other) == (True, None)
    other.close()
    assert result == (True, None)


@pytest.mark.parametrize("sql", [
    "UPDATE experiment_events SET payload_json = CAST(payload_json AS BLOB)",
    "UPDATE experiments SET created = 9e999",
    "UPDATE experiments SET target = X'00', kind = 'lora', base_model_hash = config_hash, "
    "heldout_hash = config_hash",
], ids=["blob-payload", "inf-created", "blob-target"])
def test_verify_reports_tampering_instead_of_crashing(env, sql):
    _, conn, make = env
    make()
    conn.execute("PRAGMA ignore_check_constraints=ON")
    conn.execute("DROP TRIGGER IF EXISTS experiment_events_no_update")
    conn.execute("DROP TRIGGER IF EXISTS experiments_no_update")
    conn.execute(sql)
    ok, _ = ledger.verify(conn)
    assert ok is False


def test_huge_integer_metric_is_a_ledger_error_or_accepted(env):
    _, conn, make = env
    exp = make()
    try:
        ledger.append(conn, exp, "metric", {"step": 1, "name": "loss", "value": 10 ** 400})
    except LedgerError:
        pass
