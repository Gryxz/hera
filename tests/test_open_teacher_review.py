"""TEACHER-1, a bug in the teacher-review recording test (found by work-queue item A4, fixed by E4). Invented data
only. The tests stay as regression tests: the recording test holds when a request is lost and resent in either of
its runs, and its count still sees every model call.
"""
import pytest

from hera.config import Budget
from hera.ledger import Ledger
from hera.privacy.gateway import Gateway, SendResult
from hera.types import Usage
from test_orchestrator import PRICES, cached_baseline, rig  # noqa: F401  (pytest fixtures: the baseline cache, the rig)
import test_teacher_review_recording as recording


def _lose_the_first_default_request(monkeypatch, sent_by=lambda gateway: True) -> list:
    """The first request to the default provider from a gateway that ``sent_by`` picks (any, by default) is lost
    before the mock server answers it. The gateway reports what its plain HTTP transport reports for a reset: a
    transport error that may have arrived. Every later request goes out as usual."""
    real, lost = Gateway._post, []

    def post(self, dest, payload, **kw):
        if dest.name == "default" and not lost and sent_by(self):
            lost.append(dest.name)
            return SendResult(sent=False, reason="transport error: ConnectionResetError", transport_error=True,
                              may_have_arrived=True)
        return real(self, dest, payload, **kw)
    monkeypatch.setattr(Gateway, "_post", post)
    return lost


def _transport_estimates(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM model_calls WHERE purpose = 'implement:transport_error:estimated'"
                        ).fetchone()[0]


# TEACHER-1 ---------------------------------------------------------------------------------------------------
def test_the_failing_recorder_test_holds_when_one_request_is_lost_and_resent(rig, conn, toy, monkeypatch):
    # The provider charges the lost request's estimate and the loop sends that turn once more, as
    # docs/PROVIDERS.md and docs/AGENT.md say; the events and the verdict stay the same. Only the first run
    # then has one model_calls row more than the second.
    lost = _lose_the_first_default_request(monkeypatch)
    recording.test_a_failing_recorder_changes_nothing_about_the_task(rig, conn, toy, monkeypatch)
    if lost != ["default"]:          # a trigger that never fired proves nothing
        pytest.fail("no request was lost, so this test proves nothing")
    assert _transport_estimates(conn) == 1       # the documented charge is still recorded, only not counted


def test_the_failing_recorder_test_holds_when_the_request_is_lost_in_its_second_run(rig, conn, toy, monkeypatch):
    # The run with the failing recorder has its own connection; the same loss there used to fail the count 8 == 7.
    lost = _lose_the_first_default_request(monkeypatch, sent_by=lambda gateway: gateway.conn is not conn)
    recording.test_a_failing_recorder_changes_nothing_about_the_task(rig, conn, toy, monkeypatch)
    if lost != ["default"]:
        pytest.fail("no request was lost, so this test proves nothing")
    assert _transport_estimates(conn) == 0       # the first run lost nothing


def test_the_recording_count_leaves_out_only_the_charge_for_a_lost_request(conn):
    # A call whose usage was estimated, or whose reply was rejected or unparsed, is still a model call.
    ledger = Ledger(conn, Budget(), PRICES)
    for purpose in ("implement", "implement:estimated", "implement:rejected:refusal:estimated", "implement:unparsed",
                    "diagnose", "implement:transport_error:estimated", "diagnose:transport_error:estimated"):
        ledger.record(tier="default", usage=Usage(input_tokens=1, output_tokens=1), task_id="toy", purpose=purpose)
    assert recording._model_calls(conn) == 5
