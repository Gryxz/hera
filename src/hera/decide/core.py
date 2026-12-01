"""Decision core (DEC.1, docs/DECISIONS.md sections 3 to 5).

One entry point, ``resolve``: the caller passes the filtered options (rule default first) and a
``Policy``; the core asks the policy's backend for ``Advice`` when the mode says so, checks it, and
returns a ``Resolution`` with the chosen option and the logging-policy propensity of every option.

Authority stays outside this module:

- the options were filtered before the call; advice only reorders them, and the chosen option is
  always one of the caller's ``options`` objects (``check`` never returns anything else);
- the mode comes only from ``load_policy``: the incumbent of the ledger target
  ``routing:decide.<decision_type>``, which only ``human:`` and ``rule:`` actors can promote or roll
  back. ``Policy`` cannot be built anywhere else and has no setter; its seal covers every field
  value, so ``dataclasses.replace`` or ``object.__setattr__`` cannot keep it (``resolve`` re-checks
  it); nothing reads a mode from config, environment, ``state``, ``Advice`` or model output;
- this package imports nothing from ``privacy/``, ``oracle/``, ``experiments/promotion``,
  ``providers/``, ``modelhost`` or ``runtimes``; a non-rules backend reaches a model only through
  ``InferenceBackend`` (``InferenceDecisionBackend`` below);
- from the ledger it imports only ``experiments.read`` (``incumbent``, ``usable``, ``output_hash``;
  this module runs no SQL on the experiment tables), which imports
  ``experiments.store`` only: no import chain from this package names ``experiments.records`` (the
  ``add_decision`` recorder) or ``experiments.promotion`` (SEC.1b, tests/test_authority_isolation.py).

Pure functions (``check``, ``propensities``, ``draw``, ``decision_id``, ``state_bytes``,
``cache_key``, ``parse_policy``, ``probs_from_ppm``, ``probs_from_floats``, ``advice_record``) read
no clock. ``resolve`` measures a backend's elapsed time with the ``clock`` it is given (default
``time.monotonic``) and treats late advice as ``timeout``; the hard deadline of a model call is the
``InferenceBackend``'s own job limit.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, field, fields
from fractions import Fraction
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from ..experiments import read
from ..interfaces import Advice, Question
from . import rules
from .rules import ACTING_MODES, MODES, RULES, rules_policy_id

FALLBACKS = ("abstain", "low_confidence", "invalid", "not_in_set", "error", "timeout", "budget",
             "policy_unreadable")
SERVED_BY = ("rules", "candidate")
POLICY_FORMAT = "hera-decide-policy/1"
POLICY_LINK = "policy.json"             # name of the incumbent experiment's output link
MAX_POLICY_BYTES = 4096
DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 600_000
MIN_KEY_BYTES = 32
CACHE_SIZE = 256
ABSTAIN_REASON_CAP = 200
PPM = 1_000_000
_POLICY_KEYS = frozenset({"format", "decision_type", "question_version", "mode", "backend", "canary_fraction",
                          "holdout_fraction", "min_confidence"})
_POLICY_OPTIONAL = frozenset({"timeout_ms"})
_FRACTION = re.compile(r"(0|[1-9][0-9]{0,17})/([1-9][0-9]{0,17})")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SEAL_KEY = secrets.token_bytes(32)          # per process; a Policy's seal is an HMAC of its field values


class PolicyUnreadable(ValueError):
    """A policy file that cannot be used; the decision type then runs on the rules."""


# -- policy ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Policy:
    """What decides for one decision type. Made only by ``rules_policy`` or ``load_policy``."""
    policy_id: str
    decision_type: str
    question_version: int
    mode: str = "rules"
    backend: str | None = None
    canary_fraction: Fraction = Fraction(0)
    holdout_fraction: Fraction = Fraction(0)
    min_confidence: Fraction = Fraction(0)
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    fallback_reason: str | None = None          # "policy_unreadable" when a ledger policy was refused
    role: str | None = None                     # the role given to load_policy (pick.role); resolve must match it
    key: bytes = field(default=b"", repr=False, compare=False)     # draw key; never logged
    _seal: bytes = field(default=b"", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.sealed():
            raise TypeError("a Policy comes only from rules_policy() or load_policy(); the mode has no setter")
        if self.mode not in MODES:
            raise ValueError(f"unknown mode {self.mode!r}")

    def sealed(self) -> bool:
        """True iff the seal matches the current field values (a replaced or patched field breaks it)."""
        seal = self._seal
        return type(seal) is bytes and hmac.compare_digest(seal, _seal_of(_values(self.__dict__)))


_POLICY_FIELDS = tuple(f for f in fields(Policy) if f.name != "_seal")


def _values(kw: Mapping) -> tuple:
    return tuple((f.name, type(kw[f.name]).__name__, kw[f.name]) for f in _POLICY_FIELDS)


def _seal_of(values: tuple) -> bytes:
    return hmac.new(_SEAL_KEY, repr(values).encode("utf-8"), hashlib.sha256).digest()


def _policy(**kw) -> Policy:
    full = {f.name: kw[f.name] if f.name in kw else f.default for f in _POLICY_FIELDS}
    return Policy(**full, _seal=_seal_of(_values(full)))


def policy_target(decision_type: str) -> str:
    return f"routing:decide.{decision_type}"


def rules_policy(question: Question, fallback_reason: str | None = None, *, role: str | None = None) -> Policy:
    """Mode ``rules`` with ``policy_id = rules:<decision_type>/<version>``."""
    if fallback_reason not in (None, "policy_unreadable"):
        raise ValueError("a rules policy falls back only for policy_unreadable")
    if role is not None and type(role) is not str:
        raise TypeError("role must be a string or None")
    return _policy(policy_id=rules_policy_id(question.decision_type, question.version),
                   decision_type=question.decision_type, question_version=question.version,
                   fallback_reason=fallback_reason, role=role)


def _fraction(value: object, field_name: str) -> Fraction:
    m = _FRACTION.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        raise PolicyUnreadable(f"{field_name} must be an \"n/d\" string")
    frac = Fraction(int(m.group(1)), int(m.group(2)))
    if not 0 <= frac <= 1:
        raise PolicyUnreadable(f"{field_name} must be between 0 and 1")
    return frac


def _no_float(text: str):
    raise PolicyUnreadable("numbers in a policy file are integers")


def _no_constant(text: str):
    raise PolicyUnreadable("NaN and infinity are not JSON")


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise PolicyUnreadable(f"duplicate key {k!r}")
        out[k] = v
    return out


def parse_policy(data: bytes) -> dict:
    """Strict reader of a ``hera-decide-policy/1`` document (pure). Raises ``PolicyUnreadable``."""
    if not isinstance(data, bytes) or len(data) > MAX_POLICY_BYTES:
        raise PolicyUnreadable(f"a policy file is at most {MAX_POLICY_BYTES} bytes")
    try:
        doc = json.loads(data.decode("utf-8"), parse_float=_no_float, parse_constant=_no_constant,
                         object_pairs_hook=_no_duplicates)
    except PolicyUnreadable:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PolicyUnreadable(f"not JSON: {type(exc).__name__}") from None
    if not isinstance(doc, dict) or not _POLICY_KEYS <= doc.keys() <= _POLICY_KEYS | _POLICY_OPTIONAL:
        raise PolicyUnreadable("a policy file has exactly the hera-decide-policy/1 keys")
    if doc["format"] != POLICY_FORMAT:
        raise PolicyUnreadable(f"format is not {POLICY_FORMAT}")
    if not isinstance(doc["decision_type"], str) or not doc["decision_type"]:
        raise PolicyUnreadable("decision_type must be a name")
    version = doc["question_version"]
    if type(version) is not int or version < 0:
        raise PolicyUnreadable("question_version must be a non-negative integer")
    mode = doc["mode"]
    if mode not in MODES:
        raise PolicyUnreadable(f"mode must be one of {', '.join(MODES)}")
    backend = doc["backend"]
    if backend is not None and (not isinstance(backend, str) or _NAME.fullmatch(backend) is None):
        raise PolicyUnreadable("backend must be a short lower-case name or null")
    if mode != "rules" and backend is None:
        raise PolicyUnreadable(f"mode {mode} needs a backend")
    timeout = doc.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if type(timeout) is not int or not 0 < timeout <= MAX_TIMEOUT_MS:
        raise PolicyUnreadable(f"timeout_ms must be an integer in 1..{MAX_TIMEOUT_MS}")
    return {"decision_type": doc["decision_type"], "question_version": version, "mode": mode, "backend": backend,
            "canary_fraction": _fraction(doc["canary_fraction"], "canary_fraction"),
            "holdout_fraction": _fraction(doc["holdout_fraction"], "holdout_fraction"),
            "min_confidence": _fraction(doc["min_confidence"], "min_confidence"), "timeout_ms": timeout}


def load_policy(conn: sqlite3.Connection, objects, question: Question, *, key: bytes | None = None,
                role: str | None = None) -> Policy:
    """The policy of ``question.decision_type``, read from the ledger only.

    The incumbent experiment of ``routing:decide.<decision_type>`` must have exactly one output
    link named ``policy.json`` that ``read.usable`` accepts (incumbent and a passed held-out
    evaluation); its experiment id is the ``policy_id``. No incumbent → ``rules``. Anything else
    uncertain (unreadable or invalid file, version or type mismatch, a mode the decision type or
    ``role`` may not run in, an acting mode without a draw ``key``) → ``rules`` with
    ``fallback_reason = "policy_unreadable"``. The returned policy carries ``role``; ``resolve``
    runs an acting mode only for that same role. Never raises for a bad ledger or file."""
    if not isinstance(question, Question):
        raise TypeError("question must be a Question")
    if role is not None and type(role) is not str:
        raise TypeError("role must be a string or None")
    try:
        exp_id = read.incumbent(conn, policy_target(question.decision_type))
    except sqlite3.Error:
        return rules_policy(question, "policy_unreadable", role=role)
    if exp_id is None:
        return rules_policy(question, role=role)
    try:
        return _ledger_policy(conn, objects, question, exp_id, key, role)
    except Exception:                                  # default-deny: anything uncertain runs the rules
        return rules_policy(question, "policy_unreadable", role=role)


def _ledger_policy(conn, objects, question: Question, exp_id: str, key, role) -> Policy:
    policy_hash = read.output_hash(conn, exp_id, POLICY_LINK)
    if policy_hash is None:
        raise PolicyUnreadable("the incumbent has no single policy.json output")
    if objects is None or not read.usable(conn, policy_hash, "decide", exp_id, objects=objects):
        raise PolicyUnreadable("the policy file is not usable")
    doc = parse_policy(objects.get(policy_hash))
    if doc["decision_type"] != question.decision_type or doc["question_version"] != question.version:
        raise PolicyUnreadable("the policy is for another decision type or question version")
    if doc["mode"] not in rules.allowed_modes(question.decision_type, role):
        raise PolicyUnreadable(f"{question.decision_type} may not run in mode {doc['mode']}")
    if doc["mode"] in ACTING_MODES and (not isinstance(key, bytes) or len(key) < MIN_KEY_BYTES):
        raise PolicyUnreadable("an acting mode needs the draw key")
    return _policy(policy_id=exp_id, key=key if isinstance(key, bytes) else b"", role=role, **doc)


# -- the draw key (a file under HERA_HOME; never logged) -------------------------------------------
def read_draw_key(path) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read(4096)
    except OSError:
        return None
    return data if len(data) >= MIN_KEY_BYTES else None


def new_draw_key(path) -> bytes:
    """Create the key file (owner-only, never overwritten) and return its bytes."""
    data = secrets.token_bytes(MIN_KEY_BYTES)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return data


# -- pure helpers ----------------------------------------------------------------------------------
def decision_id(decision_type: str, subject: str) -> str:
    """``dec-`` + first 32 hex of SHA-256(``hera-decision/1`` NUL type NUL subject) (section 8)."""
    body = "\0".join(("hera-decision/1", decision_type, subject)).encode("utf-8")
    return "dec-" + hashlib.sha256(body).hexdigest()[:32]


def draw(key: bytes, decision_id_: str) -> Fraction:
    """``u = HMAC-SHA256(key, decision_id) / 2^256`` in [0, 1): same key and id, same draw."""
    if not isinstance(key, bytes) or len(key) < MIN_KEY_BYTES:
        raise ValueError("the draw key is missing or too short")
    digest = hmac.new(key, decision_id_.encode("utf-8"), hashlib.sha256).digest()
    return Fraction(int.from_bytes(digest, "big"), 1 << 256)


def _string_keys(node: object) -> None:
    """json.dumps turns an int or bool key into a string; refuse every non-string key at any depth."""
    if isinstance(node, Mapping):
        for k, v in node.items():
            if type(k) is not str:
                raise TypeError("state keys must be strings")
            _string_keys(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _string_keys(v)


def state_bytes(state: Mapping) -> bytes:
    """Canonical bytes of the context: sorted keys, fixed separators, ASCII, no NaN."""
    if not isinstance(state, Mapping):
        raise TypeError("state must be a mapping")
    _string_keys(state)
    return json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def cache_key(question: Question, state_hash: str, options: Sequence[str], policy_id: str, backend: str) -> str:
    body = json.dumps({"q": question.id, "v": question.version, "s": state_hash, "o": list(options),
                       "p": policy_id, "b": backend}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def check(advice: object, options: Sequence[str], *, min_confidence: Fraction = Fraction(0)
          ) -> tuple[str | None, str | None]:
    """The checker (section 4): ``(choice, None)`` or ``(None, fallback_reason)``.

    Invalid: not an ``Advice``; ``abstain`` true (``abstain``) or not a bool; a key not an exact
    ``str`` in ``options``; a value not an exact ``int``/``Fraction``, negative, or values not summing
    to exactly 1. Missing options count 0. Choice: highest probability, ties by ``options`` order;
    top below ``min_confidence`` → ``low_confidence``. The returned choice is always an element of
    ``options``."""
    options = tuple(options)
    try:
        choice, reason = _check(advice, options, Fraction(min_confidence))
    except Exception:
        return None, "invalid"
    if reason is None and not any(choice is o for o in options):
        return None, "not_in_set"
    return choice, reason


def _check(advice, options: tuple, min_confidence: Fraction):
    if type(advice) is not Advice:
        return None, "invalid"
    abstain = advice.abstain
    if abstain is True:
        return None, "abstain"
    if abstain is not False:
        return None, "invalid"
    probs = advice.probs
    if not isinstance(probs, Mapping):
        return None, "invalid"
    allowed = frozenset(options)
    got: dict[str, Fraction] = {}
    for n, item in enumerate(probs.items()):
        if n >= len(options):                       # more entries than options: one is outside the set
            return None, "invalid"
        k, v = item
        if type(k) is not str or k not in allowed or k in got:
            return None, "invalid"
        if type(v) is int:
            v = Fraction(v)
        elif type(v) is not Fraction:
            return None, "invalid"
        if not v >= 0:
            return None, "invalid"
        got[k] = v
    if sum(got.values(), Fraction(0)) != 1:
        return None, "invalid"
    best, top = None, None
    for o in options:                                 # rule-ranking order breaks ties
        p = got.get(o, Fraction(0))
        if top is None or p > top:
            best, top = o, p
    if top < min_confidence:
        return None, "low_confidence"
    return best, None


def propensities(mode: str, options: Sequence[str], rule_default: str, choice: str | None, *,
                 canary_fraction: Fraction = Fraction(0), holdout_fraction: Fraction = Fraction(0)
                 ) -> dict[str, Fraction]:
    """Logging-policy probability of every option (section 4). ``choice`` is the candidate's
    checked choice, or None when it fell back (then ``q`` is 1 on the rule default)."""
    options = tuple(options)
    if rule_default not in options or (choice is not None and choice not in options):
        raise ValueError("rule_default and choice must be options")
    c, h = Fraction(canary_fraction), Fraction(holdout_fraction)
    if not (0 <= c <= 1 and 0 <= h <= 1):
        raise ValueError("fractions must be between 0 and 1")
    weights = {"rules": (Fraction(1), Fraction(0)), "shadow": (Fraction(1), Fraction(0)),
               "canary": (1 - c, c), "promoted": (h, 1 - h)}
    if mode not in weights:
        raise ValueError(f"unknown mode {mode!r}")
    w_rules, w_cand = weights[mode]
    out = {o: Fraction(0) for o in options}
    out[rule_default] += w_rules
    out[rule_default if choice is None else choice] += w_cand
    return out


def probs_from_ppm(options: Sequence[str], ppm: Sequence[int]) -> dict[str, Fraction]:
    """Integer parts per million in ``options`` order → exact ``Fraction(ppm, 1_000_000)``."""
    options, ppm = tuple(options), tuple(ppm)
    if len(options) != len(ppm) or len(set(options)) != len(options):
        raise ValueError("one ppm value per distinct option")
    if any(type(p) is not int or p < 0 for p in ppm) or sum(ppm) != PPM:
        raise ValueError(f"ppm values are non-negative integers summing to {PPM}")
    return {o: Fraction(p, PPM) for o, p in zip(options, ppm)}


def probs_from_floats(values: Mapping[str, float], options: Sequence[str]) -> dict[str, Fraction]:
    """For a backend that computes floats: per-mille by largest remainder (ties by ``options``
    order), so the result sums to exactly 1."""
    options = tuple(options)
    if not set(values) <= set(options):
        raise ValueError("a key is not an option")
    raw = [values.get(o, 0.0) for o in options]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in raw):
        raise ValueError("values are finite and non-negative")
    exact = [Fraction(v) for v in raw]
    total = sum(exact, Fraction(0))
    if total <= 0:
        raise ValueError("values sum to zero")
    scaled = [x * 1000 / total for x in exact]
    floors = [math.floor(x) for x in scaled]
    left = 1000 - sum(floors)
    order = sorted(range(len(options)), key=lambda i: (-(scaled[i] - floors[i]), i))
    for i in order[:left]:
        floors[i] += 1
    return {o: Fraction(n, 1000) for o, n in zip(options, floors)}


def _int_map(value: object, what: str) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a mapping")
    out = {}
    for k, v in value.items():
        if type(k) is not str or type(v) is not int:       # a float, NaN or infinity is refused
            raise ValueError(f"{what} holds integers only, keyed by name")
        out[k] = v
    return out


def advice_record(advice: Advice, *, cache_hit: bool = False) -> dict:
    """JSON-ready form of a checked ``Advice`` for the decision log: probabilities as ``"n/d"``,
    ``scores_raw`` and ``cost`` integers only (a float, NaN or infinity raises ``ValueError``),
    ``abstain_reason`` capped at 200 characters."""
    if type(advice) is not Advice:
        raise ValueError("not an Advice")
    probs = {}
    if not isinstance(advice.probs, Mapping):
        raise ValueError("probs must be a mapping")
    for k, v in advice.probs.items():
        if type(k) is not str or type(v) not in (int, Fraction):
            raise ValueError("probs are exact fractions keyed by option")
        f = Fraction(v)
        probs[k] = f"{f.numerator}/{f.denominator}"
    reason = advice.abstain_reason if isinstance(advice.abstain_reason, str) else ""
    for name in ("backend", "model_ref", "prompt_hash"):
        if getattr(advice, name) is not None and not isinstance(getattr(advice, name), str):
            raise ValueError(f"{name} must be a string")
    return {"probs": probs, "abstain": advice.abstain is True, "abstain_reason": reason[:ABSTAIN_REASON_CAP],
            "scores_raw": _int_map(advice.scores_raw, "scores_raw"), "backend": advice.backend,
            "model_ref": advice.model_ref, "prompt_hash": advice.prompt_hash,
            "cost": _int_map(advice.cost, "cost"), "cache_hit": bool(cache_hit)}


def advice_from_score(result, *, backend: str, model_ref: str | None = None,
                      prompt_hash: str | None = None) -> Advice:
    """``Advice`` from an ``InferenceBackend.score`` result (``ScoreResult``): ppm → exact Fractions;
    an abstained or malformed result → abstain."""
    try:
        if getattr(result, "abstained", True) or result.ppm is None:
            return Advice(probs={}, abstain=True, abstain_reason=str(getattr(result, "reason", ""))[:ABSTAIN_REASON_CAP],
                          backend=backend, model_ref=model_ref, prompt_hash=prompt_hash)
        probs = probs_from_ppm(result.options, result.ppm)
    except (AttributeError, TypeError, ValueError):
        return Advice(probs={}, abstain=True, abstain_reason="malformed_score", backend=backend,
                      model_ref=model_ref, prompt_hash=prompt_hash)
    return Advice(probs=probs, abstain=False, scores_raw=dict(zip(result.options, result.ppm)), backend=backend,
                  model_ref=model_ref, prompt_hash=prompt_hash)


class InferenceDecisionBackend:
    """A non-rules backend: the only way from ``advise`` to a model is ``InferenceBackend.score``.
    ``spec_for(state, question, options)`` builds the ``JobSpec`` (its context input is an artifact
    labelled with the row's label, docs/DECISIONS.md section 5)."""

    def __init__(self, name: str, inference, spec_for: Callable) -> None:
        self.name, self._inference, self._spec_for = name, inference, spec_for

    def advise(self, state: Mapping, question: Question, options: Sequence[str]) -> Advice:
        spec = self._spec_for(state, question, tuple(options))
        result = self._inference.score(spec)
        return advice_from_score(result, backend=self.name, model_ref=getattr(spec, "model_ref", None))


# -- cache -----------------------------------------------------------------------------------------
class AdviceCache:
    """In-process, bounded (256 entries, least recently used out); the rules backend is never cached."""

    def __init__(self, size: int = CACHE_SIZE) -> None:
        self._size, self._items = size, OrderedDict()

    def get(self, key: str) -> Advice | None:
        advice = self._items.get(key)
        if advice is not None:
            self._items.move_to_end(key)
        return advice

    def put(self, key: str, advice: Advice) -> None:
        self._items[key] = advice
        self._items.move_to_end(key)
        while len(self._items) > self._size:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)


