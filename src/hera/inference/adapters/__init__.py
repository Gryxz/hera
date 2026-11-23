"""Adapter registration (docs/INFERENCE.md section 7): a fixed table, not a plugin system.

Modules are imported lazily by these fixed names; one that is not built yet makes its adapter absent with
the reason ``not built``. No entry points and no module path from config.
"""
from __future__ import annotations

import importlib
import importlib.util

ADAPTER_MODULES = {"command": ".command", "llamacpp": ".llamacpp", "openai": ".openai"}
NOT_BUILT = "not built"


def load_adapters(table=None) -> tuple[dict, dict]:
    """Return ``(loaded, absent)``: adapter name -> module, and adapter name -> reason it is absent.

    Only a missing adapter module itself counts as ``not built``; any other import failure propagates."""
    table = ADAPTER_MODULES if table is None else table
    loaded: dict = {}
    absent: dict = {}
    for name, rel in table.items():
        full = importlib.util.resolve_name(rel, __name__)
        try:
            loaded[name] = importlib.import_module(full)
        except ModuleNotFoundError as e:
            if e.name != full:
                raise
            absent[name] = NOT_BUILT
    return loaded, absent


__all__ = ["ADAPTER_MODULES", "NOT_BUILT", "load_adapters"]
