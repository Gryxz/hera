"""Replaceable boundaries. One in-process implementation of each is enough for milestone 0.1;
network implementations come later without changing callers."""
from __future__ import annotations
import os
from dataclasses import dataclass, field
from fractions import Fraction
from typing import BinaryIO, Iterable, Protocol, Sequence
from typing import Mapping
from .oracle.model import CheckSet, PrepareReport, RunReport
from .types import Grant, Label, ModelReply, Receipt, Verdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:                       # INF.1: no runtime import of hera.inference
    from .inference import InferResult, JobSpec, ScoreResult
    from .sandbox import Limits


class ModelProvider(Protocol):
    """A local model, a remote API, a friend's endpoint, or a model pooled across machines."""
    name: str            # destination name used by the privacy gate, e.g. "local", "provider-a"
    tier: str            # "local" | "cheap" | "default" | "strong"

    def complete(self, messages: Sequence[dict], *, max_tokens: int, tools: Sequence[dict] = (),
                 **options) -> ModelReply: ...


class CapabilityProvider(Protocol):
    def probe(self) -> dict: ...            # measured: OS, arch, memory, GPU, runtimes


class ArtifactStore(Protocol):
    def put(self, data: bytes) -> str: ...  # returns content hash
    def get(self, content_hash: str) -> bytes: ...


class StreamingArtifactStore(ArtifactStore, Protocol):
    """docs/ARTIFACTS.md section 5: stores files too large for memory by streaming."""
    def put_file(self, path: str | os.PathLike, *, expected: str | None = None) -> str: ...
    def open(self, content_hash: str) -> BinaryIO: ...          # verifying reader
    def has(self, content_hash: str) -> bool: ...               # object file exists; no re-hash
    def verify(self, content_hash: str, *, deep: bool = False) -> bool: ...
    def put_tree(self, root: str | os.PathLike) -> str: ...     # returns the manifest identifier


class WorkerRuntime(Protocol):
    def run(self, argv: Sequence[str], *, cwd_artifact: str, limits: dict | None,
            gpu: str | None = None, read_only: Sequence[str] = (), limits_obj: Limits | None = None) -> dict: ...


class VerificationAdapter(Protocol):
    """One per ecosystem (pytest first, then vitest/jest). See oracle/adapters/."""
    name: str

    def detect(self, repo_root) -> float: ...
    def protected_globs(self) -> tuple[str, ...]: ...
    def is_protected(self, path: str) -> bool: ...
    def prepare(self, checkout, checkset: CheckSet, *, base_tree: dict[str, bytes],
                include_hidden: bool) -> PrepareReport: ...
    def command(self, checkout) -> list[str]: ...
    def run(self, checkout, checkset: CheckSet, *, include_hidden: bool = True, limits=None,
            allow_unsandboxed: bool = False) -> RunReport: ...
    def feedback_for_implementer(self, report: RunReport, checkset: CheckSet) -> list[dict]: ...


class Oracle(Protocol):
    def verify(self, task_id: str, candidate_commit: str) -> Receipt: ...
    def verdict(self, receipt: Receipt) -> Verdict: ...


class PrivacyGate(Protocol):
    """Runs before the router. Decides from labels only; no model is in this path."""
    def permitted_destinations(self, labels: Iterable[Label], grants: Iterable[Grant],
                               destinations: Iterable[str], now: float) -> set[str]: ...


class EgressGateway(Protocol):
    """The only component allowed to open a network connection or hold an API key."""
    def send(self, destination_name: str, segments: Sequence, *, purpose: str,
             task_id: str | None = None, envelope=None): ...


class InferenceBackend(Protocol):
    """One adapter bound to one destination (docs/INFERENCE.md section 4). The JobSpec is what runs."""
    name: str                # adapter name
    destination: str         # gateway destination name, or "local"

    def health(self) -> dict: ...                  # {"ok": bool, "reason": str}; no network call for "local"
    def capabilities(self) -> dict: ...            # section 7; ints, strings, bools and lists only
    def infer(self, spec: "JobSpec", *, task_id: str | None = None) -> "InferResult": ...
    def score(self, spec: "JobSpec", *, task_id: str | None = None) -> "ScoreResult": ...


class TrainerBackend(Protocol):
    """One training backend for DACP (design 3.1). It runs only inside `sandbox.run`, on a worker or on the
    coordinator's own machine, and its results are measurements or claims, never verdicts.

    `job` is a `dacp.records.JobManifest`; `a`, `b` and the candidates are tensor dicts (`dacp.tensorfile`);
    `examples` and `sets` are `dacp.tensorfile.Example` sequences; `control()` returns "", "throttle" or "yield"."""
    name: str

    def preflight(self, model_dir, job) -> dict: ...
    def train(self, model_dir, job, a, b, examples, control) -> dict: ...
    def evaluate(self, model_dir, job, a, candidates, sets) -> list[dict]: ...
    def tokenize(self, model_dir, texts) -> list[list[int]]: ...


class OutputRecorder(Protocol):
    """Checks parents, stores output bytes and labels them. Lives in artifacts/outputs.py (section 5).
    Both methods raise InferenceRefused("unlabelled_input") if a parent has no labels row or no class."""
    def check_parents(self, label_inputs: Sequence[str]) -> str: ...  # derived class; before any run, send or lookup
    def record_output(self, data: bytes, *, label_inputs: Sequence[str], origin: str) -> tuple[str, str]: ...
        # returns (artifact hash, label class as indexed)


# -- decisions (DEC.1, docs/DECISIONS.md section 3) ------------------------------------------------
@dataclass(frozen=True)
class Question:
    id: str                 # stable, e.g. "route.impl"
    kind: str               # "choice" | "yes_no" | "score"  (only "choice" is used in v1)
    decision_type: str      # same value space as decision_log.decision_type
    version: int            # bumped whenever the options' meaning, the context whitelist or a prompt changes


@dataclass(frozen=True)
class Advice:
    """Advice only reorders options the deterministic filter allowed; it never holds authority."""
    probs: Mapping[str, Fraction]   # over the options passed in; exact; sums to 1 unless abstain
    abstain: bool
    abstain_reason: str = ""        # free text is never acted on; logged only, capped at 200 chars
    scores_raw: Mapping[str, int] = field(default_factory=dict)     # integers only, e.g. log-probs in millionths
    backend: str = ""
    model_ref: str | None = None    # model digest or provider model id
    prompt_hash: str | None = None  # SHA-256 of the exact prompt bytes
    cost: Mapping[str, int] = field(default_factory=dict)  # tokens_in, tokens_out, usd_micros


class DecisionBackend(Protocol):
    """A non-rules backend reaches a model only through ``InferenceBackend`` (docs/DECISIONS.md section 5)."""
    name: str

    def advise(self, state: Mapping, question: Question, options: Sequence[str]) -> Advice: ...
