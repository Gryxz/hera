"""SEC.1: authority isolation (docs/DECISIONS.md section 7, README rule 5).

Two static rules over the source tree, read with ``ast`` (nothing is imported):

1. Advice code (``decide/``, ``inference/``, ``learn/`` when present) imports nothing from ``privacy/``, ``oracle/``
   or ``experiments/promotion``, nor the ``experiments`` package root (it re-exports ``promotion.decide``). For
   ``privacy/`` and ``oracle/`` this reads each advice file's own imports only, not everything reachable:
   ``inference/adapters/openai.py`` reaches ``privacy.gateway`` through ``providers`` (the gateway is the only way
   out of the machine, rule 3), and ``decide/core.py`` reaches ``oracle.model`` through ``interfaces``. This test
   says nothing about what those reachable modules let a caller do.

   Ledger (SEC.1b): ``decide/`` imports from ``experiments`` only ``experiments.read`` (``incumbent``, ``usable``),
   and the rule is transitive for ``experiments.records`` and ``experiments.promotion``: no import chain from
   ``decide/`` reaches either. The chain follows every import edge below through the whole tree, plus the package
   ``__init__`` each imported module runs. ``experiments/__init__.py`` re-exports lazily (its ``_LAZY`` table), so
   running it as the parent of ``experiments.read`` loads neither module; an import of the package root itself
   (``from hera.experiments import decide``) counts as reaching every submodule ``_LAZY`` names. A second check
   imports ``hera.decide`` in a fresh process: neither module is loaded at all, and walking what its modules hold
   (module attributes, and the modules of the functions, classes and objects they hold) finds neither, nor the
   package root. A third pins what ``decide/`` uses of ``experiments.read``: ``incumbent`` and ``usable`` only.
2. Authority code (``privacy/``, ``oracle/``) imports no model, decision or learning module. This rule is
   default-deny and transitive: outside its own package each may import only ``AUTHORITY_ALLOWED``, and the whole
   import closure of the package must stay inside its own package plus that list.

Import forms read: ``import a.b``, ``from a import b``, relative ``from .. import x``, imports nested in functions or
``TYPE_CHECKING`` blocks, ``hera.x.y`` attribute chains, and any string literal shaped like a hera module path
(absolute ``hera.x`` or relative ``.x``), which covers ``importlib.import_module("...")``, ``__import__("...")``
and fixed module tables such as ``inference/adapters.ADAPTER_MODULES``.

The detector is tested on planted bad imports in a copy of the tree, one or more cases per rule.
"""
from __future__ import annotations

import ast
import functools
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import hera

SRC = Path(hera.__file__).resolve().parent

# Rule 1 -------------------------------------------------------------------------------------------------------------
ADVICE_PACKAGES = ("decide", "inference", "learn")         # learn/ is checked when it exists
ADVICE_FORBIDDEN_PREFIXES = ("hera.privacy", "hera.oracle", "hera.experiments.promotion")
# ``hera.experiments`` itself re-exports ``promotion.decide`` and ``rollback_due``; importing names from the package
# root is refused (decide/ is further limited to ``LEDGER_READ`` below).
ADVICE_FORBIDDEN_EXACT = ("hera.experiments",)

# Rule 1, ledger (SEC.1b) ------------------------------------------------------------------------------------------
LEDGER_READ_PACKAGES = ("decide",)                     # advice packages held to the read-only ledger accessor
LEDGER_READ = ("hera.experiments.read",)               # the only experiments module they may import
LEDGER_UNREACHABLE = ("hera.experiments.records", "hera.experiments.promotion")   # by any import chain
LEDGER_READ_NAMES = {"incumbent", "output_hash", "usable"}   # all that decide/ uses of experiments.read (all read-only)
LAZY_ROOT = "hera.experiments"                         # re-exports lazily: see `_lazy_targets`

