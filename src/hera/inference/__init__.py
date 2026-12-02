"""Inference interface (docs/INFERENCE.md, unit INF.1): job spec v2, refusals, results and the result cache.

Stdlib only. Nothing here imports ``privacy/``, ``oracle/``, a network module or a clock: labels come from
an injected ``OutputRecorder`` (``artifacts/outputs.py``), never from this package.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping

WORKLOADS = ("command", "chat", "score", "embed", "train")
TRAIN_ENTRIES = ("train", "eval", "preflight", "tokenize")     # DACP milestone 1: what a `train` job runs
TRAIN_BACKENDS = ("mlx", "torch", "fake")
SPEC_VERSION, MAX_SPEC_BYTES, DETERMINISM = 2, 65_536, ("exact", "seeded", "nondeterministic")
REFUSALS = ("bad_spec", "unknown_workload", "no_adapter", "not_permitted", "model_unavailable",
            "requirement_unmet", "unhealthy", "not_supported", "unlabelled_input", "input_missing",
            "hash_mismatch", "no_sandbox", "blocked", "provider_error", "limit_exceeded")
SCORE_ABSTAIN = ("no_token_probs", "option_token_missing", "http_error", "host_unavailable")
CLASSES = ("public", "personal", "proprietary", "sensitive")   # RepoClass values: cache partitions
DEFAULT_MAX_OUTPUT_BYTES = 2_000_000
MAX_STRING = 4096
MAX_INPUTS = 256

_HEX64 = re.compile(r"[0-9a-f]{64}")
_OPTION = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_KEYS = frozenset({"v", "workload", "model_ref", "inputs", "params", "requires", "limits", "determinism"})
_REQUIRES = {"adapter": str, "runtime": str, "accel": str, "min_mem_bytes": int, "gpu_count": int}
_LIMITS = {"command": {"wall_s", "cpu_s", "memory_mb", "max_output_bytes"},
           "chat": {"max_tokens", "wall_s", "max_output_bytes"},
           "score": set(),
           "embed": {"wall_s", "max_output_bytes"},
           "train": {"wall_s", "max_output_bytes"}}
_ROLES = ("system", "user", "assistant")
_INT_MAX = 2 ** 63 - 1


class InferenceRefused(Exception):
    """A refusal with a fixed code from ``REFUSALS``; ``detail`` never holds payload text."""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in REFUSALS:
            raise ValueError(f"unknown refusal code: {code!r}")
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# -- job spec v2 (section 3) ---------------------------------------------------------------------------
def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value):
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(v) for v in value]
    return value


@dataclass(frozen=True)
class JobSpec:
    """One job. Mappings are read-only views and lists are tuples; ``encode_job_spec`` validates everything."""
    workload: str
    model_ref: str | None
    inputs: tuple[str, ...]
    params: Mapping[str, object]
    requires: Mapping[str, object]
    limits: Mapping[str, int]
    determinism: str

    def __post_init__(self) -> None:
        if isinstance(self.inputs, (list, tuple)):
            object.__setattr__(self, "inputs", tuple(self.inputs))
        for name in ("params", "requires", "limits"):
            value = getattr(self, name)
            if isinstance(value, Mapping):
                object.__setattr__(self, name, _freeze(value))

    __hash__ = None  # type: ignore[assignment]   # read-only mappings are not hashable; use job_spec_hash


def _bad(detail: str) -> InferenceRefused:
    return InferenceRefused("bad_spec", detail)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and -_INT_MAX - 1 <= v <= _INT_MAX


def _utf8(s: str) -> bool:
    """False for a string with a lone surrogate, which has no UTF-8 encoding."""
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _check_values(value, where: str) -> None:
    """Only objects, lists, strings, ints, bools and null; no floats; strings at most MAX_STRING chars."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if not _is_int(value):
            raise _bad(f"{where}: integer out of range")
        return
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            raise _bad(f"{where}: string longer than {MAX_STRING} characters")
        if not _utf8(value):
            raise _bad(f"{where}: string is not valid Unicode")
        return
    if isinstance(value, list):
        for i, v in enumerate(value):
            _check_values(v, f"{where}[{i}]")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise _bad(f"{where}: object key is not a string")
            if len(k) > MAX_STRING:
                raise _bad(f"{where}: key longer than {MAX_STRING} characters")
            if not _utf8(k):
                raise _bad(f"{where}: key is not valid Unicode")
            _check_values(v, f"{where}.{k}")
        return
    raise _bad(f"{where}: {type(value).__name__} is not an allowed JSON value")


