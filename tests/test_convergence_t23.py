"""T23 permits a zero interval for periodic held-out evaluation."""
from hera.dacp import rounds
from test_dacp_round_commit import finish, head, start
from test_dacp_round_dispatch import certs, world  # noqa: F401


def test_zero_eval_every_commits_without_periodic_heldout_evaluation(world, monkeypatch):
    driver = start(world, monkeypatch, rounds_max=2, eval_every=0)
    assert finish(driver).state is rounds.RoundState.COMMITTED
    assert head(world)[1].heldout_n is None
