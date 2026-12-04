"""T21 checks carried forward from the loop review."""
import pytest

from hera.experiments.store import LedgerError
from test_dacp_job_create import A_LAYOUT, B_LAYOUT, world  # noqa: F401


@pytest.mark.parametrize(("field", "layout"), [("a_layout", A_LAYOUT), ("b_layout", B_LAYOUT)])
def test_create_job_refuses_duplicate_tensor_names(world, field, layout):
    with pytest.raises(ValueError, match="duplicate tensor name"):
        world.create(**{field: (*layout, layout[0])})
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_create_job_refuses_a_state_name_the_trainer_cannot_read(world):
    with pytest.raises(ValueError, match="must end in .b"):
        world.create(b_layout=(("l0.q_proj.weight", (4, 2)),))


def test_create_job_rolls_back_checkpoint_if_experiment_is_refused(world):
    artifacts = world.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
    with pytest.raises(LedgerError, match="code_commit"):
        world.create(code_commit="invalid")
    for table in ("dacp_jobs", "dacp_checkpoints", "experiments", "artifact_pins"):
        assert world.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == artifacts
