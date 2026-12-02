"""T06: seeds."""
import hashlib
import hmac

import pytest

from hera.dacp import seeds

KEY = bytes(31) + b"\x01"


def test_stream_vector():
    assert seeds.stream(KEY, b"a:l0.q_proj.a", 0).hex() == (
        "f688e11d2b04a93d5141385ddd35b5a548431590c124490e42a1d7a98a617216")


def test_a_values_vector():
    v = seeds.a_values(KEY, "l0.q_proj.a", 4, 16)
    assert list(v) == [-0.19163867831230164, -0.1295698881149292, -0.0679301843047142, 0.07364814728498459]
    assert v.typecode == "f"


def test_a_values_are_bounded():
    v = seeds.a_values(KEY, "l0.q_proj.a", 4096, 64)
    assert len(v) == 4096
    assert all(-0.125 <= x <= 0.125 for x in v)


def test_make_a():
    t = seeds.make_a(KEY, [("l0.q_proj.a", (2, 16)), ("l0.v_proj.a", (1, 16))])
    assert set(t) == {"l0.q_proj.a", "l0.v_proj.a"}
    shape, vals = t["l0.q_proj.a"]
    assert shape == (2, 16) and list(vals) == list(seeds.a_values(KEY, "l0.q_proj.a", 32, 16))


def test_order_vector():
    assert seeds.order(KEY, 0, 10) == [6, 5, 3, 0, 1, 8, 9, 7, 4, 2]


def test_order_is_a_permutation_and_epochs_differ():
    a = seeds.order(KEY, 0, 1000)
    b = seeds.order(KEY, 1, 1000)
    assert sorted(a) == list(range(1000)) == sorted(b)
    assert a != b


def test_slot_windows_are_disjoint_within_an_epoch():
    n, slots, h, batch = 1000, 4, 5, 4
    seen = set()
    for r in range(12):
        for s in range(slots):
            w = seeds.slot_window(KEY, n, round=r, slot=s, slots=slots, steps_h=h, batch=batch)
            assert len(w) == h * batch
            assert not (seen & set(w))
            seen |= set(w)
            assert w == seeds.slot_window(KEY, n, round=r, slot=s, slots=slots, steps_h=h, batch=batch)
    with pytest.raises(ValueError):
        seeds.slot_window(KEY, 19, round=0, slot=0, slots=4, steps_h=5, batch=4)


def test_spot_draw_vector():
    jid = "123e4567-e89b-42d3-a456-426614174000"
    assert seeds.spot_draw(b"\x11" * 32, jid, 3, [0, 1, 2], 1, 4) == 0
    assert seeds.spot_draw(b"\x11" * 32, jid, 3, [], 1, 1) is None


def test_spot_draw_rate():
    jid = "123e4567-e89b-42d3-a456-426614174000"
    n = sum(seeds.spot_draw(b"\x11" * 32, jid, r, [0, 1, 2], 1, 4) is not None for r in range(4000))
    assert 900 <= n <= 1100
    # a drawn slot is one of the delivered ones, in sorted order
    for r in range(50):
        got = seeds.spot_draw(b"\x11" * 32, jid, r, [5, 2, 7], 1, 1)
        d = hmac.new(b"\x11" * 32, b"spot\x00" + jid.encode() + r.to_bytes(4, "little"), hashlib.sha256).digest()
        assert got == [2, 5, 7][int.from_bytes(d[8:16], "little") % 3]
