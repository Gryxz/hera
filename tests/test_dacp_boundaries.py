"""Import boundaries of src/hera/dacp (DACP milestone 1, ticket T01)."""
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
DACP = SRC / "dacp"

NETWORK = ("urllib", "http", "socket", "ssl", "requests", "httpx", "aiohttp")
THIRD_PARTY = ("mlx", "mlx_lm", "torch", "transformers", "peft", "numpy", "safetensors")
BACKENDS = {"trainer/mlx_backend.py", "trainer/torch_backend.py"}
PURE = ("records.py", "tensorfile.py", "seeds.py", "aggregate.py", "verify.py", "gate.py", "rounds.py",
        "eligibility.py", "sim.py")
PURE_FORBIDDEN = ("sqlite3", "subprocess", "time", "random", "secrets", "os", "hera.privacy.gateway")
PURE_ALLOWED = {"gate.py": ("hera.experiments.promotion",), "sim.py": ("hera.dhca.sim",)}


def _under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def _imported_modules(path: Path, root: Path) -> set[str]:
    """Absolute module names `path` imports (all scopes); `root` is the `hera` package directory."""
    package = ["hera", *path.relative_to(root).parent.parts]
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            mod = ".".join(base + ([node.module] if node.module else []))
            out.add(mod)
            out |= {f"{mod}.{a.name}" for a in node.names}
    return out


def _module_level_imports(path: Path, root: Path) -> set[str]:
    """Like `_imported_modules` but only statements outside any function body."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = ["hera", *path.relative_to(root).parent.parts]
    out: set[str] = set()

    def walk(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(child, ast.Import):
                out.update(a.name for a in child.names)
            elif isinstance(child, ast.ImportFrom):
                base = package[:len(package) - child.level + 1] if child.level else []
                out.add(".".join(base + ([child.module] if child.module else [])))
            walk(child)

    walk(tree)
    return out


def _offenders(root: Path, banned, *, only=None, allowed_in=None) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root / "dacp").as_posix() if (root / "dacp") in p.parents else p.name
        if only is not None and rel not in only:
            continue
        ok = (allowed_in or {}).get(rel, ())
        hits = sorted({m for m in _imported_modules(p, root)
                       if any(_under(m, b) for b in banned) and not any(_under(m, a) for a in ok)})
        if hits:
            found[rel] = hits
    return found


def test_dacp_imports_no_network_library():
    assert _offenders(SRC, NETWORK, only={p.relative_to(DACP).as_posix() for p in DACP.rglob("*.py")}) == {}


def test_dacp_does_not_import_hera_worker():
    assert _offenders(SRC, ("hera.worker",), only={p.relative_to(DACP).as_posix() for p in DACP.rglob("*.py")}) == {}


def test_third_party_names_only_in_backends():
    found = {}
    for p in sorted(DACP.rglob("*.py")):
        rel = p.relative_to(DACP).as_posix()
        names = _imported_modules(p, SRC) if rel not in BACKENDS else _module_level_imports(p, SRC)
        hits = sorted(m for m in names if any(_under(m, t) for t in THIRD_PARTY))
        if hits:
            found[rel] = hits
    assert found == {}


def test_pure_modules_stay_pure():
    found = {}
    for name in PURE:
        p = DACP / name
        if not p.exists():
            continue
        ok = PURE_ALLOWED.get(name, ())
        hits = sorted(m for m in _imported_modules(p, SRC)
                      if any(_under(m, b) for b in PURE_FORBIDDEN) and not any(_under(m, a) for a in ok))
        if hits:
            found[name] = hits
    assert found == {}


def test_the_walker_catches_a_planted_import(tmp_path):
    root = tmp_path / "hera"
    (root / "dacp").mkdir(parents=True)
    (root / "dacp" / "x.py").write_text("import socket\n", encoding="utf-8")
    assert _offenders(root, NETWORK, only={"x.py"}) == {"x.py": ["socket"]}
