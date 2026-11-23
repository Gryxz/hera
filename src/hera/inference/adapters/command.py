"""Command-task adapter (docs/INFERENCE.md sections 4-8, unit INF.4).

Runs a ``command`` job spec over an injected ``WorkerRuntime`` (``worker/runtime.py``) on this machine: the
runtime fetches and verifies the input tree, runs ``argv`` in the sandbox and stores the output tree, stdout
and stderr. The adapter adds only the job-spec framing: it checks the label parents first, verifies the
input, maps the runtime's refusals to inference refusals, writes the output record (canonical JSON of
section 5) and caches it by job-spec hash.

Labels are never computed here: the injected recorder checks the parents and labels every output artifact.
A cache hit runs nothing but is re-recorded (so a label is raised if a parent got stricter).
"""
from __future__ import annotations

import hashlib
import json
from typing import Callable

from .. import (DEFAULT_MAX_OUTPUT_BYTES, InferenceRefused, InferResult, JobSpec, ScoreResult, cached_or_run,
                job_spec_hash, label_parents)
from ...artifacts import manifest
from ...artifacts.store import ArtifactCorrupt, ArtifactNotFound

NAME = "command"
WORKLOADS = ("command",)
DESTINATION = "local"
ORIGIN = "local:inference"
_LIMIT_KEYS = ("wall_s", "cpu_s", "memory_mb", "max_output_bytes")
_REFUSED = {"hash_mismatch": "hash_mismatch", "input_missing": "input_missing", "sandbox_unavailable": "no_sandbox"}


class _PartMissing(Exception):
    """A cached output record names an artifact the store no longer holds."""


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


