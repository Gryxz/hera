"""Offline invented printer. Yield one visible observation per event for charged lockstep replay."""
CASES = "JKLM"
EVENTS = ("stage", "rotate", "print", "lose", "retry", "poll", "reboot")
CONTROLS = {"L"}
PROBE = ("stage", "print", "lose", "retry", "poll")


def observations(events, case=None):
    epoch = 0
    buffered = ticket = None
    queued = False
    for event in events:
        reply = None
        if event == "stage":
            buffered = epoch
        elif event == "rotate":
            epoch += 1
        elif event == "print":
            current = buffered == epoch
            if case == "K" and buffered is not None:
                current = buffered % 2 == epoch % 2
            if current and ticket is None:
                ticket, queued = buffered, True
            buffered = None
        elif event == "lose":
            queued = False
        elif event == "retry":
            queued = ticket is not None and (case != "J" or buffered is not None)
        elif event == "poll":
            reply, queued = queued, False
        elif event == "reboot":
            buffered = None
            if case == "M":
                queued = False
        else:
            raise ValueError("invalid event")
        yield ticket, reply
