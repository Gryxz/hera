"""Open bug found in the teacher-review recording test (work-queue item A4). Invented data only.

The test is marked xfail(strict=True) with an "OPEN BUG TEACHER-1" reason: it fails on the current code and must
start passing once the bug is fixed (then remove the marker).
"""
import pytest

from hera.privacy.gateway import Gateway, SendResult
from test_orchestrator import cached_baseline, rig  # noqa: F401  (pytest fixtures: the baseline cache, the rig)
import test_teacher_review_recording as recording


def _lose_the_first_default_request(monkeypatch) -> list:
    """The first request to the default provider is lost before the mock server answers it. The gateway reports
    what its plain HTTP transport reports for a reset: a transport error that may have arrived. Every later
    request goes out as usual."""
    real, lost = Gateway._post, []

    def post(self, dest, payload, **kw):
        if dest.name == "default" and not lost:
            lost.append(dest.name)
            return SendResult(sent=False, reason="transport error: ConnectionResetError", transport_error=True,
                              may_have_arrived=True)
        return real(self, dest, payload, **kw)
    monkeypatch.setattr(Gateway, "_post", post)
    return lost


# TEACHER-1 ---------------------------------------------------------------------------------------------------
@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="OPEN BUG TEACHER-1: test_a_failing_recorder_changes_nothing_about_the_task compares raw "
                          "model_calls counts, so one lost and resent request in its first run (the documented "
                          "implement:transport_error:estimated row) fails it 7 == 8")
def test_the_failing_recorder_test_holds_when_one_request_is_lost_and_resent(rig, conn, toy, monkeypatch):
    # The provider charges the lost request's estimate and the loop sends that turn once more, as
    # docs/PROVIDERS.md and docs/AGENT.md say; the events and the verdict stay the same. Only the first run
    # then has one model_calls row more than the second.
    lost = _lose_the_first_default_request(monkeypatch)
    recording.test_a_failing_recorder_changes_nothing_about_the_task(rig, conn, toy, monkeypatch)
    if lost != ["default"]:          # not an AssertionError: a trigger that never fired must fail, not xfail
        pytest.fail("no request was lost, so this test proves nothing")
