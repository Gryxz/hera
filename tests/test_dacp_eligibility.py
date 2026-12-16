"""T19: yield and settings policy (pure)."""
from dataclasses import replace

from hera.dacp.eligibility import Policy, Sample, State, control_for, decide, settings

OK = Sample(on_battery=False, thermal_state="nominal", cpu_load_1m_milli=1000, cores=4, mem_free_mb=8000)


def test_each_pause_condition():
    bad = [
        replace(OK, on_battery=True),
        replace(OK, thermal_state="serious"),
        replace(OK, thermal_state="critical"),
        replace(OK, cpu_load_1m_milli=3601),
        replace(OK, mem_free_mb=1023),
    ]
    for s in bad:
        st = decide(s, State(mode="RUN", eligible_since_ms=5), 100)
        assert st == State(mode="PAUSE", eligible_since_ms=None), s
    # boundaries are not pause conditions
    assert decide(replace(OK, cpu_load_1m_milli=3600, mem_free_mb=1024), State(), 0).mode == "RUN"


def test_unknowns_never_pause():
    s = Sample(None, None, None, 4, None)
    assert decide(s, State(), 0) == State("RUN", None)


def test_fair_throttles():
    assert decide(replace(OK, thermal_state="fair"), State(), 0).mode == "THROTTLE"
    assert [control_for(m) for m in ("RUN", "THROTTLE", "PAUSE")] == ["", "throttle", "yield"]


def test_resume_needs_three_minutes():
    st = State(mode="PAUSE")
    for t in range(0, 180_000, 10_000):
        st = decide(OK, st, t)
        assert st.mode == "PAUSE", t
    assert decide(OK, st, 180_000).mode == "RUN"
    # an ineligible sample restarts the wait
    st = State(mode="PAUSE")
    for t in range(0, 100_000, 10_000):
        st = decide(OK, st, t)
    st = decide(replace(OK, on_battery=True), st, 100_000)
    assert st == State("PAUSE", None)
    for t in range(110_000, 290_000, 10_000):
        st = decide(OK, st, t)
        assert st.mode == "PAUSE", t
    assert decide(OK, st, 290_000).mode == "RUN"


def test_resume_wait_counts_from_the_first_eligible_sample():
    """Architect answers 2026-12-02, section 5: the 180 s wait is anchored at the first eligible sample after a pause,
    not at the pausing sample, which is ineligible by definition. Pause at 0, first eligible sample at 10 s: RUN at
    190 s, not 180 s."""
    st = decide(replace(OK, on_battery=True), State(), 0)                  # the pausing sample
    assert st == State("PAUSE", None)
    for t in range(10_000, 180_000, 10_000):                               # every 10 s sample is eligible
        st = decide(OK, st, t)
        assert st == State("PAUSE", 10_000), t
    st = decide(OK, st, 180_000)
    assert st == State("PAUSE", 10_000)                                    # 180 s after the pause, 170 s eligible
    assert decide(OK, st, 190_000) == State("RUN", None)


def test_resume_into_throttle_when_fair():
    st = State("PAUSE", 0)
    assert decide(replace(OK, thermal_state="fair"), st, 180_000).mode == "THROTTLE"
    assert Policy().resume_after_ms == 180_000


def test_settings_table():
    assert settings(8, 8200, 3000, 500)["micro_batch"] == 8
    assert settings(8, 6000, 3000, 500) == {"micro_batch": 4, "accumulate": 2, "grad_checkpoint": False}
    assert settings(8, 3000, 3000, 500) == {"micro_batch": 1, "accumulate": 8, "grad_checkpoint": True}
    assert settings(6, 100000, 1, 1)["micro_batch"] == 2