class CommandAdapter:
    """One adapter bound to one ``WorkerRuntime``; destination is always ``local``."""
    name = NAME
    destination = DESTINATION

    def __init__(self, runtime, *, store, recorder, cache, clock: Callable[[], float]) -> None:
        self.runtime = runtime
        self.store, self.recorder, self.cache, self.clock = store, recorder, cache, clock

    @property
    def mechanism(self) -> str:
        return str(getattr(self.runtime, "mechanism", "") or "")

    def health(self) -> dict:
        if self.mechanism == "none" and not getattr(self.runtime, "allow_unsandboxed", False):
            return {"ok": False, "reason": "no sandbox mechanism"}
        return {"ok": True, "reason": ""}

    def capabilities(self) -> dict:
        return {"adapter": NAME, "destination": DESTINATION, "workloads": sorted(WORKLOADS), "models": [],
                "runtime": "worker_runtime", "runtime_version": "", "slots": 1, "accel": None,
                "gpu_count": None, "mem_bytes": None, "healthy": self.health()["ok"]}

    def score(self, spec: JobSpec, *, task_id: str | None = None) -> ScoreResult:
        raise InferenceRefused("not_supported", "score is not available on the command adapter")

    # -- helpers --------------------------------------------------------------------------------
    def _verify_input(self, tree_id: str) -> None:
        """The input tree's manifest is present and hashes to its id (the runtime checks the members)."""
        try:
            data = self.store.get(tree_id)
        except ArtifactNotFound:
            raise InferenceRefused("input_missing", "the input tree is missing") from None
        except ArtifactCorrupt:
            raise InferenceRefused("hash_mismatch", "the input does not match its hash") from None
        if hashlib.sha256(data).hexdigest() != tree_id:
            raise InferenceRefused("hash_mismatch", "the input does not match its hash")

    def _record(self, h: str, parents) -> str:
        """Re-record one stored artifact through the recorder; return its label class."""
        try:
            data = self.store.get(h)
        except (ArtifactNotFound, ArtifactCorrupt):
            raise _PartMissing from None
        got, label = self.recorder.record_output(data, label_inputs=parents, origin=ORIGIN)
        if got != h:
            raise InferenceRefused("hash_mismatch", "an output does not match its hash")
        return label

    def _record_all(self, record: dict, parents) -> tuple[str, str]:
        """Record stdout, stderr, the output tree (manifest and members) and the record itself."""
        hashes = [record["stdout"], record["stderr"]]
        if record["tree"] is not None:
            try:
                entries = manifest.load_tree(self.store, record["tree"])
            except (ArtifactNotFound, ArtifactCorrupt, manifest.TreeError):
                raise _PartMissing from None
            hashes += [record["tree"]] + [e["sha256"] for e in entries]
        for h in dict.fromkeys(hashes):
            self._record(h, parents)
        data = _canonical(record)
        return self.recorder.record_output(data, label_inputs=parents, origin=ORIGIN)

    # -- the job --------------------------------------------------------------------------------
    def infer(self, spec: JobSpec, *, task_id: str | None = None) -> InferResult:
        if spec.workload != "command":
            raise InferenceRefused("not_supported", "only command jobs")
        if spec.params.get("env"):
            # WorkerRuntime.run takes no environment; ignoring it would cache a result under a wrong key
            raise InferenceRefused("not_supported", "params.env must be empty on the command adapter")
        spec_hash = job_spec_hash(spec)
        parents = label_parents(spec, spec_hash)
        cls = self.recorder.check_parents(parents)            # before any lookup, load or run
        tree_id = spec.inputs[0]
        self._verify_input(tree_id)
        max_out = spec.limits.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
        limits = {k: spec.limits[k] for k in _LIMIT_KEYS if k in spec.limits}
        seen: dict = {}

        def run() -> str:
            t0 = self.clock()
            result = self.runtime.run(list(spec.params["argv"]), cwd_artifact=tree_id, limits=limits)
            seen["wall_ms"] = round((self.clock() - t0) * 1000)
            status, reason = result.get("status"), result.get("reason")
            if status == "refused":
                raise InferenceRefused(_REFUSED.get(reason, "provider_error"), "the worker runtime refused the job")
            if status == "failed":
                if reason == "timeout":
                    raise InferenceRefused("limit_exceeded", "the command ran past limits.wall_s")
                raise InferenceRefused("provider_error", f"the command did not complete: {reason}")
            if status != "ok":
                raise InferenceRefused("unhealthy", "the job was fenced or did not run")
            seen["mechanism"] = result.get("mechanism") or self.mechanism
            sizes = sum(self._size(result.get(k)) for k in ("stdout_hash", "stderr_hash"))
            sizes += sum(int(o["size"]) for o in result["outputs"])
            if sizes > max_out:
                raise InferenceRefused("limit_exceeded", "output larger than max_output_bytes")
            record = {"exit": result["exit_code"], "stderr": result["stderr_hash"],
                      "stdout": result["stdout_hash"], "timed_out": bool(result["timed_out"]),
                      "tree": result["output_manifest_hash"], "truncated": bool(result["truncated"])}
            h, seen["label"] = self._record_all(record, parents)
            return h

        c0 = self.clock()
        output, cached = cached_or_run(self.cache, cls, spec_hash, None, spec.determinism, run)
        if cached:
            # nothing ran; re-record so every output's label is raised if a parent got stricter
            try:
                record = json.loads(self.store.get(output))
                h, seen["label"] = self._record_all(record, parents)
                if h != output:
                    raise ValueError("cached record does not match its hash")
                wall_ms = round((self.clock() - c0) * 1000)
            except (_PartMissing, ArtifactNotFound, ArtifactCorrupt, ValueError, KeyError, TypeError):
                output, cached = run(), False                  # the cached record is unusable: run again
                self.cache.write(cls, spec_hash, None, output)
                wall_ms = seen["wall_ms"]
        else:
            wall_ms = seen["wall_ms"]
        return InferResult(
            spec_hash=spec_hash, workload="command", output=output, label=seen["label"], adapter=NAME,
            destination=DESTINATION, runtime=seen.get("mechanism") or self.mechanism, runtime_version="",
            input_tokens=0, output_tokens=0, usage_reported=False, wall_ms=wall_ms, cached=cached)

    def _size(self, h) -> int:
        if not isinstance(h, str):
            return 0
        try:
            return len(self.store.get(h))
        except (ArtifactNotFound, ArtifactCorrupt):
            return 0


def build(runtime, *, store, recorder, cache, clock) -> list[CommandAdapter]:
    """One adapter for the local worker runtime."""
    return [CommandAdapter(runtime, store=store, recorder=recorder, cache=cache, clock=clock)]
