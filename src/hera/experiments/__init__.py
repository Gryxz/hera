"""Experiment ledger (docs/EXPERIMENTS.md). Imports nothing from ``providers`` or ``agent``.

The package names below are lazy re-exports (SEC.1b): each is loaded from its submodule on first use
(``hera.experiments.decide``, ``from hera.experiments import usable``), so importing a submodule such as
``experiments.read`` runs this file without loading ``records`` or ``promotion``. ``_LAZY`` maps each
name to its submodule; tests/test_authority_isolation.py reads it, and counts an import of this package
root itself as reaching every module it names."""
from __future__ import annotations

import importlib

_LAZY = {
    "DEFAULTS": "promotion", "RULES": "promotion", "Decision": "promotion", "Evidence": "promotion",
    "Thresholds": "promotion", "decide": "promotion", "rollback_due": "promotion",
    "add_contribution": "records", "add_decision": "records", "add_evaluation": "records",
    "contributions": "records", "decisions": "records", "disputed_tasks": "records", "evaluations": "records",
    "heldout_tasks": "records", "incumbent": "records", "newest_per_task": "records", "usable": "records",
    "LedgerError": "store",
}

__all__ = ["DEFAULTS", "Decision", "Evidence", "LedgerError", "RULES", "Thresholds", "add_contribution",
           "add_decision", "add_evaluation", "contributions", "decide", "decisions", "disputed_tasks",
           "evaluations", "heldout_tasks", "incumbent", "newest_per_task", "rollback_due", "usable"]


def __getattr__(name: str):
    sub = _LAZY.get(name)
    if sub is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{sub}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY))