def _has_stream_key(value) -> bool:
    if isinstance(value, dict):
        return any(k == "stream" or _has_stream_key(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_stream_key(v) for v in value)
    return False


def _require_int(obj: dict, key: str, where: str, *, lo: int, hi: int = _INT_MAX) -> None:
    v = obj[key]
    if not _is_int(v) or not lo <= v <= hi:
        raise _bad(f"{where}.{key} must be an integer in [{lo}, {hi}]")


def _check_params(workload: str, params: dict, inputs: list, determinism: str) -> None:
    if _has_stream_key(params):
        raise _bad("params: streaming is not supported")
    if workload == "command":
        if set(params) != {"argv", "env"}:
            raise _bad("params: command needs exactly argv and env")
        argv, env = params["argv"], params["env"]
        if not isinstance(argv, list) or not 1 <= len(argv) <= 256 or not all(isinstance(a, str) for a in argv):
            raise _bad("params.argv must be a list of 1-256 strings")
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
            raise _bad("params.env must be an object of strings")
        if len(inputs) != 1:
            raise _bad("command takes exactly one input (the cwd tree)")
    elif workload == "chat":
        allowed = {"roles", "temperature_milli", "seed"}
        if "roles" not in params or not set(params) <= allowed:
            raise _bad("params: chat takes roles and optional temperature_milli, seed")
        roles = params["roles"]
        if not isinstance(roles, list) or len(roles) != len(inputs) or not all(r in _ROLES for r in roles):
            raise _bad("params.roles must list one of system/user/assistant per input")
        if "temperature_milli" in params:
            _require_int(params, "temperature_milli", "params", lo=0, hi=2000)
        if "seed" in params:
            _require_int(params, "seed", "params", lo=-_INT_MAX - 1)
    elif workload == "score":
        if set(params) != {"options"}:
            raise _bad("params: score takes exactly options")
        options = params["options"]
        if (not isinstance(options, list) or not 2 <= len(options) <= 26
                or not all(isinstance(o, str) and _OPTION.fullmatch(o) for o in options)
                or len(set(options)) != len(options)):
            raise _bad("params.options must be 2-26 unique option names")
        if len(inputs) != 1:
            raise _bad("score takes exactly one input (the prompt)")
        if determinism != "exact":
            raise _bad("score must be exact")
    elif workload == "embed":
        if params:
            raise _bad("params: embed takes none")
    elif workload == "train":
        if set(params) != {"entry", "backend"}:
            raise _bad("params: train takes exactly entry and backend")
        if params["entry"] not in TRAIN_ENTRIES or not isinstance(params["entry"], str):
            raise _bad("params.entry must be one of " + "|".join(TRAIN_ENTRIES))
        if params["backend"] not in TRAIN_BACKENDS or not isinstance(params["backend"], str):
            raise _bad("params.backend must be one of " + "|".join(TRAIN_BACKENDS))
        if len(inputs) != 1:
            raise _bad("train takes exactly one input (the input tree)")
        if determinism != "nondeterministic":
            raise _bad("train must be nondeterministic")
    if determinism == "seeded" and "seed" not in params:
        raise _bad("seeded needs params.seed")


def _validate(obj) -> None:
    """Every rule of section 3 on the plain JSON object; the workload enum is checked first."""
    if not isinstance(obj, dict):
        raise _bad("a job spec is a JSON object")
    workload = obj.get("workload")
    if isinstance(workload, str) and workload not in WORKLOADS:
        raise InferenceRefused("unknown_workload", "workload is not one of " + "|".join(WORKLOADS))
    _check_values(obj, "spec")
    if set(obj) != _KEYS:
        raise _bad("spec keys must be exactly " + ", ".join(sorted(_KEYS)))
    v = obj["v"]
    if not _is_int(v) or v != SPEC_VERSION:
        raise _bad(f"v must be {SPEC_VERSION}")
    if workload not in WORKLOADS:
        raise _bad("workload must be a string")
    determinism = obj["determinism"]
    if determinism not in DETERMINISM or not isinstance(determinism, str):
        raise _bad("determinism must be one of " + "|".join(DETERMINISM))
    model_ref = obj["model_ref"]
    if workload == "command":
        if model_ref is not None:
            raise _bad("command takes model_ref null")
    elif workload == "train" and not (isinstance(model_ref, str) and model_ref.startswith("sha256:")
                                      and _HEX64.fullmatch(model_ref[7:])):
        raise _bad("train needs model_ref sha256:<64 hex>")
    elif not isinstance(model_ref, str) or not (
            (model_ref.startswith("sha256:") and _HEX64.fullmatch(model_ref[7:]))
            or (model_ref.startswith("provider:") and len(model_ref) > 9
                and not _CONTROL.search(model_ref))):
        raise _bad("model_ref must be provider:<name> or sha256:<64 hex>")
    inputs = obj["inputs"]
    if (not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS
            or not all(isinstance(h, str) and _HEX64.fullmatch(h) for h in inputs)):
        raise _bad(f"inputs must be 1-{MAX_INPUTS} artifact ids (64 lower-case hex)")
    requires = obj["requires"]
    if not isinstance(requires, dict):
        raise _bad("requires must be an object")
    for key, value in requires.items():
        typ = _REQUIRES.get(key)
        if typ is None:
            raise _bad("requires: unknown key")
        if typ is int:
            _require_int(requires, key, "requires", lo=0)
        elif not isinstance(value, str):
            raise _bad(f"requires.{key} must be a string")
    limits = obj["limits"]
    if not isinstance(limits, dict) or not set(limits) <= _LIMITS[workload]:
        raise _bad(f"limits: {workload} takes only " + (", ".join(sorted(_LIMITS[workload])) or "none"))
    for key in limits:
        _require_int(limits, key, "limits", lo=1)
    if workload == "chat" and "max_tokens" not in limits:
        raise _bad("chat needs limits.max_tokens")
    if workload == "train" and "wall_s" not in limits:
        raise _bad("train needs limits.wall_s")
    params = obj["params"]
    if not isinstance(params, dict):
        raise _bad("params must be an object")
    _check_params(workload, params, inputs, determinism)


def train_spec(*, base_model: str, tree: str, entry: str, backend: str, wall_s: int) -> JobSpec:
    """A DACP `train` job: `base_model` is the model tree's 64-hex hash, `tree` the one input tree's hash."""
    return JobSpec(workload="train", model_ref="sha256:" + base_model, inputs=(tree,),
                   params={"entry": entry, "backend": backend}, requires={}, limits={"wall_s": wall_s},
                   determinism="nondeterministic")


def _dumps(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _to_obj(spec: JobSpec) -> dict:
    if not isinstance(spec, JobSpec):
        raise _bad("not a JobSpec")
    return {"v": SPEC_VERSION, "workload": spec.workload, "model_ref": spec.model_ref,
            "inputs": _thaw(spec.inputs), "params": _thaw(spec.params), "requires": _thaw(spec.requires),
            "limits": _thaw(spec.limits), "determinism": spec.determinism}


def encode_job_spec(spec: JobSpec) -> bytes:
    """Validate ``spec`` and return its canonical bytes."""
    obj = _to_obj(spec)
    _validate(obj)
    data = _dumps(obj)
    if len(data) > MAX_SPEC_BYTES:
        raise _bad(f"spec larger than {MAX_SPEC_BYTES} bytes")
    return data


def _no_float(text: str):
    raise _bad("floats are not allowed")


def _no_constant(text: str):
    raise _bad("NaN and Infinity are not allowed")


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise _bad("duplicate key")
        out[k] = v
    return out


def parse_job_spec(data: bytes) -> JobSpec:
    """Strict parse: refuses unless re-encoding the decoded spec gives ``data`` byte for byte."""
    if not isinstance(data, (bytes, bytearray)):
        raise _bad("a job spec is bytes")
    data = bytes(data)
    if len(data) > MAX_SPEC_BYTES:
        raise _bad(f"spec larger than {MAX_SPEC_BYTES} bytes")
    try:
        text = data.decode("utf-8")
        obj = json.loads(text, parse_float=_no_float, parse_constant=_no_constant,
                         object_pairs_hook=_no_duplicates)
    except InferenceRefused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _bad("not UTF-8 JSON") from None
    _validate(obj)
    if _dumps(obj) != data:
        raise _bad("not canonical")
    return JobSpec(workload=obj["workload"], model_ref=obj["model_ref"], inputs=tuple(obj["inputs"]),
                   params=obj["params"], requires=obj["requires"], limits=obj["limits"],
                   determinism=obj["determinism"])


def job_spec_hash(spec: JobSpec) -> str:
    """The spec's artifact id, the DHCA offer's job spec hash and the result cache key."""
    return hashlib.sha256(encode_job_spec(spec)).hexdigest()


def label_parents(spec: JobSpec, spec_hash: str) -> tuple[str, ...]:
    """Label ids an output derives from (section 5): the spec, every input, and a ``sha256:`` model."""
    ids = ["artifact:" + spec_hash] + ["artifact:" + h for h in spec.inputs]
    if isinstance(spec.model_ref, str) and spec.model_ref.startswith("sha256:"):
        ids.append("artifact:" + spec.model_ref[7:])
    return tuple(dict.fromkeys(ids))


def provider_fingerprint(kind: str, url: str, model: str) -> str:
    """SHA-256 of the canonical JSON ``{"kind","model","url"}`` of one provider entry (section 6)."""
    return hashlib.sha256(_dumps({"kind": kind, "model": model, "url": url})).hexdigest()


# -- results (section 4) -------------------------------------------------------------------------------
@dataclass(frozen=True)
class InferResult:
    spec_hash: str
    workload: str
    output: str              # sha256 of the output artifact (kind worker-output)
    label: str               # RepoClass value of the output as indexed (never weaker than any input)
    adapter: str             # "openai" | "llamacpp" | "command"
    destination: str         # gateway destination name, or "local"
    runtime: str
    runtime_version: str
    input_tokens: int
    output_tokens: int
    usage_reported: bool
    wall_ms: int
    cached: bool


@dataclass(frozen=True)
class ScoreResult:
    spec_hash: str
    output: str
    label: str
    adapter: str
    runtime_version: str
    options: tuple[str, ...]         # caller order
    order: tuple[str, ...]           # presented order (A, B, C, ...)
    ppm: tuple[int, ...] | None      # caller order, sums to 1_000_000; None if abstained
    abstained: bool
    reason: str                      # "" or one of SCORE_ABSTAIN
    wall_ms: int
    cached: bool


# -- result cache (section 6) --------------------------------------------------------------------------
class ResultCache:
    """One file per entry, ``<root>/<class>/<spec_hash>[.<fp>]``, holding the output hash (64 hex)."""

    def __init__(self, store, root: str | os.PathLike | None = None) -> None:
        if root is None:
            from .. import paths
            root = paths.hera_home() / "inference" / "results"
        self.root = Path(root)
        self.store = store

    @staticmethod
    def entry_name(spec_hash: str, fp: str | None = None) -> str:
        if not isinstance(spec_hash, str) or not _HEX64.fullmatch(spec_hash):
            raise ValueError("spec_hash must be 64 lower-case hex")
        if fp is None:
            return spec_hash
        if not isinstance(fp, str) or not _HEX64.fullmatch(fp):
            raise ValueError("fp must be 64 lower-case hex")
        return f"{spec_hash}.{fp}"

    def _path(self, cls: str, spec_hash: str, fp: str | None) -> Path:
        if cls not in CLASSES:
            raise ValueError(f"unknown label class: {cls!r}")
        return self.root / cls / self.entry_name(spec_hash, fp)

    def lookup(self, cls: str, spec_hash: str, fp: str | None = None) -> str | None:
        """The cached output hash, or None: missing, malformed, or the object is gone from the store."""
        path = self._path(cls, spec_hash, fp)
        try:
            with open(path, "rb") as f:
                raw = f.read(65)
        except OSError:
            return None
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            return None
        if not _HEX64.fullmatch(text) or not self.store.has(text):
            return None
        return text

    def write(self, cls: str, spec_hash: str, fp: str | None, output: str) -> None:
        if not isinstance(output, str) or not _HEX64.fullmatch(output):
            raise ValueError("output must be 64 lower-case hex")
        path = self._path(cls, spec_hash, fp)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(output.encode("ascii"))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise


def cached_or_run(cache: ResultCache, cls: str, spec_hash: str, fp: str | None, determinism: str,
                  run: Callable[[], object]) -> tuple[str, bool]:
    """Return ``(output hash, cached)``. ``run()`` returns the output hash (cached on success) or
    ``(output hash, cacheable)``; pass ``cacheable=False`` for a score abstention. ``nondeterministic``
    jobs always run and never write. A refusal or error raised by ``run`` writes nothing. On a hit the
    caller still re-records the output through its recorder, so the label is raised if needed."""
    if determinism not in DETERMINISM:
        raise _bad("determinism must be one of " + "|".join(DETERMINISM))
    use_cache = determinism != "nondeterministic"
    if use_cache:
        hit = cache.lookup(cls, spec_hash, fp)
        if hit is not None:
            return hit, True
    result = run()
    if isinstance(result, tuple):
        output, cacheable = result
    else:
        output, cacheable = result, True
    if not isinstance(output, str) or not _HEX64.fullmatch(output):
        raise ValueError("run() must return a 64 hex output hash")
    if use_cache and cacheable:
        cache.write(cls, spec_hash, fp, output)
    return output, False


__all__ = ["WORKLOADS", "TRAIN_ENTRIES", "TRAIN_BACKENDS", "train_spec", "SPEC_VERSION", "MAX_SPEC_BYTES", "DETERMINISM", "REFUSALS", "SCORE_ABSTAIN",
           "CLASSES", "DEFAULT_MAX_OUTPUT_BYTES", "InferenceRefused", "JobSpec", "encode_job_spec",
           "parse_job_spec", "job_spec_hash", "label_parents", "provider_fingerprint", "InferResult",
           "ScoreResult", "ResultCache", "cached_or_run"]
