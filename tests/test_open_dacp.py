"""Open bugs found in src/hera/dacp/ and the DHCA worker path it uses (OPEN-BUGS.md, "Found while designing
DACP"). Each test is marked xfail(strict=True) until the bug is fixed. Hashes, ids and bytes are invented."""
from __future__ import annotations

import pytest

from hera.artifacts import index
from hera.dacp import aggregate, rounds, tensorfile
from hera.dacp.coordinator import RoundDriver
from hera.privacy.labels import LabelStore
from test_dacp_round_commit import LOCAL, fault, finish, head
from test_dacp_round_dispatch import WORKERS, certs, world  # noqa: F401
from test_dhca_dispatch import NOW

SECOND_JOB_ID = "123e4567-e89b-42d3-a456-426614174001"


def _worker_ancestors(conn, content_hash: str) -> set[str]:
    """Every artifact reachable from `content_hash` through label `derived_from` whose index origin is a worker."""
    store = LabelStore(conn)
    pending, seen, found = [content_hash], set(), set()
    while pending:
        h = pending.pop()
        if h in seen:
            continue
        seen.add(h)
        row = index.get(conn, h)
        if row is not None and row["origin"].startswith("worker:"):
            found.add(h)
        label = store.get(index.label_id(h))
        pending += [p.removeprefix("artifact:") for p in (label.derived_from if label else ())
                    if p.startswith("artifact:")]
    return found


# ---------------------------------------------------------------- DACP-F4

@pytest.mark.xfail(strict=True, reason="OPEN BUG DACP-F4: the evaluation candidate theta + delta of a worker "
                   "delta equal to -theta is the zero state, which put_tensors stores at salt 0 as the shared "
                   "genesis_state; its label gains the worker delta, so every later preflight on the layout is "
                   "refused")
def test_negating_delta_cannot_poison_genesis_lineage(world, monkeypatch, hera_home):
    driver = world.driver()
    assert finish(driver, 1).state is rounds.RoundState.COMMITTED
    _, round_one = head(world)
    theta = tensorfile.decode(world.objects.get(round_one.state))[0]
    with monkeypatch.context() as patch:
        # One worker returns delta = -state, so its evaluation candidate theta + delta is all zeros.
        fault(world, patch, "pc-1", lambda _honest: aggregate.scale(theta, -1))
        second = finish(driver, 2)
    assert second.slots[0].state is rounds.SlotState.REJECTED
    assert second.state is rounds.RoundState.COMMITTED

    for round_no in (3, 4):
        training = driver.run_training(round_no)
        assert [s.state for s in training.slots] == [rounds.SlotState.DELIVERED] * 2
        assert all(s.lease_job_id for s in training.slots)
        assert driver.finish_round(training, LOCAL).state is not rounds.RoundState.ABANDONED
    assert not _worker_ancestors(world.conn, driver.manifest.genesis_state)

    params = world.params(slots=2, steps_h=2, min_steps=1, batch=2, round_deadline_ms=10_000)
    second_job = world.create(job_id=SECOND_JOB_ID, params=params, base_model=world.base_hash,
                              participants=WORKERS[:2])
    other = RoundDriver(world.conn, world.objects, world.gateway, world.dispatcher, second_job,
                        clock_ms=world.clock, wall=lambda: NOW, backend_for=dict.fromkeys(WORKERS[:2], "fake"))
    assert other.preflight("pc-1") is not None
