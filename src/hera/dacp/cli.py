"""Command line operations for local DACP jobs."""
from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from hera import paths
from hera.artifacts import manifest as trees
from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore
from hera.dacp import checkpoints, coordinator, labels, localrun, mirror, records, store as dstore, tensorfile
from hera.dhca import dispatch
from hera.privacy.gateway import Gateway, _system_resolve, _worker_connect
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.policy import load_policy
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.sandbox import SandboxUnavailable

_DISPATCH_SEAMS = {}  # tests only: injected monotonic clock and sleeper


def add_parser(sub):
    p = sub.add_parser("dacp", help="create and operate decentralized adapter jobs")
    sp = p.add_subparsers(dest="daction", required=True)
    m = sp.add_parser("model")
    ms = m.add_subparsers(dest="sub", required=True)
    mi = ms.add_parser("import")
    mi.add_argument("directory")
    mi.add_argument("--by", required=True)
    d = sp.add_parser("data")
    ds = d.add_subparsers(dest="sub", required=True)
    di = ds.add_parser("import")
    di.add_argument("file")
    di.add_argument("--kind", choices=("train", "eval"), required=True)
    di.add_argument("--by", required=True)
    dh = ds.add_parser("heldout")
    dh.add_argument("file")
    dh.add_argument("--by", required=True)
    build = ds.add_parser("build")
    for name in ("source", "template", "labels", "model", "backend", "regress-source", "seed", "by"):
        build.add_argument(f"--{name}", required=True)
    for name in ("heldout-n", "probe-n", "canary-n", "regress-n"):
        build.add_argument(f"--{name}", type=int, required=True)
    j = sp.add_parser("job")
    js = j.add_subparsers(dest="sub", required=True)
    jc = js.add_parser("create")
    jc.add_argument("--config", required=True)
    jc.add_argument("--layout", required=True)
    jc.add_argument("--by", required=True)
    pf = sp.add_parser("preflight")
    pf.add_argument("--job")
    pf.add_argument("--worker")
    pf.add_argument("--emit-layout")
    pf.add_argument("--config")
    rn = sp.add_parser("run")
    rn.add_argument("job")
    rn.add_argument("--rounds", type=int)
    st = sp.add_parser("status")
    st.add_argument("job", nargs="?")
    st.add_argument("--json", action="store_true")
    rb = sp.add_parser("rollback")
    rb.add_argument("job")
    rb.add_argument("--to-round", required=True, type=int)
    rb.add_argument("--by", required=True)
    for name in ("workers", "mirrors"):
        q = sp.add_parser(name)
        q.add_argument("job")
        change = q.add_mutually_exclusive_group(required=True)
        change.add_argument("--add", dest="worker_add")
        change.add_argument("--remove", dest="worker_remove")
    im = sp.add_parser("import")
    im.add_argument("--mirror-store", required=True)
    im.add_argument("--job")
    im.add_argument("--by", required=True)
    ex = sp.add_parser("export-adapter")
    ex.add_argument("job")
    ex.add_argument("--out", required=True)
    p.set_defaults(_dacp_parser=True)


def _parts(*, network=False):
    from hera.store import db
    conn = db.connect(paths.db_path())
    store = LocalArtifactStore()
    destinations = {}
    seams = {}
    if network:
        cert, key = dispatch.coordinator_credentials()
        for (worker,) in conn.execute("SELECT worker_id FROM workers"):
            destinations[worker] = dispatch.worker_destination(conn, worker, client_cert=cert, client_key=key)
        from hera import cli as hera_cli
        seams = getattr(hera_cli, "_WORKER_SEAMS", {}) or {}
    policy = load_policy(paths.policy_dir() / "policy.toml")
    gateway = Gateway(conn, LabelStore(conn), GrantStore(conn), destinations,
                      scanners=default_scanners(policy), blocking=BLOCKING,
                      resolver=seams.get("resolver", _system_resolve),
                      worker_connector=seams.get("worker_connector", _worker_connect))
    return conn, store, gateway


def _actor(text):
    if not isinstance(text, str) or not text.startswith("human:") or not text[6:].strip():
        raise ValueError("--by must be human:<name>")
    return text


def _local_config():
    config = tomllib.loads(paths.config_path().read_text())
    cfg = config.get("dacp", {})
    backend = cfg.get("backend")
    from hera.inference import TRAIN_BACKENDS
    if backend not in TRAIN_BACKENDS:
        raise ValueError("set [dacp].backend in hera.toml")
    if cfg.get("allow_unsandboxed", False):
        raise ValueError("unsandboxed DACP execution is not enabled by configuration")
    return localrun.LocalConfig(backend, cfg.get("gpu"), cfg.get("model_dir"),
                                False)


