"""The rules backend, the advisability table (docs/DECISIONS.md sections 4 and 6) and the measured
routing rule table (W5.A2; docs/EXPERIMENTS.md section 10).

The rules are what HERA does today: the caller passes the filtered options in rule-ranking order,
so the rule default is the first option.

The measured routing table sets a few ladder thresholds (``agent.policy.Rules`` fields, named in
``ROUTING_ROWS``) from the rates of ``report.summary``. ``measured_rules``, ``routing_table``,
``table_bytes`` and ``parse_routing_table`` are pure (no ledger, clock or environment); a rate with
fewer than ``SMALL_N`` observations (the report's ``n<5`` rule) leaves its fields at today's value.
A table changes nothing until it is the output of the incumbent of ``routing:stage-a``, which only
a ``human:`` or ``rule:`` actor can promote through ``experiments.promotion``. ``load_routing_table``
is the one ledger reader here: it reads the incumbent through ``experiments.read`` only (``incumbent``,
``output_hash``, ``usable``) and runs no SQL, like ``core.load_policy``, and imports nothing from
``experiments.promotion`` or ``experiments.records``.

W5.A2b hardening: promotion alone is not enough. The incumbent must be of kind ``routing`` or
``baseline`` (``ROUTING_KINDS``, checked by ``read.usable``; a ``prompt`` experiment promoted at
``routing:stage-a`` sets no rule) and the table artifact must be indexed with a label
(``artifacts.index``; an unindexed object is unlabelled). Anything else runs today's rules.

W5.A2c: the table must also be what its evidence recomputes to. The incumbent's single ``report``
input link is read back and ``table_from_report`` (the computation that made the table) must give the
table's bytes exactly, so planted or forged evidence is refused; and the table's label must be exactly
``derived_class`` of the report's (the strictest input class, as ``privacy.labels.derive`` labels a
derivation), so a table cannot carry a looser or a different class than the report it came from.

A task's table is fixed by its first run and recorded in its routing event (agent/orchestrator.py),
so a rollback of ``routing:stage-a`` reaches only tasks started after it: a started task replays its
log under the rules it ran under, or its recomputed decisions would differ from what it did. On
continue the recorded table is re-validated (``valid_recorded_table``, pure); a recorded table that
is not one this module could have produced runs today's rules.
"""
from __future__ import annotations

import json
import sqlite3
from fractions import Fraction
from typing import Mapping, Sequence

from ..artifacts import index
from ..experiments import read
from ..interfaces import Advice, Question
from ..types import RepoClass

MODES = ("rules", "shadow", "canary", "promoted")
ACTING_MODES = ("canary", "promoted")       # modes in which a candidate's advice can be acted on

# section 6: decision types whose options a candidate may reorder (canary/promoted allowed)
DECISION_TYPES = ("route.impl", "pick.role", "ladder.step")
ADVISABLE = frozenset({"route.impl", "pick.role"})
# pick.role is advisable only for these worker roles (orchestrator.select_roles at 1c4ac09). Any
# other role, a judge or verifier role included, is rules/shadow only, so advice never picks who
# issues verdicts (default-deny: a new role stays shadow-only until it is listed here).
ADVISABLE_ROLES = frozenset({"default", "default_alt", "strong", "local"})


def rules_policy_id(decision_type: str, version: int) -> str:
    return f"rules:{decision_type}/{version}"


def allowed_modes(decision_type: str, role: str | None = None) -> tuple[str, ...]:
    """Modes the decision type may run in. Unknown types, ``ladder.step`` and ``pick.role`` of a role
    not in ``ADVISABLE_ROLES`` (or with no role given) are ``rules``/``shadow`` only."""
    if decision_type not in ADVISABLE:
        return ("rules", "shadow")
    if decision_type == "pick.role" and role not in ADVISABLE_ROLES:
        return ("rules", "shadow")
    return MODES


def rule_default(options: Sequence[str]) -> str:
    """The option today's rules pick: the first of the filtered set in rule-ranking order."""
    if not options:
        raise ValueError("the filtered set is empty")
    return options[0]


class RulesBackend:
    """Puts probability 1 on the rule default. Never cached, never budgeted, never fails."""
    name = "rules"

    def advise(self, state: Mapping, question: Question, options: Sequence[str]) -> Advice:
        return Advice(probs={rule_default(options): Fraction(1)}, abstain=False, backend=self.name)