# Rule 2 -------------------------------------------------------------------------------------------------------------
AUTHORITY_PACKAGES = ("privacy", "oracle")
# Everything outside its own package that privacy/ or oracle/ may import. Only entries in use today; each was read
# and imports nothing beyond this list.
AUTHORITY_ALLOWED = (
    "hera",            # the package root: executed by every hera import, holds only __version__
    "hera.types",      # shared dataclasses and enums (Label, Grant, Receipt, Verdict, CheckStatus); stdlib only
    "hera.paths",      # HERA_HOME layout (README rule 2), used by oracle/checkstore.py; stdlib only
    "hera.workspace",  # task repo and check-id helpers (TaskRepo, _check_id, _rm_tree) for oracle; imports paths
    "hera.sandbox",    # the process sandbox oracle runs checks in; imports paths
    "hera.compat",     # platform shims used by oracle/verify.py; imports sandbox lazily
)
# Named model, decision and learning modules: refused outright, also as a cross-check on the allow-list.
AUTHORITY_FORBIDDEN = (
    "hera.decide",       # advice and decision core
    "hera.inference",    # model jobs, router, adapters
    "hera.learn",        # learning (when present)
    "hera.train",        # training (when present)
    "hera.providers",    # model providers
    "hera.agent",        # the model-driven agent loop and routing policy
    "hera.modelhost",    # local model host
    "hera.decisions",    # decision log recorder
    "hera.experiments",  # experiment ledger and promotion
    "hera.dataset",      # training dataset export
    "hera.trajectory",   # model trajectories and teacher reviews
    "hera.lessons",      # harness-learning lessons store
    "hera.report",       # learning ledger report
    "hera.dacp",         # training coordination: never imported by privacy/ or oracle/
)

_ABS_RE = re.compile(r"hera(\.[A-Za-z_]\w*)*")
_REL_RE = re.compile(r"\.+[A-Za-z_]\w*(\.[A-Za-z_]\w*)*")


def _under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def _module_parts(path: Path, root: Path) -> list[str]:
    rel = path.relative_to(root).with_suffix("")
    parts = ["hera", *rel.parts]
    return parts[:-1] if parts[-1] == "__init__" else parts


@functools.lru_cache(maxsize=None)
def _module_set(root: Path) -> frozenset[str]:
    """Names of every module in the tree. Cleared at the start of each check: a test may plant new files."""
    return frozenset(".".join(_module_parts(p, root)) for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _is_module(name: str, root: Path) -> bool:
    return name in _module_set(root)


def _resolve_relative(text: str, anchor: list[str]) -> str | None:
    level = len(text) - len(text.lstrip("."))
    if level > len(anchor):
        return None
    return ".".join(anchor[:len(anchor) - level + 1] + [text[level:]])


_IMPORT_CALLS = {"import_module", "__import__", "resolve_name", "find_spec"}


def _call_name(node: ast.Call) -> str:
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _edges(path: Path, root: Path, any_string: bool = True) -> set[str]:
    """Every hera module name ``path`` may load, as written (not checked to exist).

    With ``any_string`` every string literal shaped like a module path counts (strict: used on the packages the
    rules are about). Without it, a relative string counts only as the first argument of an import call: the
    transitive graph runs over the whole tree, where file suffixes such as ".config" are not imports."""
    return set(_edges_of(path.relative_to(root).parts, path.read_text(encoding="utf-8"), any_string,
                         _module_set(root)))


@functools.lru_cache(maxsize=None)
def _edges_of(rel: tuple[str, ...], source: str, any_string: bool, modules: frozenset[str]) -> frozenset[str]:
    """``_edges`` by file position and content, so each tree copy in the detector tests reuses the parse."""
    package = ["hera", *rel[:-1]]
    module = package if rel[-1] == "__init__.py" else [*package, rel[-1][:-3]]
    out: set[str] = set()
    tree = ast.parse(source)
    inner_attrs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    import_args = {id(n.args[0]) for n in ast.walk(tree)
                   if isinstance(n, ast.Call) and n.args and _call_name(n) in _IMPORT_CALLS}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level > len(package):
                    continue
                base = package[:len(package) - node.level + 1]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            for a in node.names:
                cand = f"{mod}.{a.name}"
                if a.name != "*" and cand in modules:
                    out.add(cand)
                else:                                    # a name defined in (or re-exported by) ``mod``
                    out.add(mod)
                    if a.name != "*":
                        out.add(cand)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if _ABS_RE.fullmatch(text):
                out.add(text)
            elif _REL_RE.fullmatch(text) and (any_string or id(node) in import_args):
                # importlib.import_module(".x", __name__ or __package__): either anchor
                out |= {r for r in (_resolve_relative(text, package), _resolve_relative(text, module)) if r}
        elif isinstance(node, ast.Attribute) and id(node) not in inner_attrs:
            chain = []
            cur: ast.AST = node
            while isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name) and cur.id == "hera":
                out.add(".".join(["hera", *reversed(chain)]))
    return frozenset(m for m in out if _under(m, "hera"))


def _files(root: Path, pkg: str) -> list[Path]:
    d = root / pkg
    return sorted(p for p in d.rglob("*.py") if "__pycache__" not in p.parts) if d.is_dir() else []