# -- resolve ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Consult:
    """One call (or refusal to call) of a non-rules backend."""
    backend: str
    advice: Advice | None            # None when not called, raised, timed out or returned a non-Advice
    choice: str | None               # the checked choice; None on fallback
    fallback_reason: str | None
    cache_hit: bool = False


@dataclass(frozen=True)
class Resolution:
    chosen: str
    propensities: Mapping[str, Fraction]   # every option, sums to exactly 1
    mode: str
    policy_id: str
    served_by: str                         # "rules" | "candidate"
    advice: Advice | None                  # the candidate's Advice in canary/promoted, else None
    shadow: tuple[Consult, ...]            # shadow mode: the candidate's consult, never acted on
    fallback_reason: str | None
    state_hash: str
    now: float
    cache_hit: bool = False


def _options(options: Sequence[str], rule_default: str) -> tuple[str, ...]:
    opts = tuple(options)
    if not opts or any(type(o) is not str or not o for o in opts) or len(set(opts)) != len(opts):
        raise ValueError("options are distinct non-empty strings")
    if rule_default != opts[0]:
        raise ValueError("options are in rule-ranking order: the rule default comes first")
    return opts


def _has_budget(budget: object) -> bool:
    return type(budget) is int and budget > 0


def _consult(name: str, backends, state: Mapping, question: Question, options: tuple, policy: Policy,
             budget, cache: AdviceCache | None, state_hash: str, clock: Callable[[], float]) -> Consult:
    if not _has_budget(budget):
        return Consult(name, None, None, "budget")                 # the backend is not called
    try:
        backend = RULES if name == RULES.name else backends.get(name)
    except Exception:
        backend = None
    if backend is None:
        return Consult(name, None, None, "error")
    use_cache = cache is not None and backend is not RULES
    key = cache_key(question, state_hash, options, policy.policy_id, name) if use_cache else ""
    advice = cache.get(key) if use_cache else None
    hit = advice is not None
    if not hit:
        start = clock()
        try:
            advice = backend.advise(state, question, options)
        except Exception:
            return Consult(name, None, None, "error")
        if clock() - start > policy.timeout_ms / 1000:
            return Consult(name, None, None, "timeout")
        if type(advice) is not Advice:
            return Consult(name, None, None, "invalid")
        if use_cache:
            cache.put(key, advice)
    choice, reason = check(advice, options, min_confidence=policy.min_confidence)
    return Consult(name, advice, choice, reason, hit)