RULES = RulesBackend()


# -- measured routing rule table (W5.A2) -----------------------------------------------------------
ROUTING_TARGET = "routing:stage-a"          # docs/EXPERIMENTS.md section 10
ROUTING_FORMAT = "hera-routing-table/1"
ROUTING_LINK = "rules"                      # name of the incumbent experiment's output link
REPORT_LINK = "report"                      # name of its input link: the report the table is computed from
ROUTING_KINDS = ("routing", "baseline")     # experiment kinds whose output may set the routing rules
FALLBACK = "unreadable"                     # the one fallback_reason of a table that runs today's rules
SMALL_N = 5                                 # report.SMALL_N: below this a rate changes nothing (test)
MAX_TABLE_BYTES = 4096

# One row per measured field: (Rules field, rate key, today's value, low, value below low, high,
# value at or above high). The rate key names a rate of ``report.summary`` by its path ("a.b" is
# summary["a"]["b"], a ``report.rate`` dict); between low and high the field keeps today's value.
# Today's values are ``agent.policy.Rules()`` (test); ``RecoveryLimits.max_retries`` still caps
# every retry count, so a table can never retry more than the owner's hard limit.
ROUTING_ROWS = (
    # retries that succeeded / verified retries: rarely → go to a fresh candidate at once;
    # mostly → allow one more retry of the same candidate
    ("retries_fresh", "retries.success_rate", 1, Fraction(1, 5), 0, Fraction(3, 5), 2),
    ("retries_after_diagnosis", "retries.success_rate", 1, Fraction(1, 5), 0, Fraction(3, 5), 2),
)
ROUTING_FIELDS = tuple(sorted(r[0] for r in ROUTING_ROWS))
ROUTING_RATES = tuple(sorted({r[1] for r in ROUTING_ROWS}))
_TABLE_KEYS = frozenset({"format", "min_n", "evidence", "rules"})


def _counts(value: object, key: str) -> tuple[int, int]:
    if not isinstance(value, Mapping) or type(value.get("num")) is not int or type(value.get("den")) is not int:
        raise ValueError(f"{key} must hold integer num and den")
    num, den = value["num"], value["den"]
    if not 0 <= num <= den:
        raise ValueError(f"{key} must have 0 <= num <= den")
    return num, den


def rate_evidence(summary: Mapping) -> dict:
    """The counts of every rate the table reads, from a ``report.summary`` document (pure). Only the
    integer ``num`` and ``den`` are read, never the float ``rate``."""
    out = {}
    for key in ROUTING_RATES:
        node: object = summary
        for part in key.split("."):
            if not isinstance(node, Mapping) or part not in node:
                raise ValueError(f"the report summary has no rate {key}")
            node = node[part]
        num, den = _counts(node, key)
        out[key] = {"num": num, "den": den}
    return out


def measured_rules(evidence: Mapping) -> dict:
    """``{Rules field: value}`` for every row of ``ROUTING_ROWS`` (pure, exact arithmetic). A rate with
    fewer than ``SMALL_N`` observations gives today's value."""
    out = {}
    for name, key, today, low, below, high, above in ROUTING_ROWS:
        num, den = _counts(evidence.get(key) if isinstance(evidence, Mapping) else None, key)
        if den < SMALL_N:
            out[name] = today
            continue
        r = Fraction(num, den)
        out[name] = below if r < low else above if r >= high else today
    return dict(sorted(out.items()))


def routing_table(summary: Mapping) -> dict:
    """The table document for a ``report.summary`` (pure; same summary, same document)."""
    evidence = rate_evidence(summary)
    return {"format": ROUTING_FORMAT, "min_n": SMALL_N, "evidence": evidence, "rules": measured_rules(evidence)}