def _normalise(name: str, root: Path) -> str:
    """The longest prefix of ``name`` that is a module in the tree (``hera.types.Label`` -> ``hera.types``)."""
    parts = name.split(".")
    while len(parts) > 1 and not _is_module(".".join(parts), root):
        parts.pop()
    return ".".join(parts)


def _lazy_targets(root: Path) -> set[str]:
    """The submodules ``experiments/__init__.py`` loads on first use of a re-exported name (its ``_LAZY`` table)."""
    p = root / "experiments" / "__init__.py"
    if not p.exists():
        return set()
    for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_LAZY" for t in node.targets):
            return {f"{LAZY_ROOT}.{sub}" for sub in ast.literal_eval(node.value).values()}
    return set()


def _graph(root: Path) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    lazy = _lazy_targets(root)
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        name = ".".join(_module_parts(p, root))
        graph[name] = {_normalise(e, root) for e in _edges(p, root, any_string=False)}
        if LAZY_ROOT in graph[name] and name != LAZY_ROOT:   # the root imported itself: every lazy re-export
            graph[name] |= lazy
    return graph


def _closure(start: set[str], graph: dict[str, set[str]]) -> set[str]:
    """Every module ``start`` loads."""
    seen: set[str] = set()
    todo = list(start)
    while todo:
        m = todo.pop()
        parts = m.split(".")
        for i in range(1, len(parts) + 1):           # importing a.b.c also runs a and a.b
            p = ".".join(parts[:i])
            if p not in seen:
                seen.add(p)
                todo.extend(graph.get(p, ()))
    return seen


def advice_violations(root: Path) -> dict[str, list[str]]:
    _module_set.cache_clear()
    found = {}
    for pkg in ADVICE_PACKAGES:
        for p in _files(root, pkg):
            bad = sorted(m for m in _edges(p, root)
                         if any(_under(m, f) for f in ADVICE_FORBIDDEN_PREFIXES) or m in ADVICE_FORBIDDEN_EXACT)
            if pkg in LEDGER_READ_PACKAGES:
                bad += sorted(m for m in _edges(p, root)
                              if _under(m, "hera.experiments") and m not in ADVICE_FORBIDDEN_EXACT and m not in bad
                              and not any(_under(m, r) for r in LEDGER_READ))
            if bad:
                found[str(p.relative_to(root))] = sorted(bad)
    graph = _graph(root)
    for pkg in LEDGER_READ_PACKAGES:
        reached = ledger_reach(root, pkg, graph)
        leaked = sorted(m for m in reached if any(_under(m, u) for u in LEDGER_UNREACHABLE))
        if leaked:
            found[f"closure of {pkg}/"] = leaked
    return found


def ledger_reach(root: Path, pkg: str, graph: dict[str, set[str]] | None = None) -> set[str]:
    """The import closure of ``pkg`` used by the ledger rule."""
    graph = _graph(root) if graph is None else graph
    return _closure({".".join(_module_parts(p, root)) for p in _files(root, pkg)}, graph)


def authority_violations(root: Path) -> dict[str, list[str]]:
    _module_set.cache_clear()
    found: dict[str, list[str]] = {}
    graph = _graph(root)
    for pkg in AUTHORITY_PACKAGES:
        own = f"hera.{pkg}"
        allowed = (own, *AUTHORITY_ALLOWED)
        for p in _files(root, pkg):
            raw = _edges(p, root)
            bad = {m for m in raw if any(_under(m, f) for f in AUTHORITY_FORBIDDEN)}
            bad |= {m for m in (_normalise(e, root) for e in raw)
                    if not any(_under(m, a) if a != "hera" else m == "hera" for a in allowed)}
            if bad:
                found[str(p.relative_to(root))] = sorted(bad)
        start = {".".join(_module_parts(p, root)) for p in _files(root, pkg)}
        reach = _closure(start, graph)
        leaked = sorted(m for m in reach
                        if not any(_under(m, a) if a != "hera" else m == "hera" for a in allowed))
        if leaked:
            found[f"closure of {pkg}/"] = leaked
    return found


# --- the rules on the current tree ----------------------------------------------------------------------------------

def test_advice_packages_import_nothing_from_privacy_oracle_or_promotion():
    assert _files(SRC, "decide") and _files(SRC, "inference"), "advice packages not found: the check would be vacuous"
    assert advice_violations(SRC) == {}


