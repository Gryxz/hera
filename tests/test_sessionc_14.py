"""Bug 39: a diagnose call billed after the last diagnosis event (the run stopped before the event was
written) is still charged to the attempt it followed, so diagnosis dollars sum to the billed rows."""
import pytest

from hera import report
from test_sessionb_14 import _setup


def test_a_billed_diagnosis_with_no_event_is_still_counted(conn):
    _setup(conn, [(12.5, "diagnose", 0.5), (14.5, "diagnose", 0.02), (20.0, "diagnose", 0.1)])
    recs = report.attempt_records(conn)
    by = {r.attempt_seq: r for r in recs}
    assert by[2].diagnosis_usd == pytest.approx(0.62) and by[2].diagnosis_calls == 3
    assert report.summary(recs)["diagnosis"]["usd"] == pytest.approx(0.62)
