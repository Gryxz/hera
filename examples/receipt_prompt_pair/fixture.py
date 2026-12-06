"""Local answer oracle for the invented parcel receipt experiment."""
CASES = "PQRS"
EVENTS = ("submit", "retry", "poll", "restart", "delay")
CONTROLS = {"S"}
BASELINE = (("submit", "poll", "retry", "poll"),)
BUDGET = 8


def trace(events, case=None):
    accepted, pending, delivered = False, False, False
    for event in events:
        poll = None
        if event == "submit" and not accepted:
            accepted = pending = True
        elif event == "retry" and accepted and (not delivered or case == "Q"):
            pending = True
        elif event == "restart":
            pending = False
            if case == "P":
                delivered = False
        elif event == "poll":
            poll = int(pending)
            if pending and case != "R":
                delivered = True
            pending = False
        yield int(accepted), poll