def test_decide_reaches_the_ledger_only_through_the_read_accessor():
    _module_set.cache_clear()
    assert _files(SRC, "decide") and _is_module("hera.experiments.read", SRC)
    reach = ledger_reach(SRC, "decide")
    assert "hera.experiments.read" in reach, "decide/ no longer reads the ledger: the check would be vacuous"
    assert not any(_under(m, u) for m in reach for u in LEDGER_UNREACHABLE)
    # the read accessor imports experiments.store only (and nothing else from hera)
    edges = {_normalise(e, SRC) for e in _edges(SRC / "experiments" / "read.py", SRC)}
    assert edges == {"hera.experiments.store"}, edges


def test_the_package_root_runs_without_loading_records_or_promotion():
    # experiments/__init__.py runs as the parent of experiments.read and is followed like any other module: its own
    # run loads neither; an import of the root itself still counts as reaching every lazy re-export.
    _module_set.cache_clear()
    graph = _graph(SRC)
    assert "hera.experiments" in ledger_reach(SRC, "decide", graph)            # the parent run is followed
    assert not graph["hera.experiments"] & {*LEDGER_UNREACHABLE}, graph["hera.experiments"]
    assert _lazy_targets(SRC) >= {*LEDGER_UNREACHABLE}


def test_decide_uses_only_incumbent_and_usable_from_the_read_accessor():
    used: dict[str, set[str]] = {}
    for p in _files(SRC, "decide"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = ("." * node.level) + (node.module or "")
                if mod in ("..experiments", "hera.experiments"):
                    aliases |= {a.asname or a.name for a in node.names if a.name == "read"}
                elif mod in ("..experiments.read", "hera.experiments.read"):
                    used.setdefault(str(p.relative_to(SRC)), set()).update(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                assert not any(_under(a.name, "hera.experiments") for a in node.names), (p, ast.dump(node))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
                used.setdefault(str(p.relative_to(SRC)), set()).add(node.attr)
            elif isinstance(node, ast.Name) and node.id in aliases and not isinstance(node.ctx, ast.Store):
                parents = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.value is node]
                assert parents, f"{p.name}: the read module is used as a value, not as read.<name>"
    assert used, "decide/ no longer reads the ledger: the check would be vacuous"
    assert set().union(*used.values()) == LEDGER_READ_NAMES, used


_WALK = """
import json, sys, types
import hera.decide
todo = [m for n, m in list(sys.modules.items()) if n == "hera.decide" or n.startswith("hera.decide.")]
seen = set()
while todo:
    mod = todo.pop()
    if mod.__name__ in seen:
        continue
    seen.add(mod.__name__)
    for v in list(vars(mod).values()):
        try:
            name = v.__name__ if isinstance(v, types.ModuleType) else getattr(v, "__module__", None)
        except Exception:
            continue
        if isinstance(name, str) and (name == "hera" or name.startswith("hera.")) and name in sys.modules:
            todo.append(sys.modules[name])
print(json.dumps({"reach": sorted(seen), "loaded": sorted(sys.modules)}))
"""


def test_loaded_decide_modules_hold_nothing_from_records_or_promotion():
    out = subprocess.run([sys.executable, "-c", _WALK], capture_output=True, text=True, timeout=120, check=True)
    result = json.loads(out.stdout)
    reach = set(result["reach"])
    assert {"hera.decide.core", "hera.experiments.read"} <= reach, reach       # the walk saw the ledger read
    assert not set(result["loaded"]) & {*LEDGER_UNREACHABLE}, result["loaded"]  # not even loaded (lazy root)
    assert not reach & {"hera", "hera.experiments", *LEDGER_UNREACHABLE}, sorted(reach)


def test_privacy_and_oracle_import_no_model_decision_or_learning_module():
    assert _files(SRC, "privacy") and _files(SRC, "oracle")
    assert authority_violations(SRC) == {}


def test_the_authority_allow_list_is_what_exists_and_is_used():
    _module_set.cache_clear()
    graph = _graph(SRC)
    reach = set()
    for pkg in AUTHORITY_PACKAGES:
        reach |= _closure({".".join(_module_parts(p, SRC)) for p in _files(SRC, pkg)}, graph)
    for entry in AUTHORITY_ALLOWED:
        assert _is_module(entry, SRC), entry
        assert entry in reach, f"{entry} is allow-listed but no longer imported: remove it"
        assert not any(_under(entry, f) for f in AUTHORITY_FORBIDDEN), entry


# --- the detector on planted bad imports ----------------------------------------------------------------------------

@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "hera"
    shutil.copytree(SRC, root, ignore=shutil.ignore_patterns("__pycache__"))
    assert advice_violations(root) == {} and authority_violations(root) == {}   # the copy starts clean
    return root


def _plant(root: Path, rel: str, code: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.parent != root and not (p.parent / "__init__.py").exists():
        (p.parent / "__init__.py").write_text("")
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    p.write_text(old + "\n" + code + "\n", encoding="utf-8")


ADVICE_CASES = [
    ("decide/core.py", "from ..privacy import gate"),
    ("decide/rules.py", "from .. import oracle"),
    ("decide/core.py", "from ..oracle.verdict import verdict"),
    ("inference/router.py", "import hera.experiments.promotion"),
    ("inference/router.py", "from ..experiments import promotion"),
    ("inference/router.py", "from ..experiments import decide as promote"),      # re-export from the package root
    ("decide/core.py", "def f():\n    from ..privacy.gateway import Gateway\n    return Gateway"),
    ("decide/core.py", "import importlib\nimportlib.import_module('hera.oracle.verdict')"),
    ("decide/core.py", "__import__('hera.privacy.gateway')"),
    ("inference/adapters/__init__.py", "ADAPTER_MODULES['x'] = '...privacy.gate'"),
    ("inference/router.py", "import importlib\nimportlib.import_module('..oracle', __package__)"),
    ("decide/core.py", "import hera\nhera.experiments.promotion.decide"),
    ("learn/__init__.py", "from ..oracle import verdict"),                        # learn/ counts once it exists
    ("learn/fit.py", "from ..experiments.promotion import decide"),
]


@pytest.mark.parametrize("rel,code", ADVICE_CASES)
def test_rule_1_detector_catches_a_planted_import(tree, rel, code):
    _plant(tree, rel, code)
    # a decide/ import of promotion is also a chain: the closure key comes with it
    assert [k for k in advice_violations(tree) if not k.startswith("closure of ")] == [rel]


LEDGER_DIRECT_CASES = [
    ("decide/rules.py", "from ..experiments import store"),                      # not the read accessor
    ("decide/core.py", "def f():\n    import hera.experiments.store"),
]


@pytest.mark.parametrize("rel,code", LEDGER_DIRECT_CASES)
def test_rule_1_ledger_detector_catches_a_direct_import_other_than_read(tree, rel, code):
    _plant(tree, rel, code)
    assert list(advice_violations(tree)) == [rel]


LEDGER_CHAIN_CASES = [
    ("decide/core.py", "from ..experiments import records", "decide/core.py"),     # direct, and the chain
    ("experiments/read.py", "from . import records", None),                       # through the accessor
    ("experiments/store.py", "def f():\n    from .promotion import decide", None),  # one more hop
    ("types.py", "from .experiments.records import incumbent", None),             # decide -> interfaces -> types
    ("oracle/__init__.py", "from ..experiments import promotion", None),           # a parent run that is followed
    ("__init__.py", "import importlib\nimportlib.import_module('hera.experiments.records')", None),
    ("types.py", "from .experiments import add_decision", None),                  # a lazy name from the root
]


@pytest.mark.parametrize("rel,code,direct", LEDGER_CHAIN_CASES)
def test_rule_1_ledger_detector_catches_a_planted_chain(tree, rel, code, direct):
    _plant(tree, rel, code)
    found = advice_violations(tree)
    assert "closure of decide/" in found, found
    assert [k for k in found if k != "closure of decide/"] == ([direct] if direct else [])


AUTHORITY_CASES = [
    ("privacy/gate.py", "from ..decide import core", "privacy/gate.py"),
    ("oracle/verdict.py", "from .. import inference", "oracle/verdict.py"),
    ("oracle/verify.py", "import hera.providers.base", "oracle/verify.py"),
    ("privacy/policy.py", "import importlib\nimportlib.import_module('hera.agent.policy')", "privacy/policy.py"),
    ("oracle/adapters/__init__.py", "__import__('hera.modelhost')", "oracle/adapters/__init__.py"),
    ("privacy/scanners/pii.py", "def f():\n    from ...experiments import promotion", "privacy/scanners/pii.py"),
    ("oracle/model.py", "from ..learn import x", "oracle/model.py"),
    ("privacy/labels.py", "from .. import ledger", "privacy/labels.py"),                # not on the allow-list
    ("workspace.py", "from .decide import core", "closure of oracle/"),               # via an allowed module
]


@pytest.mark.parametrize("rel,code,where", AUTHORITY_CASES)
def test_rule_2_detector_catches_a_planted_import(tree, rel, code, where):
    _plant(tree, rel, code)
    found = authority_violations(tree)
    assert where in found, found
