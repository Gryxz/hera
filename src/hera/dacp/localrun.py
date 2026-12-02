"""Sandboxed DACP evaluation and recomputation on the coordinator."""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .. import sandbox
from ..artifacts import index
from ..inference import TRAIN_BACKENDS, TRAIN_ENTRIES
from . import labels, records

_PACKAGE = Path(__file__).resolve().parents[1]
_MAX_FILES = 16
_MAX_FILE_BYTES = 64 * 1024 * 1024


class LocalRunError(ValueError):
    """The local trainer failed or did not produce the requested result."""


@dataclass(frozen=True)
class LocalConfig:
    backend: str
    gpu: str | None
    model_dir: str | None
    allow_unsandboxed: bool = False
    wall_s: int = 3600

    def __post_init__(self) -> None:
        if self.backend not in TRAIN_BACKENDS or self.gpu not in sandbox.GPU_MODES:
            raise ValueError("unsupported local backend or GPU mode")
        if type(self.wall_s) is not int or not 1 <= self.wall_s <= 86_400:
            raise ValueError("wall_s must be a positive integer of at most one day")
        if type(self.allow_unsandboxed) is not bool:
            raise ValueError("allow_unsandboxed must be a boolean")


def _remove_workdir(root: Path) -> None:
    os.chmod(root, 0o700)
    for directory, children, _ in os.walk(root):
        for child in children:
            path = Path(directory, child)
            if not path.is_symlink():
                os.chmod(path, 0o700)
    shutil.rmtree(root)


def _collect_outputs(cwd: Path) -> dict[str, bytes]:
    out = cwd / "out"
    try:
        mode = out.lstat().st_mode
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(mode):
        raise LocalRunError("trainer output must be a directory")
    files = {}
    for path in out.rglob("*"):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise LocalRunError("trainer outputs must be regular files with one link")
        if len(files) >= _MAX_FILES or info.st_size > _MAX_FILE_BYTES:
            raise LocalRunError("trainer output exceeds file count or size limit")
        with path.open("rb") as handle:
            data = handle.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES:
            raise LocalRunError("trainer output exceeds file size limit")
        files[path.relative_to(cwd).as_posix()] = data
    return files


def run_entry(store, entry: str, tree_id: str, cfg: LocalConfig, *, work_root) -> dict:
    """Materialize one job, run the installed trainer, and read its bounded output files."""
    if entry not in TRAIN_ENTRIES:
        raise ValueError("unsupported trainer entry point")
    Path(work_root).mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="hera-local-", dir=work_root))
    try:
        cwd = root / "cwd"
        store.materialize(tree_id, cwd)
        argv = [sys.executable, "-I", "-m", "hera.dacp.trainer", "--entry", entry, "--backend", cfg.backend]
        read_only = [str(_PACKAGE)]
        if cfg.model_dir and cfg.backend != "fake" and entry != "tokenize":
            model_dir = os.path.realpath(cfg.model_dir)
            argv.extend(["--model-dir", model_dir])
            read_only.append(model_dir)
        limits = sandbox.Limits(wall_s=cfg.wall_s, cpu_s=min(cfg.wall_s * (os.cpu_count() or 1), 2**31 - 1),
                                memory_mb=None, max_procs=512, max_file_mb=4096)
        result = sandbox.run(argv, cwd=cwd, limits=limits, read_only=read_only,
                             gpu=None if cfg.backend == "fake" else cfg.gpu, allow_unsandboxed=cfg.allow_unsandboxed)
        return {"exit": result.returncode, "timed_out": result.timed_out, "files": _collect_outputs(cwd)}
    finally:
        _remove_workdir(root)


def _result_file(result: dict, name: str) -> bytes:
    if result["timed_out"]:
        raise LocalRunError("local trainer timed out")
    if result["exit"] != 0:
        raise LocalRunError(f"local trainer exit status {result['exit']}")
    try:
        return result["files"][name]
    except KeyError:
        raise LocalRunError(f"local trainer produced no {name}") from None


def evaluate(conn, store, gateway, job_hash: str, manifest: records.JobManifest,
             candidates: Sequence[str], sets: Sequence[str], cfg: LocalConfig, *,
             work_root) -> tuple[str, records.EvalReport]:
    """Evaluate public candidates locally and bind the report to the saved job and exact request."""
    job_bytes = store.get(job_hash)
    if records.encode(manifest) != job_bytes:
        raise LocalRunError("job manifest does not match the stored job")
    parents = list(dict.fromkeys(index.label_id(digest) for digest in (job_hash, *candidates)))
    labels.require_public(conn, [job_hash, manifest.a_file, manifest.eval_sets, *candidates])
    request = records.EvalRequest(job=job_hash, n_candidates=len(candidates), sets=tuple(sets), salt=0)
    request_hash, _ = labels.put_record(conn, store, gateway, request, kind="config", parents=parents)
    Path(work_root).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hera-eval-", dir=work_root) as directory:
        root = Path(directory)
        (root / "cand").mkdir()
        (root / "job.json").write_bytes(job_bytes)
        files = {"eval.json": request_hash, "a.hdt": manifest.a_file, "sets.tok": manifest.eval_sets}
        files.update({f"cand/{i}.hdt": digest for i, digest in enumerate(candidates)})
        for name, digest in files.items():
            with store.open(digest) as source, (root / name).open("wb") as dest:
                shutil.copyfileobj(source, dest)
        input_tree = store.put_tree(root)
    result = run_entry(store, "eval", input_tree, cfg, work_root=work_root)
    data = _result_file(result, "out/eval-report.json")
    try:
        report = records.decode(data, kind="dacp/eval-report")
    except records.RecordError as exc:
        raise LocalRunError(f"invalid local evaluation report: {exc}") from exc
    if report.job != job_hash or report.request != request_hash or len(report.scores) != len(candidates):
        raise LocalRunError("local evaluation report does not match the job, request or candidates")
    return labels.record_public(conn, store, data, kind="evaluation", parents=parents), report


def recompute_slot(conn, store, gateway, round_tree_id: str, cfg: LocalConfig, *, work_root) -> bytes:
    """Repeat a slot locally and return the trainer's delta bytes."""
    return _result_file(run_entry(store, "train", round_tree_id, cfg, work_root=work_root), "out/delta.hdt")
