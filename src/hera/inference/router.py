"""Pure adapter router (docs/INFERENCE.md section 7, unit INF.1).

No I/O, clock or randomness; no ``privacy/``, ``oracle/`` or network import. ``permitted`` is computed by
the caller from the privacy gate *before* routing. Same spec, same snapshot (in any order) and same
``permitted`` give the same ``Route``.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import AbstractSet, Mapping, Sequence

from . import WORKLOADS, InferenceRefused, JobSpec, encode_job_spec

PREFERENCE: Mapping[str, tuple[str, ...]] = {
    "command": ("command",),
    "chat": ("openai",),
    "embed": ("openai", "llamacpp"),
    "score": ("llamacpp",),
}
_AT_LEAST = {"gpu_count": "gpu_count", "min_mem_bytes": "mem_bytes"}
_EQUAL = {"adapter": "adapter", "runtime": "runtime", "accel": "accel"}


@dataclass(frozen=True)
class Route:
    adapter: str
    destination: str
    snapshot_hash: str


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False, default=_plain).encode("utf-8")


def _plain(value):
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (tuple, frozenset, set)):
        return sorted(value) if isinstance(value, (frozenset, set)) else list(value)
    raise TypeError(f"{type(value).__name__} is not allowed in a capability snapshot")


def _key(entry: Mapping) -> tuple[str, str, bytes]:
    return (str(entry.get("adapter")), str(entry.get("destination")), _canonical(entry))


def snapshot_hash(snapshot: Sequence[Mapping]) -> str:
    """SHA-256 of the snapshot's canonical JSON after sorting by ``(adapter, destination)``."""
    ordered = sorted((dict(e) for e in snapshot), key=_key)
    return hashlib.sha256(_canonical(ordered)).hexdigest()


def _str_list(value) -> tuple:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _meets(entry: Mapping, requires: Mapping) -> bool:
    for key, want in requires.items():
        if key in _EQUAL:
            have = entry.get(_EQUAL[key])
            if have is None or have != want:
                return False
        elif key in _AT_LEAST:
            have = entry.get(_AT_LEAST[key])
            if not _is_int(have) or have < want:
                return False
        else:                               # a key this router does not know: not met (default-deny)
            return False
    return True


def route(spec: JobSpec, snapshot: Sequence[Mapping], permitted: AbstractSet[str]) -> Route:
    """Pick one ``(adapter, destination)`` from ``snapshot`` or raise ``InferenceRefused``.

    Each step keeps a subset; the step that leaves nothing names the refusal."""
    workload = spec.workload if isinstance(spec, JobSpec) else None
    if workload not in WORKLOADS:                                                   # 1
        raise InferenceRefused("unknown_workload", "workload is not one of " + "|".join(WORKLOADS))
    encode_job_spec(spec)                   # a malformed spec is refused as bad_spec, before routing
    if workload not in PREFERENCE:          # `train`: placed by hera.dacp on a pinned worker, never routed here,
        raise InferenceRefused("no_adapter", f"{workload} is not routed")    # whatever a snapshot entry claims
    entries = sorted((dict(e) for e in snapshot), key=_key)
    digest = hashlib.sha256(_canonical(entries)).hexdigest()

    def step(kept: list, code: str, detail: str) -> list:
        if not kept:
            raise InferenceRefused(code, detail)
        return kept

    c = step([e for e in entries if workload in _str_list(e.get("workloads"))],      # 2
             "no_adapter", f"no backend declares {workload}")
    c = step([e for e in c if e.get("healthy") is True],                            # 3
             "unhealthy", f"no healthy backend for {workload}")
    c = step([e for e in c if isinstance(e.get("destination"), str)                 # 4
              and e["destination"] in permitted],
             "not_permitted", "no permitted destination")
    if workload == "command":                                                       # 5
        c = step(c if spec.model_ref is None else [], "model_unavailable", "command takes no model")
    else:
        c = step([e for e in c if isinstance(spec.model_ref, str)
                  and spec.model_ref in _str_list(e.get("models"))],
                 "model_unavailable", "no backend has the model")
    c = step([e for e in c if _meets(e, spec.requires)],                           # 6
             "requirement_unmet", "no backend meets the requirements")
    preferred = PREFERENCE[workload]
    c = step([e for e in c if e.get("adapter") in preferred                         # 7
              and (workload != "score" or e["destination"] == "local")],
             "no_adapter", f"no preferred adapter for {workload}")
    best = min(c, key=lambda e: (preferred.index(e["adapter"]), e["destination"] != "local",   # 8
                                 e["destination"], e["adapter"]))
    return Route(adapter=best["adapter"], destination=best["destination"], snapshot_hash=digest)


__all__ = ["PREFERENCE", "Route", "route", "snapshot_hash"]
