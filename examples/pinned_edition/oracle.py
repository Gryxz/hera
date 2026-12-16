"""Private deterministic replay. Only files in public/ are reviewer packets."""

CONTROLS = {"L", "N"}


def observations(events, case=None):
    head = (0, "blank")
    snapshot = pending = None
    cached = False
    for event in events:
        value = None
        if event == "pin" and snapshot is None:
            snapshot = head
            cached = True
        elif event.startswith("publish"):
            editor = event[-1]
            if head[0] == 0 or head[1] == editor:
                head = (1, editor)
                pending = editor
        elif event == "restart":
            pending = None
            cached = False
        elif event == "ack":
            value, pending = pending, None
        elif event == "read":
            value = snapshot
            if case == "M" and snapshot is not None and not cached:
                value = snapshot[0], head[1]
        yield head, value
