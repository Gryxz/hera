from hera.experiments import recovery_critic as rc


def test_oracle_and_frozen_variants():
    witnesses = {
        "B": ("a write a write", "ledger"), "C": ("a restart write", "ledger"),
        "D": ("a expire write", "ledger"), "F": ("a ack_a", "ack"),
        "G": ("a write restart", "ledger"), "H": ("a write ack_b", "ack"),
    }
    for case, (text, invariant) in witnesses.items():
        events = text.split()
        assert rc.diverges(case, events, invariant)
        for control in "AE":
            assert rc.observe(control, events) == rc.reference(events)
        assert rc.diverges(case, rc.minimize(case, events, invariant), invariant)
    assert len(rc.search_slots()) == 2