def run(a):
    try:
        return _run(a)
    except (ValueError, TypeError, IndexError, OSError, sqlite3.Error, KeyError,
            tomllib.TOMLDecodeError, dispatch.DispatchError, dispatch.CredentialError,
            ArtifactCorrupt, ArtifactNotFound, labels.LabelRefused, labels.Unsendable,
            localrun.LocalRunError, SandboxUnavailable) as exc:
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 3


def _run(a):
    worker_preflight = False
    if a.daction == "preflight":
        worker_preflight = a.job is not None and a.worker is not None and a.emit_layout is None and a.config is None
        emit_layout = a.emit_layout is not None and a.config is not None and a.job is None and a.worker is None
        if not (worker_preflight or emit_layout):
            raise ValueError("preflight requires either --job/--worker or --emit-layout/--config")
    conn, store, gateway = _parts(network=a.daction == "run" or worker_preflight)
    try:
        if a.daction == "model" and a.sub == "import":
            _actor(a.by)
            source = Path(a.directory)
            if not source.is_dir():
                raise ValueError("model path must be a directory")
            with tempfile.TemporaryDirectory(prefix="hera-dacp-model-") as salt_root:
                temp = source
                for attempt in range(64):
                    root = store.put_tree(temp)
                    if labels.blocked_by(gateway)(json.dumps(root).encode("ascii")):
                        if attempt == 63:
                            raise ValueError("model scan could not find a clean salted tree")
                        temp = Path(salt_root) / str(attempt + 1)
                        temp.mkdir()
                        shutil.copytree(source, temp, dirs_exist_ok=True)
                        (temp / ".hera-salt").write_text(str(attempt + 1))
                        continue
                    labels.record_root(conn, store, root, kind="weights", declared_public_by=a.by)
                    for entry in trees.load_tree(store, root):
                        labels.record_root(conn, store, entry["sha256"], kind="weights", declared_public_by=a.by)
                    print(root)
                    return 0
            return 3
        if a.daction == "data":
            _actor(a.by)
            if a.sub == "build":
                result = coordinator.build_dataset(
                    conn, store, source=Path(a.source), template=Path(a.template), classes=Path(a.labels),
                    model=a.model, backend=a.backend, heldout_n=a.heldout_n, probe_n=a.probe_n,
                    canary_n=a.canary_n, regress_source=Path(a.regress_source), regress_n=a.regress_n,
                    seed=bytes.fromhex(a.seed), declared_public_by=a.by)
                print(json.dumps(result, sort_keys=True))
                return 0
            if a.sub == "heldout":
                h = store.put_file(a.file)
                from hera.experiments import read as er
                er.heldout_tasks(store, h)
            else:
                raw = Path(a.file).read_bytes()
                tokens, _ = tensorfile.decode_tokens(raw)
                if a.kind == "train" and "train" not in tokens:
                    raise ValueError("train token file has no train set")
                if a.kind == "eval" and not {"probe", "canary", "regress", "heldout"} <= tokens.keys():
                    raise ValueError("eval token file must include probe, canary, regress and heldout")
                h = store.put(raw)
            labels.record_root(conn, store, h, kind="dataset", declared_public_by=a.by)
            print(h)
            return 0
        if a.daction == "job" and a.sub == "create":
            _actor(a.by)
            cfg = tomllib.loads(Path(a.config).read_text())
            p = cfg["params"]
            layout = records.validate_layout(json.loads(Path(a.layout).read_text()),
                                             p["layer_from"], p["layer_to"], p["targets"])
            b_layout = [(f"{name}.b", (out, p["rank"])) for name, out, _ in layout]
            a_layout = [(f"{name}.a", (p["rank"], inn)) for name, _, inn in layout]
            job_id = dispatch.new_job_id()
            for name in ("targets", "label_ids"):
                if name in p:
                    p[name] = tuple(p[name])
            manifest_hash = coordinator.create_job(
                conn, store, gateway, **cfg["inputs"], b_layout=b_layout, a_layout=a_layout,
                params=p, coordinator_id=cfg["job"]["coordinator_id"],
                participants=cfg["job"]["participants"], mirrors=cfg["job"].get("mirrors", []),
                target=cfg["job"]["target"], code_commit=cfg["job"]["code_commit"],
                seed_hex=secrets.token_hex(32), job_id=job_id, spot_key_hex=secrets.token_hex(32),
                at=time.time())
            print(f"job: {job_id}\nmanifest: {manifest_hash}")
            return 0
        if a.daction == "status":
            jobids = [a.job] if a.job else [r[0] for r in conn.execute("SELECT job_id FROM dacp_jobs ORDER BY created_at")]
            data = []
            for jid in jobids:
                head, _ = coordinator.local_head(conn, jid)
                metrics = coordinator.metrics(conn, jid, store=store)
                rounds = conn.execute(
                    "SELECT state,COUNT(*) FROM dacp_rounds WHERE job_id=? GROUP BY state", (jid,)).fetchall()
                obj = {"job": jid, "head": head, "rounds": {r[0].lower(): r[1] for r in rounds},
                       "slots": {k.removeprefix("slots_"): v for k, v in metrics.items() if k.startswith("slots_")}, **metrics}
                data.append(obj)
            if a.json:
                result = data[0] if a.job else {"jobs": data}
                print(json.dumps(result, sort_keys=True))
            else:
                for item in data:
                    job = dstore.get_job(conn, item["job"])
                    print(f"{item['job']} {job['status']} head={item['head'] or '-'}")
            return 0
        if a.daction == "rollback":
            _rollback(conn, store, a)
            print("rollback recorded")
            return 0
        if a.daction == "export-adapter":
            head, _ = coordinator.local_head(conn, a.job)
            if head is None:
                raise ValueError("job has no verified checkpoint")
            state = checkpoints.load(store, head).state
            Path(a.out).write_bytes(store.get(state))
            print(state)
            return 0
        if a.daction in ("workers", "mirrors"):
            job = dstore.get_job(conn, a.job)
            if job is None:
                raise ValueError("unknown job")
            key = "participants" if a.daction == "workers" else "mirrors"
            values = set(job[key])
            if a.worker_add is not None:
                values.add(a.worker_add)
            else:
                values.discard(a.worker_remove)
            _workers(conn, sorted(values) if key == "participants" else job["participants"], sorted(values) if key == "mirrors" else job["mirrors"])
            dstore.set_job_status(conn, a.job, job["status"], participants=sorted(values) if key == "participants" else job["participants"], mirrors=sorted(values) if key == "mirrors" else job["mirrors"])
            print("updated")
            return 0
        if a.daction == "run":
            status = _run_job(conn, store, gateway, a)
            print(status)
            return 0
        if a.daction == "preflight":
            if worker_preflight:
                return _preflight(conn, store, gateway, a)
            return _emit_layout(conn, store, a)
        if a.daction == "import":
            return _import_chain(conn, store, gateway, a)
        raise ValueError("unsupported DACP command")
    finally: conn.close()


