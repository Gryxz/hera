"""Invented one-slot packet and receipt machine. All state is per replay."""
from itertools import product
from random import Random

SEED = 91427
FAULTS = ("control", "owner_only", "instant_receipt", "lose_checkpoint", "no_retry_receipt")
CHANNELS = ("delay", "drop_first")


def cases():
    profiles = list(product(CHANNELS, FAULTS))
    Random(SEED).shuffle(profiles)
    return {f"P{i:02}": profile for i, profile in enumerate(profiles, 1)}


def candidate(channel, fault, events):
    generation = 0
    issued = {"a": 0, "b": -1}
    packet = saved = None
    remaining = None
    first_poll = True
    for event in events:
        reply = None
        if event in ("a", "b"):
            packet = (event, issued[event])
        elif event == "expire":
            generation += 1
            issued["ab"[generation % 2]] = generation
        elif event == "restart":
            packet = None
            if fault == "lose_checkpoint":
                saved = None
        elif event == "write":
            if saved is None and packet is not None:
                owner, token = packet
                if owner == "ab"[generation % 2] and (token == generation or fault == "owner_only"):
                    saved, remaining = packet, 1
            elif packet is not None and packet == saved and remaining is None and fault != "no_retry_receipt":
                remaining = 1
            packet = None
        else:
            reply = False
            if saved is not None and saved[0] == event[-1] and remaining is not None:
                if channel == "drop_first" and first_poll:
                    remaining = None
                elif remaining and fault != "instant_receipt":
                    remaining -= 1
                else:
                    reply, remaining = True, None
                first_poll = False
    return saved, reply


def reference(channel, events):
    epoch = 0
    submission = checkpoint = None
    receipt = "absent"
    drop = channel == "drop_first"
    for event in events:
        answer = None
        if event in ("a", "b"):
            # Most recent generation issued to this worker, including -1 for unissued B.
            token = epoch if event == "ab"[epoch % 2] else epoch - 1
            submission = (event, token)
        elif event == "expire":
            epoch += 1
        elif event == "restart":
            submission = None
        elif event == "write":
            if submission == ("ab"[epoch % 2], epoch) and checkpoint is None:
                checkpoint, receipt = submission, "waiting"
            elif submission is not None and submission == checkpoint and receipt == "absent":
                receipt = "waiting"
            submission = None
        else:
            answer = False
            if checkpoint and event == "ack_" + checkpoint[0] and receipt != "absent":
                if drop:
                    drop, receipt = False, "absent"
                elif receipt == "waiting":
                    receipt = "ready"
                else:
                    answer, receipt = True, "absent"
    return checkpoint, answer
