"""Sandboxed local trainer execution for coordinator evaluation and recomputation."""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from hera import sandbox
from hera.artifacts import index
from hera.dacp import labels, records
from hera.inference import TRAIN_BACKENDS, TRAIN_ENTRIES


class LocalRunError(ValueError):
    """A local trainer run or its output could not be trusted."""


@dataclass(frozen=True)
class LocalConfig:
    backend: str
    gpu: str | None
    model_dir: str | None
    allow_unsandboxed: bool = False
    wall_s: int = 3600

    def __post_init__(self):
        if self.gpu not in sandbox.GPU_MODES:
            raise ValueError("unknown GPU mode")
        if self.backend not in TRAIN_BACKENDS:
            raise ValueError("unknown trainer backend")
        if type(self.wall_s) is not int or not 1 <= self.wall_s <= 86_400:
            raise ValueError("wall_s must be an integer between 1 and 86400")
        if type(self.allow_unsandboxed) is not bool:
            raise ValueError("allow_unsandboxed must be a boolean")


@dataclass(frozen=True)
class EvalMeasurement:
    candidates: tuple[str, ...]
    request: records.EvalRequest
    report: records.EvalReport


def _remove_tree(path: str) -> None:
    def open_dir(p):
        try:
            mode = os.lstat(p).st_mode
            if stat.S_ISDIR(mode):
                os.chmod(p, stat.S_IMODE(mode) | 0o700)
        except OSError:
            pass

    open_dir(path)
    for root, dirs, _ in os.walk(path):
        for name in dirs:
            open_dir(os.path.join(root, name))
    shutil.rmtree(path)


def _outputs(cwd: str, *, max_files: int = 16, max_file_bytes: int = 64 * 1024 * 1024) -> dict[str, bytes]:
    out = os.path.join(cwd, "out")
    if not os.path.lexists(out):
        return {}
    if not stat.S_ISDIR(os.lstat(out).st_mode):
        raise LocalRunError("output directory is not a directory")
    files = {}
    def fail_walk(error):
        raise LocalRunError("cannot read output directory") from error

    for root, dirs, names in os.walk(out, followlinks=False, onerror=fail_walk):
        for name in dirs:
            if not stat.S_ISDIR(os.lstat(os.path.join(root, name)).st_mode):
                raise LocalRunError("output contains a non-directory")
        for name in names:
            path = os.path.join(root, name)
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > max_file_bytes:
                raise LocalRunError("invalid or oversized output")
            if len(files) >= max_files:
                raise LocalRunError("too many output files")
            flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
            try:
                with os.fdopen(os.open(path, flags), "rb") as source:
                    opened = os.fstat(source.fileno())
                    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                            or (opened.st_dev, opened.st_ino, opened.st_size) != (st.st_dev, st.st_ino, st.st_size)):
                        raise LocalRunError("output changed before collection")
                    data = source.read(st.st_size + 1)
            except OSError as exc:
                raise LocalRunError("cannot read output file") from exc
            if len(data) != st.st_size:
                raise LocalRunError("output size changed during collection")
            files[Path(path).relative_to(cwd).as_posix()] = data
    return files


def run_entry(store, entry: str, tree_id: str, cfg: LocalConfig, *, work_root, dataset_build: bool = False,
              emit_layout: bool = False) -> dict:
    if entry not in TRAIN_ENTRIES:
        raise ValueError("unknown trainer entry")
    if emit_layout and (entry != "preflight" or cfg.gpu is not None or cfg.allow_unsandboxed):
        raise ValueError("layout emission requires sandboxed CPU-only preflight")
    work = tempfile.mkdtemp(prefix="hera-dacp-", dir=work_root)
    try:
        cwd = os.path.join(work, "cwd")
        store.materialize(tree_id, cwd)
        argv = [sys.executable, "-m", "hera.dacp.trainer", "--entry", entry, "--backend", cfg.backend]
        if dataset_build:
            argv.append("--dataset-build")
        if emit_layout:
            argv.append("--emit-layout")
        model_dir = os.path.realpath(cfg.model_dir) if cfg.model_dir else None
        if model_dir:
            argv += ["--model-dir", model_dir]
        limits = sandbox.Limits(wall_s=cfg.wall_s, cpu_s=min(cfg.wall_s * (os.cpu_count() or 1), 2**31 - 1),
                                memory_mb=None, max_procs=512, max_file_mb=1 if emit_layout else 4096)
        read_only = [os.path.dirname(os.path.realpath(sandbox.__file__))]
        if model_dir:
            read_only.append(model_dir)
        result = sandbox.run(argv, cwd=cwd, limits=limits, read_only=read_only,
                             gpu=None if cfg.backend == "fake" else cfg.gpu,
                             allow_unsandboxed=cfg.allow_unsandboxed, env={"PYTHONSAFEPATH": "1"})
        files = (_outputs(cwd, max_files=1, max_file_bytes=records.LAYOUT_MAX_BYTES)
                 if emit_layout else _outputs(cwd))
        return {"exit": result.returncode, "timed_out": result.timed_out, "files": files}
    finally:
        _remove_tree(work)