def table_bytes(table: Mapping) -> bytes:
    """Canonical bytes of a table document: the artifact a ``routing`` experiment outputs."""
    return json.dumps(table, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _strict(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _no_float(text: str):
    raise ValueError("numbers in a routing table are integers")


def parse_routing_table(data: bytes) -> dict:
    """Strict reader of a ``hera-routing-table/1`` document (pure): exactly its keys, integer counts
    for exactly the rates in ``ROUTING_RATES``, and ``rules`` equal to ``measured_rules`` of that
    evidence, so a hand-edited value, or one below ``SMALL_N`` observations, is refused. Returns
    the rules. Raises ``ValueError``."""
    if not isinstance(data, bytes) or len(data) > MAX_TABLE_BYTES:
        raise ValueError(f"a routing table is at most {MAX_TABLE_BYTES} bytes")
    doc = json.loads(data.decode("utf-8"), parse_float=_no_float, parse_constant=_no_float,
                     object_pairs_hook=_strict)
    if not isinstance(doc, dict) or doc.keys() != _TABLE_KEYS:
        raise ValueError("a routing table has exactly the hera-routing-table/1 keys")
    if doc["format"] != ROUTING_FORMAT or type(doc["min_n"]) is not int or doc["min_n"] != SMALL_N:
        raise ValueError(f"not a {ROUTING_FORMAT} document with min_n {SMALL_N}")
    evidence = doc["evidence"]
    if not isinstance(evidence, dict) or sorted(evidence) != list(ROUTING_RATES) \
            or any(set(v) != {"num", "den"} for v in evidence.values() if isinstance(v, dict)):
        raise ValueError("the evidence holds exactly the table's rates")
    rules = doc["rules"]
    if not isinstance(rules, dict) or any(type(v) is not int for v in rules.values()) \
            or rules != measured_rules(evidence):
        raise ValueError("the rules are not the measured rules of the evidence")
    return dict(sorted(rules.items()))


def table_from_report(data: bytes) -> bytes:
    """The table bytes a ``hera report --json`` document recomputes to (pure, W5.A2c): ``table_bytes``
    of ``routing_table`` of its ``summary``, the computation that produced the table. Raises
    ``ValueError`` for anything that is not such a document."""
    if not isinstance(data, bytes):
        raise ValueError("a report is bytes")
    doc = json.loads(data.decode("utf-8"), object_pairs_hook=_strict)
    if not isinstance(doc, dict) or not isinstance(doc.get("summary"), dict):
        raise ValueError("not a report document with a summary")
    return table_bytes(routing_table(doc["summary"]))


def derived_class(classes: Sequence) -> RepoClass:
    """The class of an artifact computed from inputs of ``classes`` (pure): the strictest of them, as
    ``privacy.labels.derive`` labels a derivation; no inputs, or a class the index does not rank, raises."""
    if not classes or any(not isinstance(c, RepoClass) or c not in index.STRICTNESS for c in classes):
        raise ValueError("no ranked input class")
    return max(classes, key=index.STRICTNESS.__getitem__)


def _evidence_check(conn: sqlite3.Connection, table_hash: str):
    """The ``read.usable(derived=...)`` check of a table: its linked report is indexed with a label, the
    table's class is exactly the class derived from the report's, and the report recomputes to the
    table's bytes exactly (planted or forged evidence is refused)."""
    def check(report_hash: str, report: bytes, table: bytes) -> bool:
        if index.get(conn, report_hash) is None:         # unindexed report: unlabelled
            return False
        if index.label_of(conn, table_hash) != derived_class([index.label_of(conn, report_hash)]):
            return False
        return table_from_report(report) == table
    return check


def _reachable_rules() -> list[dict]:
    """Every ``rules`` value ``measured_rules`` can return (pure): per rate, fewer than ``SMALL_N``
    observations, or a rate at 0, 1, each band threshold and just below it (the bands are constant
    between thresholds, so these points reach every band)."""
    per_rate: list[list[dict]] = []
    for key in ROUTING_RATES:
        points = {Fraction(0), Fraction(1)}
        for _name, k, _today, low, _below, high, _above in ROUTING_ROWS:
            if k == key:
                points |= {low, high, max(Fraction(0), low - Fraction(1, 10**9)),
                           max(Fraction(0), high - Fraction(1, 10**9))}
        # exact counts for each point, scaled so that den >= SMALL_N
        evs = [{"num": 0, "den": 0}] + [{"num": p.numerator * SMALL_N, "den": p.denominator * SMALL_N}
                                        for p in sorted(points)]
        per_rate.append([{key: ev} for ev in evs])
    combos: list[dict] = [{}]
    for options in per_rate:
        combos = [{**c, **o} for c in combos for o in options]
    out: list[dict] = []
    for evidence in combos:
        rules_ = measured_rules(evidence)
        if rules_ not in out:
            out.append(rules_)
    return out


def recorded_table_problem(table: object) -> str | None:
    """Why a recorded routing table is not one ``load_routing_table`` could have returned (pure,
    W5.A2c), or None when it is: a table in force that ``valid_recorded_table`` accepts, or the fallback
    record ``{"experiment_id", "fallback_reason": "unreadable"}``. A fixed reason text, never record data."""
    if isinstance(table, Mapping) and set(table) == {"experiment_id", "fallback_reason"}:
        ok = table["fallback_reason"] == FALLBACK and (table["experiment_id"] is None or (
            isinstance(table["experiment_id"], str) and table["experiment_id"]))
        return None if ok else "malformed fallback record"
    if not isinstance(table, Mapping) or set(table) != {"experiment_id", "table_hash", "rules"}:
        return "not a routing table record"
    return None if valid_recorded_table(table) is not None else "rules or identifiers not producible"


def valid_recorded_table(table: object) -> dict | None:
    """Re-validate the routing table a task's routing event recorded (pure; W5.A2b). Returns the
    rules to run under: the recorded ``rules`` when the record is exactly what ``load_routing_table``
    returns for a table in force (``experiment_id``, a 64-hex ``table_hash`` and rules that
    ``measured_rules`` can produce), else ``None`` (today's rules). A recorded fallback, or anything
    malformed, is ``None``."""
    if not isinstance(table, Mapping) or set(table) != {"experiment_id", "table_hash", "rules"}:
        return None
    exp_id, table_hash, rules_ = table["experiment_id"], table["table_hash"], table["rules"]
    if not isinstance(exp_id, str) or not exp_id or not isinstance(table_hash, str) or len(table_hash) != 64 \
            or any(ch not in "0123456789abcdef" for ch in table_hash):
        return None
    if not isinstance(rules_, Mapping) or sorted(rules_) != list(ROUTING_FIELDS) \
            or any(type(v) is not int for v in rules_.values()):
        return None
    rules_ = dict(sorted(rules_.items()))
    return rules_ if rules_ in _reachable_rules() else None


def load_routing_table(conn: sqlite3.Connection, objects) -> dict | None:
    """The routing table in force, read from the ledger only. ``objects`` is the artifact store, or
    a callable returning it (called only when there is an incumbent).

    No incumbent of ``ROUTING_TARGET`` → ``None``: today's rules, nothing to record. Otherwise the
    incumbent must have exactly one output link named ``rules`` that ``read.usable`` accepts (the
    incumbent, of a kind in ``ROUTING_KINDS``, with a passed held-out evaluation), indexed with a
    label (an index row, not the unlabelled default of ``index.label_of``) of exactly the class
    derived from its single ``report`` input, which recomputes to its bytes (``_evidence_check``), and
    whose bytes ``parse_routing_table`` accepts: ``{"experiment_id", "table_hash", "rules"}``. Anything
    uncertain → ``{"experiment_id", "fallback_reason": "unreadable"}`` and today's rules. Never
    raises for a bad ledger or file."""
    try:
        exp_id = read.incumbent(conn, ROUTING_TARGET)
    except sqlite3.Error:
        return {"experiment_id": None, "fallback_reason": FALLBACK}
    if exp_id is None:
        return None
    try:
        table_hash = read.output_hash(conn, exp_id, ROUTING_LINK)
        if table_hash is None:
            raise ValueError("the incumbent has no single rules output")
        if index.get(conn, table_hash) is None:           # unindexed: unlabelled (most sensitive)
            raise ValueError("the rules output is not indexed with a label")
        index.label_of(conn, table_hash)                  # a class the index rules know, or raises
        store = objects() if callable(objects) else objects
        # W5.A2c: recomputed from the linked report, and labelled exactly the class derived from it
        if store is None or not read.usable(conn, table_hash, "routing", exp_id, objects=store, kinds=ROUTING_KINDS,
                                            derived=(REPORT_LINK, _evidence_check(conn, table_hash))):
            raise ValueError("the rules output is not usable")
        rules_ = parse_routing_table(store.get(table_hash))
    except Exception:                                  # default-deny: anything uncertain runs today's rules
        return {"experiment_id": exp_id, "fallback_reason": FALLBACK}
    return {"experiment_id": exp_id, "table_hash": table_hash, "rules": rules_}
