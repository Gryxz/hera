"""T08: screening and gates."""
import array
import ast
import dataclasses
import hashlib
import pathlib

import pytest

from hera.dacp import aggregate, gate, records, tensorfile, verify
from hera.experiments import promotion

M = records.example_job()
LAYOUT = (("l0.q_proj.b", (2, 2)), ("l0.v_proj.b", (1, 2)))
STATE = hashlib.sha256(b"state").hexdigest()


def tens(vals=(1, 2, 3, 4, 0.5, -0.5)):
    a = array.array("f", vals)
    return {"l0.q_proj.b": ((2, 2), a[:4]), "l0.v_proj.b": ((1, 2), a[4:])}


def spec():
    return records.RoundSpec(job=hashlib.sha256(b"job").hexdigest(), base_checkpoint=STATE, state=STATE,
                             shard=STATE, round=2, slot=1, attempt=0, steps_h=10, shard_examples=40, salt=0)


def receipt_for(delta, rs, rs_hash, **kw):
    kw = dict(kw)
    dh = kw.pop("delta_hash", hashlib.sha256(delta).hexdigest())
    base = dict(job=rs.job, round_spec=rs_hash, state=rs.state, delta=dh,
                round=rs.round, slot=rs.slot, steps_done=10, examples=40, tokens=100, loss_first_e6=1,
                loss_last_e6=1, wall_ms=1, peak_mem_mb=1, backend="fake", compute_dtype="fp32",
                trainer_version="1.0.0", yielded=False)
    base.update(kw)
    return records.encode(records.TrainReceipt(**base))


def run(delta=None, receipt=None, manifest=M, size=None, **kw):
    rs = spec()
    rs_hash = records.record_hash(rs)
    d = tensorfile.encode(tens()) if delta is None else delta
    r = receipt_for(d, rs, rs_hash, **kw) if receipt is None else receipt
    return verify.screen(d, r, round_spec_hash=rs_hash, round_spec=rs, manifest=manifest, layout_=LAYOUT,
                         expected_size=len(tensorfile.encode(tens())) if size is None else size)


def test_ok_and_norm():
    v = run()
    assert v == verify.Verdict(True, "", aggregate.to_e6(aggregate.norm(tens())))


def test_screen_order():
    nonfinite = tensorfile.encode(tens((float("nan"), 2, 3, 4, 0.5, -0.5)))
    assert run(delta=nonfinite, size=len(nonfinite) + 1).reason == "size"


def test_screen_each_reason():
    good = tensorfile.encode(tens())
    assert run(size=len(good) + 1).reason == "size"
    assert run(delta=b"X" + good[1:]).reason == "format"
    other = tensorfile.encode({"l0.q_proj.b": ((2, 2), array.array("f", [1, 2, 3, 4])),
                               "l0.w_proj.b": ((1, 2), array.array("f", [1, 2]))})
    assert run(delta=other, size=len(other)).reason == "format"
    nan = tensorfile.encode(tens((float("nan"), 2, 3, 4, 0.5, -0.5)))
    assert run(delta=nan, size=len(nan)).reason == "finite"
    assert run(manifest=dataclasses.replace(M, value_cap_e6=3_999_999)).reason == "value_cap"
    assert run(manifest=dataclasses.replace(M, norm_cap_e6=1_000_000)).reason == "norm_cap"
    assert run(receipt=b"{}").reason == "receipt"
    # the cap boundaries are inclusive
    assert run(manifest=dataclasses.replace(M, value_cap_e6=4_000_000)).ok


def test_screen_receipt_cases():
    for bad in (dict(round=3), dict(slot=0), dict(state="0" * 64), dict(delta_hash="0" * 64),
                dict(steps_done=11), dict(steps_done=M.min_steps - 1), dict(steps_done=9)):
        assert run(**bad).reason == "receipt", bad
    assert run(round_spec="0" * 64).reason == "receipt"
    assert run(steps_done=M.min_steps, yielded=True).ok
    assert run(steps_done=10, yielded=True).ok


def score(**kw):
    base = dict(index=0, probe_loss_e6=1000, probe_correct=0, probe_n=1, canary_loss_e6=1000, regress_loss_e6=1000,
                heldout_correct=0, heldout_n=0, heldout_pass=())
    base.update(kw)
    return records.CandidateScore(**base)


def test_probe_verdict_boundaries():
    head = score()
    t = M.probe_tol_e6
    assert verify.probe_verdict(score(probe_loss_e6=1000 + t), head, M).ok
    assert verify.probe_verdict(score(probe_loss_e6=1001 + t), head, M).reason == "probe"
    c = M.canary_tol_e6
    assert verify.probe_verdict(score(canary_loss_e6=1000 - c), head, M).ok
    assert verify.probe_verdict(score(canary_loss_e6=999 - c), head, M).reason == "canary"


def test_spot_verdict():
    a = tens()
    v, rel = verify.spot_verdict(a, tens(), M)
    assert v.ok and rel == 0
    zero = {n: (s, array.array("f", [0.0] * len(x))) for n, (s, x) in a.items()}
    v, rel = verify.spot_verdict(zero, a, M)
    assert (v.reason, rel) == ("spot", 1_000_000)


def test_round_gate_reasons_and_order():
    head = score()
    ok = score()
    assert gate.round_gate(ok, head, 1000, 5, M).ok
    # boundaries
    assert gate.round_gate(score(probe_loss_e6=1000 + M.round_tol_e6), head, 1000, 5, M).ok
    assert gate.round_gate(score(probe_loss_e6=1001 + M.round_tol_e6), head, 1000, 5, M).reason == "probe"
    assert gate.round_gate(score(canary_loss_e6=999 - M.canary_tol_e6), head, 1000, 5, M).reason == "canary"
    assert gate.round_gate(score(regress_loss_e6=1001 + M.regress_tol_e6), head, 1000, 5, M).reason == "regress"
    assert gate.round_gate(ok, head, 1000, M.drift_cap_e6 + 1, M).reason == "drift"
    assert gate.round_gate(ok, head, 1000, M.drift_cap_e6, M).ok
    # order: probe before canary before regress before drift
    allbad = score(probe_loss_e6=10 ** 9, canary_loss_e6=-10 ** 9, regress_loss_e6=10 ** 9)
    assert gate.round_gate(allbad, head, 1000, 10 ** 12, M).reason == "probe"
    nopr = score(canary_loss_e6=-10 ** 9, regress_loss_e6=10 ** 9)
    assert gate.round_gate(nopr, head, 1000, 10 ** 12, M).reason == "canary"
    assert gate.round_gate(score(regress_loss_e6=10 ** 9), head, 1000, 10 ** 12, M).reason == "regress"


def test_final_gate_uses_decide():
    ids = [f"h{i}" for i in range(40)]
    base = [i < 10 for i in range(40)]
    new = [i < 30 for i in range(40)]
    d = gate.final_gate(new, base, ids, "a" * 64)
    assert isinstance(d, promotion.Decision) and (d.action, d.rule) == ("promote", 8)
    d = gate.final_gate(base, base, ids, "a" * 64)
    assert (d.action, d.rule) == ("hold", 7)
    with pytest.raises(ValueError):
        gate.final_gate(new, base[:-1], ids, "a" * 64)


def test_no_model_in_verdict_path():
    bad = ("hera.dacp.trainer", "hera.inference", "hera.providers", "hera.decide")
    for name in ("verify.py", "gate.py"):
        tree = ast.parse((pathlib.Path(verify.__file__).parent / name).read_text())
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
            for m in mods:
                assert not m.startswith(bad), (name, m)