def resolve(question: Question, state: Mapping, options: Sequence[str], rule_default: str, *, policy: Policy,
            backends: Mapping, now: float, budget: int, decision_id: str | None = None,
            cache: AdviceCache | None = None, clock: Callable[[], float] | None = None,
            role: str | None = None) -> Resolution:
    """Resolve one decision (section 4).

    ``options``: the filtered set in rule-ranking order, ``rule_default`` first. ``policy``: from
    ``load_policy`` or ``rules_policy`` only. ``backends``: name → ``DecisionBackend``. ``now``: the
    caller's timestamp, passed through for the recorder. ``budget``: tokens left this month for
    non-rules backends (an int; 0 or anything else → ``budget``, backend not called).
    ``decision_id``: needed in canary and promoted (the keyed draw). In those modes the candidate is
    consulted on every decision, also when the draw gives it to the rules: its checked choice is the
    ``q`` of the logged propensities. ``role``: the role the decision is for (``pick.role``); an acting
    mode runs only if it is the role the policy was loaded for and ``rules.allowed_modes`` allows it,
    else the rules act with ``policy_unreadable``.

    Raises ``TypeError``/``ValueError`` for bad arguments, including a ``state`` that is not JSON (a
    NaN, a non-string key, an object), in every mode, rules included: callers guard the call."""
    if not isinstance(question, Question):
        raise TypeError("question must be a Question")
    opts = _options(options, rule_default)
    if type(policy) is not Policy or not policy.sealed():
        raise TypeError("policy must come from rules_policy() or load_policy()")
    if role is not None and type(role) is not str:
        raise TypeError("role must be a string or None")
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError("now must be a finite timestamp")
    raw = state_bytes(state)
    s_hash = hashlib.sha256(raw).hexdigest()
    if policy.decision_type != question.decision_type or policy.question_version != question.version:
        policy = rules_policy(question, "policy_unreadable", role=role)
    elif policy.mode in ACTING_MODES and (policy.role != role
                                          or policy.mode not in rules.allowed_modes(question.decision_type, role)):
        policy = rules_policy(question, "policy_unreadable", role=role)
    mode, rd = policy.mode, opts[0]

    def result(chosen, served_by, choice=None, advice=None, shadow=(), reason=None, hit=False):
        props = propensities(mode, opts, rd, choice, canary_fraction=policy.canary_fraction,
                             holdout_fraction=policy.holdout_fraction)
        return Resolution(chosen=chosen, propensities=MappingProxyType(props), mode=mode,
                          policy_id=policy.policy_id, served_by=served_by, advice=advice, shadow=tuple(shadow),
                          fallback_reason=reason, state_hash=s_hash, now=float(now), cache_hit=hit)

    if mode == "rules":
        return result(rd, "rules", reason=policy.fallback_reason)
    if mode in ACTING_MODES and not isinstance(decision_id, str):
        raise ValueError(f"mode {mode} needs the decision_id for the keyed draw")
    clock = time.monotonic if clock is None else clock
    consult = _consult(policy.backend or "", backends, json.loads(raw), question, opts, policy, budget, cache,
                       s_hash, clock)
    if mode == "shadow":                       # logged, never acted on; a failure changes nothing
        return result(rd, "rules", shadow=(consult,))
    if consult.choice is None:
        return result(rd, "rules", advice=consult.advice, reason=consult.fallback_reason, hit=consult.cache_hit)
    u = draw(policy.key, decision_id)
    serves = u < policy.canary_fraction if mode == "canary" else u >= policy.holdout_fraction
    chosen = consult.choice if serves else rd
    return result(chosen, "candidate" if serves else "rules", choice=consult.choice, advice=consult.advice,
                  hit=consult.cache_hit)