def evaluate(conn, store, gateway, job_hash, manifest, candidates: Sequence[str], sets: Sequence[str],
             cfg: LocalConfig, *, work_root):
    if records.encode(manifest) != store.get(job_hash):
        raise LocalRunError("evaluation manifest does not match the stored job")
    labels.require_public(conn, [manifest.a_file, manifest.eval_sets])
    parents = [index.label_id(job_hash), *(index.label_id(h) for h in candidates)]
    request = records.EvalRequest(job=job_hash, n_candidates=len(candidates), sets=tuple(sets), salt=0)
    request_hash, _ = labels.put_record(conn, store, gateway, request, kind="config", parents=parents)
    report, data = _evaluate(store, job_hash, manifest, candidates, request_hash, cfg, work_root=work_root)
    h = labels.record_public(conn, store, data, kind="evaluation", parents=parents)
    return h, report


def measure_unindexed(store, gateway, job_hash: str, manifest: records.JobManifest,
                      candidates: Sequence[str], sets: Sequence[str], cfg: LocalConfig, *, work_root
                      ) -> EvalMeasurement:
    """Evaluate hash-checked bytes in the existing sandbox without indexing foreign candidates."""
    if records.encode(manifest) != store.get(job_hash):
        raise LocalRunError("evaluation manifest does not match the stored job")
    candidates = tuple(candidates)
    request = records.EvalRequest(job=job_hash, n_candidates=len(candidates), sets=tuple(sets), salt=0)
    data, request = records.encode_clean(request, labels.blocked_by(gateway))
    request_hash = store.put(data)
    report, _ = _evaluate(store, job_hash, manifest, candidates, request_hash, cfg, work_root=work_root)
    return EvalMeasurement(candidates, request, report)


def _evaluate(store, job_hash, manifest, candidates, request_hash, cfg, *, work_root):
    work = tempfile.mkdtemp(prefix="hera-dacp-eval-", dir=work_root)
    try:
        files = {"job.json": job_hash, "eval.json": request_hash, "a.hdt": manifest.a_file,
                 "sets.tok": manifest.eval_sets}
        files.update({f"cand/{i}.hdt": h for i, h in enumerate(candidates)})
        for name, h in files.items():
            dest = Path(work, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(store.get(h))
        tree = store.put_tree(work)
        result = run_entry(store, "eval", tree, cfg, work_root=work_root)
    finally:
        _remove_tree(work)
    if result["exit"] != 0 or result["timed_out"]:
        raise LocalRunError("local evaluation failed")
    try:
        data = result["files"]["out/eval-report.json"]
        report = records.decode(data, kind="dacp/eval-report")
    except (KeyError, ValueError) as exc:
        raise LocalRunError("invalid evaluation report") from exc
    if report.job != job_hash or report.request != request_hash or len(report.scores) != len(candidates):
        raise LocalRunError("evaluation report does not match request")
    return report, data


def recompute_slot(conn, store, gateway, round_tree_id, cfg: LocalConfig, *, work_root) -> bytes:
    result = run_entry(store, "train", round_tree_id, cfg, work_root=work_root)
    if result["exit"] != 0 or result["timed_out"]:
        raise LocalRunError("local recomputation failed")
    try:
        return result["files"]["out/delta.hdt"]
    except KeyError:
        raise LocalRunError("local recomputation produced no delta") from None