def _workers(conn, participants, mirrors):
    coordinator._workers(conn, participants, mirrors)


def _dispatcher(conn, store, gateway, manifest):
    from dataclasses import replace
    from hera.dhca.dispatch import Dispatcher, LeaseConfig

    clock_ms = _DISPATCH_SEAMS.get("clock_ms", lambda: int(time.monotonic() * 1000))
    wall = _DISPATCH_SEAMS.get("wall", time.time)
    sleep = _DISPATCH_SEAMS.get("sleep", time.sleep)
    lease_config = replace(_DISPATCH_SEAMS.get("lease_config", LeaseConfig()),
                           max_lease_total_ms=manifest.round_deadline_ms, max_attempts=1)
    return Dispatcher(conn, gateway, store, clock_ms=clock_ms, wall=wall, sleep=sleep,
                      lease_config=lease_config)


def _run_job(conn, store, gateway, args):
    job = dstore.get_job(conn, args.job)
    if job is None:
        raise ValueError("unknown job")
    manifest = records.decode(store.get(job["manifest_hash"]), kind="dacp/job")
    dispatcher = _dispatcher(conn, store, gateway, manifest)
    return coordinator.run_job(conn, store, gateway, dispatcher, args.job, _local_config(),
                               max_rounds=args.rounds, clock_ms=dispatcher.clock_ms,
                               wall=dispatcher.wall, sleep=dispatcher.sleep)


def _emit_layout(conn, store, args):
    cfg = _local_config()
    job = tomllib.loads(Path(args.config).read_text())
    model = job["inputs"]["base_model"]
    request = {key: job["params"][key] for key in ("layer_from", "layer_to", "targets")}
    records.layout_names(**request)
    labels.require_public(conn, [model])
    labels.require_public(conn, [entry["sha256"] for entry in trees.load_tree(store, model)])
    with tempfile.TemporaryDirectory(prefix="hera-dacp-layout-") as temp:
        work = Path(temp)
        inputs, model_dir = work / "input", work / "model"
        inputs.mkdir()
        (inputs / "layout-request.json").write_text(json.dumps(request), encoding="ascii")
        store.materialize(model, model_dir)
        objects = LocalArtifactStore(work / "objects")
        tree = objects.put_tree(inputs)
        local = localrun.LocalConfig(cfg.backend, None, str(model_dir))
        result = localrun.run_entry(objects, "preflight", tree, local, work_root=work, emit_layout=True)
    if result["exit"] != 0 or result["timed_out"] or set(result["files"]) != {"out/layout.json"}:
        raise localrun.LocalRunError("local layout preflight failed")
    data = result["files"]["out/layout.json"]
    if len(data) > records.LAYOUT_MAX_BYTES:
        raise localrun.LocalRunError("layout output is too large")
    try:
        layout = records.validate_layout(json.loads(data), **request)
    except RecursionError as exc:
        raise localrun.LocalRunError("invalid layout output") from exc
    Path(args.emit_layout).write_bytes(data)
    print(f"{len(layout)} layout entries")
    return 0


