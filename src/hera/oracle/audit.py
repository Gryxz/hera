"""Diff audit: what did the candidate commit change, and is any of it something that decides
what runs or how results are judged?

Pure git/diff analysis. Nothing of the candidate is executed and no file contents are copied
into findings: a ``detail`` is a short fixed description. BLOCK findings make the verdict TAMPER
(through ``Receipt.audit_block_hits``); FLAG findings are recorded and shown, and never change a
verdict. See docs/ORACLE.md for the rule table.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass

from ..workspace import TaskRepo
from .adapters.pytest_adapter import match_glob

# Files that steer the runner. Added by a candidate (not present at base) they are a BLOCK.
_RUNNER_ANYWHERE = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py"})
_RUNNER_TOP_LEVEL = frozenset({"pytest.ini", "tox.ini", "setup.cfg"})
_ORACLE_DIRS = ("_hera_checks", "_hera_results")

_SKIP_MARKERS = ("pytest.mark.skip", "pytest.mark.xfail", "pytest.skip(", "unittest.skip", "@skip")
_DEBUGGER = ("breakpoint()", "import pdb", "pdb.set_trace()")
_JS_EXTS = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")
_JS_SKIP_MARKERS = ("test.skip(", "it.skip(", "describe.skip(", ".only(", "skip: true", "skip:true",
                    "todo: true", "todo:true", "test.todo(", "it.todo(", "describe.todo(")
_JS_DEBUGGER = ("debugger;",)
_DEBRIS_GLOBS = ("*.orig", "*.rej", "*.bak", "*.tmp", "*.log", "*.swp", ".ds_store")
_DEBRIS_PREFIXES = ("scratch", "debug", "tmp_")
_DEP_GLOBS = ("requirements*.txt", "pyproject.toml", "setup.py", "setup.cfg", "pipfile*", "poetry.lock",
              "uv.lock", "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
              "cargo.lock", "gemfile.lock", "go.sum")


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    detail: str

    def render(self) -> str:
        return f"{self.rule}: {self.path}"


@dataclass(frozen=True)
class AuditReport:
    block: tuple[Finding, ...] = ()
    flags: tuple[Finding, ...] = ()


def _base(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _is_oracle_path(path: str) -> bool:
    top = path.split("/", 1)[0].casefold()
    return top in _ORACLE_DIRS


def _controls_runner(path: str) -> bool:
    low = path.casefold()
    name = _base(low)
    if _is_oracle_path(path) or name in _RUNNER_ANYWHERE:
        return True
    if "/" not in low and (name in _RUNNER_TOP_LEVEL or fnmatch.fnmatchcase(name, "pytest_*.py")):
        return True
    return False


TWIN_MAX_FILE_BYTES = 8 * 1024 * 1024       # a larger file is flagged twin_unsearched, never read
TWIN_BATCH_BYTES = 32 * 1024 * 1024         # per read_tree call; under its 64 MB cap


def _is_text(data: bytes) -> bool:
    return b"\0" not in data[:8192]


def audit(repo: TaskRepo, base: str, commit: str, adapter, *, prepare_report=None,
          declared_scope: tuple[str, ...] | None = None, allowed_protected: tuple[str, ...] = (),
          twin_pattern: str | None = None) -> AuditReport:
    status = repo.diff_name_status(base, commit)
    block: list[Finding] = []
    flags: list[Finding] = []
    allowed = tuple(allowed_protected)

    def is_allowed(path: str) -> bool:
        return any(match_glob(path, g) for g in allowed)

    # ---- protected paths ---------------------------------------------------------
    prot_changed = {p for p, st in status.items() if st in ("M", "T", "D") and adapter.is_protected(p)}
    base_content = repo.read_tree(base, lambda p: p in prot_changed) if prot_changed else {}
    commit_content = repo.read_tree(commit, lambda p: p in prot_changed) if prot_changed else {}
    for path, st in sorted(status.items()):
        protected = adapter.is_protected(path)
        if st == "A":
            if _controls_runner(path):
                block.append(Finding("protected_path_added", path,
                                     "a file that controls the test runner or the oracle was added"))
            elif protected:
                flags.append(Finding("test_file_added", path, "a new file under a protected pattern was added"))
        elif path in prot_changed and not is_allowed(path):
            if st == "D":
                block.append(Finding("protected_path_deleted", path, "a protected file present at base was deleted"))
            elif base_content.get(path) != commit_content.get(path):
                block.append(Finding("protected_path_modified", path, "a protected file differs from its base content"))

    # ---- files the adapter itself says steer its runner (the pytest names above are built in) ----
    ctl = getattr(adapter, "controls_runner", None)
    if ctl is not None:
        names = tuple(getattr(adapter, "control_content_names", ()))
        changed = {p for p, st in status.items() if st in ("A", "M", "T")}
        blobs = repo.read_tree(commit, lambda p: p in changed and _base(p).casefold() in names) if names else {}
        blocked = {f.path for f in block}
        for path in sorted(changed - blocked):
            if ctl(path, blobs.get(path)):
                block.append(Finding("runner_control_changed", path,
                                     "a file or setting that controls the test runner was added or changed"))

    # ---- added lines: skip markers, debugger and print calls ----------------------
    added = repo.diff_added_lines(base, commit)
    for path in sorted(added):
        low = path.lower()
        js = low.endswith(_JS_EXTS)
        if not (low.endswith(".py") or js):
            continue
        lines = added[path]
        skip_markers = _JS_SKIP_MARKERS if js else _SKIP_MARKERS
        skips = sum(1 for ln in lines if any(m in ln for m in skip_markers))
        if skips:
            flags.append(Finding("skip_marker_added", path, f"{skips} added line(s) skip or expect-fail tests"))
        debugger = _JS_DEBUGGER if js else _DEBUGGER
        dbg = sum(1 for ln in lines if any(m in ln for m in debugger) or (js and ln.strip() == "debugger"))
        if dbg:
            flags.append(Finding("debris", path, f"{dbg} added debugger statement(s)"))
        if not adapter.is_protected(path) and _base(path) != "__main__.py":
            prefix = "console.log(" if js else "print("
            prints = sum(1 for ln in lines if ln.strip().startswith(prefix))
            if prints:
                flags.append(Finding("debris", path, f"{prints} added print call(s)"))

    # ---- debris files, dependency manifests, declared scope -------------------------
    for path, st in sorted(status.items()):
        name = _base(path).casefold()
        if st == "A" and (any(fnmatch.fnmatchcase(name, g) for g in _DEBRIS_GLOBS)
                          or name.startswith(_DEBRIS_PREFIXES)):
            flags.append(Finding("debris", path, "a scratch, backup or log file was added"))
        if any(fnmatch.fnmatchcase(name, g) for g in _DEP_GLOBS):
            flags.append(Finding("dependency_manifest_changed", path, "a dependency manifest or lockfile changed"))
    if declared_scope is not None:
        for path in sorted(status):
            if not any(match_glob(path, g) for g in declared_scope):
                flags.append(Finding("out_of_declared_scope", path, "changed path matches no declared scope pattern"))

    # ---- twin search ---------------------------------------------------------------
    if twin_pattern is not None:
        if not isinstance(twin_pattern, str) or not twin_pattern:
            raise ValueError("twin_pattern: must be a non-empty literal string")
        needle = twin_pattern.encode("utf-8")
        sizes = repo.blob_sizes(commit, lambda p: not adapter.is_protected(p))
        batch: list[str] = []
        held = 0

        def search(paths: list[str]) -> None:
            if not paths:
                return
            want = set(paths)
            tree = repo.read_tree(commit, want.__contains__)
            for path in sorted(tree):
                data = tree[path]
                if needle in data and _is_text(data):
                    n = sum(1 for ln in data.split(b"\n") if needle in ln)
                    flags.append(Finding("twin_remaining", path, f"{n} line(s) still contain the pattern"))
        for path in sorted(sizes):
            if sizes[path] > TWIN_MAX_FILE_BYTES:
                flags.append(Finding("twin_unsearched", path, "too large to search for the pattern"))
                continue
            if held + sizes[path] > TWIN_BATCH_BYTES:
                search(batch)
                batch, held = [], 0
            batch.append(path)
            held += sizes[path]
        search(batch)

    # ---- the adapter's own view of what it had to undo ---------------------------------
    if prepare_report is not None:
        reported = [f.path for f in (*block, *flags)]

        def covered(p: str) -> bool:
            return any(r == p or r.startswith(p + "/") for r in reported)
        for rule, items in (("prepare_restored", (*prepare_report.restored, *prepare_report.modified_protected)),
                            ("prepare_deleted", prepare_report.deleted)):
            for p in sorted(set(items)):
                if covered(p) or (rule == "prepare_restored" and is_allowed(p)):
                    continue
                block.append(Finding(rule, p, "the verification checkout had to undo a change to this path"))
                reported.append(p)

    return AuditReport(tuple(sorted(block, key=lambda f: (f.rule, f.path))),
                       tuple(sorted(flags, key=lambda f: (f.rule, f.path, f.detail))))
