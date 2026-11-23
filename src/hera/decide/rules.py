"""The rules backend and the advisability table (docs/DECISIONS.md sections 4 and 6).

The rules are what HERA does today: the caller passes the filtered options in rule-ranking order,
so the rule default is the first option. Nothing here reads a ledger, a clock or the environment.
"""
from __future__ import annotations

from fractions import Fraction
from typing import Mapping, Sequence

from ..interfaces import Advice, Question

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