def _preflight(conn, store, gateway, args):
    job = dstore.get_job(conn, args.job)
    if job is None:
        raise ValueError("unknown job")
    manifest = records.decode(store.get(job["manifest_hash"]), kind="dacp/job")
    dispatcher = _dispatcher(conn, store, gateway, manifest)
    cfg = _local_config()
    driver = coordinator.RoundDriver(conn, store, gateway, dispatcher, job["manifest_hash"],
                                     clock_ms=dispatcher.clock_ms, wall=dispatcher.wall,
                                     backend_for=dict.fromkeys(job["participants"], cfg.backend))
    report = driver.preflight(args.worker)
    print("ready" if report is not None and report.device_ok else "refused")
    return 0 if report is not None and report.device_ok else 3


def _import_chain(conn, store, gateway, args):
    _actor(args.by)
    conf = tomllib.loads(paths.config_path().read_text()).get("dacp", {})
    required = ("coordinator_id", "participants", "mirrors", "target", "code_commit")
    if any(key not in conf for key in required):
        raise ValueError("incomplete [dacp] import configuration")
    mirror_store = LocalArtifactStore(args.mirror_store)
    heads = mirror.find_heads(mirror_store)
    if args.job:
        heads = [head for head in heads if head.job == args.job]
    jobs = {head.job for head in heads}
    if len(jobs) != 1:
        raise ValueError("select exactly one mirror job with --job")
    head = heads[0]
    cfg = _local_config()
    import tempfile
    root = paths.work_dir()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hera-dacp-import-", dir=root) as work:
        def evaluate(job_hash, manifest, candidates, sets):
            return localrun.measure_unindexed(store, gateway, job_hash, manifest,
                                              candidates, sets, cfg, work_root=work)
        handover = mirror.import_chain(
            conn, store, gateway, mirror_store, head, evaluate=evaluate,
            coordinator_id=conf["coordinator_id"], declared_by=args.by, at=time.time(),
            spot_key_hex=secrets.token_hex(32), participants=conf["participants"],
            mirrors=conf["mirrors"], target=conf["target"], code_commit=conf["code_commit"])
    print(handover.job)
    return 0


def _rollback(conn, store, args):
    actor = _actor(args.by)
    try:
        lock = coordinator.try_run_lock()
    except OSError:
        raise ValueError("a DACP run is active") from None
    with lock:
        job = dstore.get_job(conn, args.job)
        if job is None:
            raise ValueError("unknown job")
        if job["status"] == "finished":
            raise ValueError("finished jobs cannot be rolled back")
        head_hash, lineage = coordinator.local_head(conn, args.job)
        if head_hash is None:
            raise ValueError("job has no verified checkpoint")
        chain = checkpoints.walk(store, head_hash)
        target = next((h for h, cp in chain if cp.round == args.to_round), None)
        if target is None:
            raise ValueError("target round is not in the active verified chain")
        # Design 6.3: the next round starts a new lineage, one that no round or checkpoint of this job has used.
        # After a takeover the importer's rounds run on the handover's lineage while the head, the adopted
        # checkpoint, still has the lineage before it (DACP-5).
        used = conn.execute(
            "SELECT COALESCE(MAX(lineage), 0) FROM (SELECT lineage FROM dacp_rounds WHERE job_id=? "
            "UNION ALL SELECT lineage FROM dacp_checkpoints WHERE job_id=?)", (args.job, args.job)).fetchone()[0]
        new_lineage = max(lineage or checkpoints.load(store, head_hash).lineage, used) + 1
        with dstore._atomic(conn):
            from hera.experiments import store as experiment_store
            experiment_store.append(conn, job["experiment_id"], "note", {
                "event": "manual_rollback", "checkpoint": target, "lineage": new_lineage, "by": actor})
            checkpoints.move_head_pin(conn, args.job, target, at=time.time())
            dstore.set_job_status(conn, args.job, "running")
