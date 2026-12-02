"""Local privacy policy: which repository has which class. Missing entry means sensitive."""
from __future__ import annotations
import os
import sqlite3
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from ..types import RepoClass


@dataclass
class Policy:
    repos: dict[str, tuple[Path, RepoClass]] = field(default_factory=dict)
    terms: list[dict] = field(default_factory=list)     # deny-list; used by privacy/scanners/terms.py

    def repo_class(self, repo_id: str) -> RepoClass:
        entry = self.repos.get(repo_id)
        return entry[1] if entry else RepoClass.SENSITIVE

    def repo_for_path(self, path: str | Path) -> str | None:
        """Id of the repository whose directory contains `path` (most specific wins).

        Roots are matched by file identity as well as by name, so a different spelling of
        the same folder (other case or Unicode form on macOS) still finds the nested repo.
        If two repos name the same folder, the stricter class wins."""
        target = Path(path).expanduser().resolve()
        chain = [target, *target.parents]
        chain_st = [_stat(p) for p in chain]
        best: tuple[int, int, str] | None = None     # (distance from target, -strictness, id)
        for repo_id, (root, cls) in self.repos.items():
            root_st = _stat(root)
            for dist, (node, st) in enumerate(zip(chain, chain_st)):
                same = node == root or (st is not None and root_st is not None
                                        and os.path.samestat(st, root_st))
                if same:
                    key = (dist, -_STRICTNESS.index(cls), repo_id)
                    if best is None or key[:2] < best[:2]:
                        best = key
                    break
        return best[2] if best else None


_STRICTNESS = [RepoClass.PUBLIC, RepoClass.PERSONAL, RepoClass.PROPRIETARY, RepoClass.SENSITIVE]


def record_repo_class(conn: sqlite3.Connection, repo_id: str, cls: RepoClass) -> None:
    """Record a class or tighten a known prior class atomically. An invalid prior class stays unusable."""
    if not repo_id:
        return
    weaker = [prior.value for prior in _STRICTNESS[:_STRICTNESS.index(cls)]]
    placeholders = ", ".join("?" for _ in weaker) or "NULL"
    conn.execute("INSERT INTO repo_policy(repo_id, class, set_at) VALUES(?, ?, ?) "
                 "ON CONFLICT(repo_id) DO UPDATE SET class=excluded.class "
                 f"WHERE repo_policy.class IN ({placeholders})",
                 (repo_id, cls.value, time.time(), *weaker))


def repo_class_for_attempt(conn: sqlite3.Connection, task_id: str, attempt_id: str) -> tuple[str, str] | None:
    """Find the stored class only if the repository was classified by the start of the attempt."""
    row = conn.execute("SELECT t.repo_id, p.class FROM attempts a JOIN tasks t ON t.id=a.task_id "
                       "JOIN repo_policy p ON p.repo_id=t.repo_id WHERE a.id=? AND t.id=? "
                       "AND p.set_at <= COALESCE(a.started_at, t.created_at)", (attempt_id, task_id)).fetchone()
    return (row[0], row[1]) if row is not None and row[1] else None


def _stat(p: Path) -> os.stat_result | None:
    try:
        return os.stat(p)
    except OSError:
        return None

def load_policy(path: str | Path) -> Policy:
    p = Path(path)
    if not p.exists():
        return Policy()
    with p.open("rb") as fh:
        data = tomllib.load(fh)
    repos: dict[str, tuple[Path, RepoClass]] = {}
    for entry in data.get("repo", []):
        repo_id = str(entry["id"])
        try:
            cls = RepoClass(entry["class"])
        except ValueError:
            raise ValueError(f"unknown repository class for {repo_id!r}") from None
        if repo_id in repos:                                   # LABELS-1
            raise ValueError(f"repository id {repo_id!r} is listed twice")
        path = Path(str(entry["path"])).expanduser()           # LABELS-2
        if not path.is_absolute():
            raise ValueError(f"the path of repository {repo_id!r} must be absolute (start with / or ~)")
        repos[repo_id] = (path.resolve(), cls)
    return Policy(repos=repos, terms=[dict(t) for t in data.get("term", [])])
