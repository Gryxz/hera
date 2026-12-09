from __future__ import annotations
import argparse
import sys
from . import __version__, compat, paths
from .privacy import translog
from .store import db


def _usd(text: str) -> float:
    """A dollar cap from the command line: finite and above 0 (`nan` would switch the cap off)."""
    import math
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError(f"must be a finite amount above 0, got {text!r}")
    return v


_GETTING_STARTED = """HERA: a careful runner for coding agents.

First time here? These are the commands most people need:
  hera setup       guided setup: pick a model, write ~/.hera/hera.toml
  hera doctor      check this machine (no network)
  hera providers check default --full   test that the model can use tools
  hera status      spend and transmission-log integrity
  hera report      pass rates per model and tier

A task goes: hera summary import/approve, then hera checks freeze, then hera run.
START-HERE.md walks through a first task. `hera --help` lists every command."""


def _init_parser(sub) -> None:
    sub.add_parser("init", help="create the local HERA home and state store")


def _status_parser(sub) -> None:
    sub.add_parser("status", help="show spend and transmission-log integrity")


def _doctor_parser(sub) -> None:
    dr = sub.add_parser("doctor", help="check this machine (OS, CPU, Python, install, git, sandbox, Node, "
                                       "file system, home, store, disk, memory, provider, local model) "
                                       "without using the network")
    dr.add_argument("--json", action="store_true", help="machine-readable output")
    dr.add_argument("--report", nargs="?", const="", default=None, metavar="PATH",
                    help="also write a plain-text report to send when stuck (no keys in it); default "
                         "~/Desktop/hera-doctor-report.txt on macOS, else the current directory")


def _verify_parser(sub) -> None:
    v = sub.add_parser("verify", help="verify a candidate commit against a frozen check set")
    v.add_argument("--task", required=True)
    v.add_argument("--checkset", required=True)
    v.add_argument("--commit", required=True)
    v.add_argument("--no-hidden", action="store_true",
                   help="run visible checks only; never exits 0 and is not a verification")
    v.add_argument("--allow-unsandboxed", action="store_true",
                   help="run with NO network or filesystem isolation if no sandbox mechanism exists")
    v.add_argument("--worker", metavar="NAME",
                   help="first run the visible checks on this worker (advice only), then verify here as usual; "
                        "hidden checks never leave this computer")


def _checks_parser(sub) -> None:
    ck = sub.add_parser("checks", help="author and freeze check sets")
    cksub = ck.add_subparsers(dest="ccmd", required=True)
    cf = cksub.add_parser("freeze", help="validate a hand-written check set on the base commit and freeze it")
    cf.add_argument("--task", required=True)
    cf.add_argument("--repo", required=True, help="path of the source repository (a local directory)")
    cf.add_argument("--spec", required=True, help="SPEC.toml with [[requirement]] and [[check]] tables")
    cf.add_argument("--base", help="base commit (full hash) for a new task; default: the repository's HEAD "
                                    "(an existing task keeps its base, and --base must then match it)")
    cf.add_argument("--summary", required=True, metavar="HASH",
                    help="hash of the approved requirements summary (`hera summary import`, `hera summary approve`)")
    cf.add_argument("--skip-validation", action="store_true", help="freeze without validating on the base commit")
    cf.add_argument("--allow-unsandboxed", action="store_true",
                    help="run with NO network or filesystem isolation if no sandbox mechanism exists")


def _run_parser(sub) -> None:
    rn = sub.add_parser("run", help="run a task from objective to verdict with the recovery ladder")
    rn.add_argument("--task", required=True)
    rn.add_argument("--checkset", required=True, help="check-set hash printed by `hera checks freeze`")
    rn.add_argument("--objective", required=True)
    rn.add_argument("--max-usd", type=_usd, help="per-task dollar cap (default: the budget in hera.toml)")
    rn.add_argument("--without-approved-summary", action="store_true",
                    help="run although the check set has no approved requirements summary (recorded in the "
                         "task's routing event)")
    rn.add_argument("--arm", choices=["hera", "bare"],
                    help="pilot arm (default: the task's recorded arm, else hera): `bare` makes exactly one "
                         "attempt with no retry, diagnosis or escalation; the oracle verifies it as usual")
    rn.add_argument("--tools", metavar="NAME[,NAME...]",
                    help="offer these approved tool packs to the implementer (at most 8; `hera tool list`); "
                         "fixed for the task: `hera task continue` reuses them")
    rn.add_argument("--allow-unsandboxed", action="store_true",
                    help="run with NO network or filesystem isolation if no sandbox mechanism exists")


def _summary_parser(sub) -> None:
    sm = sub.add_parser("summary", help="the requirements summary: import, show, approve, reject, list")
    smsub = sm.add_subparsers(dest="scmd", required=True)
    si = smsub.add_parser("import", help="read a SUMMARY.toml, store it under its hash and show the screen")
    si.add_argument("file")
    ss = smsub.add_parser("show", help="show the screen of a summary (by hash, or the task's latest)")
    ss.add_argument("hash", nargs="?")
    ss.add_argument("--task", help="the latest summary imported for this task")
    ss.add_argument("--full", action="store_true", help="wrap long lines instead of cutting them")
    sa = smsub.add_parser("approve", help="approve a summary (a human decides; refused while a question is unanswered)")
    sa.add_argument("hash")
    sa.add_argument("--by", required=True, help="who decides: human:<name>")
    sa.add_argument("--may-leave-machine", required=True, choices=["yes", "no"],
                    help="may this text leave the machine? Recorded only; nothing uses it yet")
    sj = smsub.add_parser("reject", help="reject a summary, with a note")
    sj.add_argument("hash")
    sj.add_argument("--by", required=True, help="who decides: human:<name>")
    sj.add_argument("--note", required=True)
    sl = smsub.add_parser("list", help="hash, task, state and decider of every summary")
    sl.add_argument("--task")


def _task_parser(sub) -> None:
    tk = sub.add_parser("task", help="inspect a task")
    tksub = tk.add_subparsers(dest="tcmd", required=True)
    ts = tksub.add_parser("status", help="show a task's events and its current status")
    ts.add_argument("id")
    tc = tksub.add_parser("continue", help="continue a task that stopped as BUDGET_CENSORED, PROVIDER_ERROR "
                                           "or (once resolved) AWAITING_DISPUTE")
    tc.add_argument("id")
    tc.add_argument("--max-usd", type=_usd,
                    help="per-task dollar cap for this continuation only (default: the budget in hera.toml)")
    tc.add_argument("--allow-unsandboxed", action="store_true",
                    help="run with NO network or filesystem isolation if no sandbox mechanism exists")
    tj = tksub.add_parser("judge", help="record a person's opinion of a PASSED task's change (right or wrong); "
                                        "changes no verdict, only the false-pass rate in `hera report`")
    tj.add_argument("id")
    tj.add_argument("--verdict", required=True, choices=["correct", "wrong"],
                    help="your judgement of the final change; a later judgement of the same task supersedes this one")
    tj.add_argument("--by", required=True, help="who judged: human:<name>")
    tj.add_argument("--note", help="why (one line, at most 500 characters)")


def _dispute_parser(sub) -> None:
    dp = sub.add_parser("dispute", help="list and resolve disputes about visible checks")
    dpsub = dp.add_subparsers(dest="dcmd", required=True)
    dl = dpsub.add_parser("list", help="id, task, check, requirement, status, opened time and argument")
    dl.add_argument("--open", action="store_true", help="only disputes that are still open")
    dr = dpsub.add_parser("resolve", help="close a dispute (a human decides)")
    dr.add_argument("id")
    dr.add_argument("--outcome", required=True, choices=["upheld", "check_amended", "requirement_amended"])
    dr.add_argument("--resolver", required=True, help="who decides: human:<name>")
    dr.add_argument("--new-checkset", help="check_amended only: hash of the frozen replacement check set")


def _report_parser(sub) -> None:
    rp = sub.add_parser("report", help="the learning ledger: pass rates, UNKNOWN rate, dollars per verified task")
    rp.add_argument("--since", help="only attempts started on or after this date (YYYY-MM-DD, local time)")
    rp.add_argument("--task", help="only this task")
    formats = rp.add_mutually_exclusive_group()
    formats.add_argument("--json", action="store_true", help="print the summary and every record as JSON")
    formats.add_argument("--html", metavar="PATH",
                         help="write a static, self-contained HTML report of the store (no script, no network) to PATH; "
                              "a bare file name goes under <HERA_HOME>/reports/. Prints the absolute path. "
                              "With --task or --since, shows matching finished attempts")
    rp.add_argument("--force", action="store_true", help="with --html: overwrite an existing file")


def _providers_parser(sub) -> None:
    pr = sub.add_parser("providers", help="list configured model providers or test one")
    psub = pr.add_subparsers(dest="pcmd", required=True)
    psub.add_parser("list", help="name, kind, tier, host and whether the key variable is set")
    pc = psub.add_parser("check", help="send one fixed test prompt to a provider and report what it can do")
    pc.add_argument("name")
    pc.add_argument("--full", action="store_true",
                    help="also test the token limit and a tool call round trip (4 tiny calls in all; "
                         "the cost ceiling is printed first)")


def _host_parser(sub) -> None:
    hs = sub.add_parser("host", help="the supervised local model host (needs [local_model].command)")
    hsub = hs.add_subparsers(dest="hcmd", required=True)
    hsub.add_parser("status", help="state, pid, port, context cap, free memory, restarts, last error")
    hsub.add_parser("start", help="load the model once to check it works, print its URL and context cap, "
                                  "then evict it (`hera run` loads it on demand)")
    hsub.add_parser("stop", help="evict the model if this process has it loaded")
    hsub.add_parser("reset", help="clear the `failed` state after the restart budget was used up")
    hr = hsub.add_parser("runtimes", help="which runtime ports (MLX, llama.cpp, Ollama, vLLM, external) are "
                                          "available, not installed or incompatible here, and what `auto` picks")
    hr.add_argument("--json", action="store_true", help="print the result as JSON")
    hk = hsub.add_parser("check", help="conformance check of the live local endpoint: model list, chat, "
                                       "tool call, max tokens, thinking off")
    hk.add_argument("--json", action="store_true", help="print the result as JSON")


def _probe_parser(sub) -> None:
    pb = sub.add_parser("probe", help="one real call with a fixed public prompt; prints the reply's shape as "
                                      "JSON, never its body")
    pbsub = pb.add_subparsers(dest="pbcmd", required=True)
    pa = pbsub.add_parser("api", help="one call to a remote provider through the gateway and the ledger "
                                      "(caps apply; refused without its key_env set)")
    pa.add_argument("dest", help="the provider name in hera.toml")
    pbsub.add_parser("local", help="one n_probs completion on the supervised local model host: are the "
                                   "option tokens' probabilities reported?")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        print(_GETTING_STARTED)
        return 0
    ap = argparse.ArgumentParser(prog="hera")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    _init_parser(sub)
    _status_parser(sub)
    _doctor_parser(sub)
    _verify_parser(sub)
    _checks_parser(sub)
    _run_parser(sub)
    _summary_parser(sub)
    _task_parser(sub)
    _dispute_parser(sub)
    _report_parser(sub)
    _providers_parser(sub)
    _host_parser(sub)
    _probe_parser(sub)
    _artifact_parser(sub)
    _dataset_parser(sub)
    _decisions_parser(sub)
    _exp_parser(sub)
    _tool_parser(sub)
    _worker_parser(sub)
    _pair_parser(sub)
    _jobs_parser(sub)
    _sim_parser(sub)
    _model_parser(sub)
    from .ui import watch as ui_watch
    ui_watch.add_parser(sub)
    from . import bench as bench_mod
    bench_mod.add_parser(sub)
    from . import setup_wizard
    setup_wizard.add_parser(sub)
    from .dacp import cli as dacp_cli
    dacp_cli.add_parser(sub)
    from .experiments import recovery_replay
    recovery_replay.add_parser(sub)
    a = ap.parse_args(argv)
    early = {"doctor": _doctor, "dacp": dacp_cli.run, "setup": setup_wizard.run, "watch": ui_watch.run,
             "bench": bench_mod.main, "recovery-critics": recovery_replay.run}
    if a.cmd in early:
        return early[a.cmd](a)
    if (a.cmd in ("run", "verify") or (a.cmd == "task" and a.tcmd == "continue")
            or (a.cmd == "checks" and not a.skip_validation)) and compat.is_native_windows():
        print(f"error: SandboxUnavailable: {compat.WSL2_MESSAGE}", file=sys.stderr)    # before any model call
        return 2
    handlers = {"artifact": _artifact, "dataset": _dataset, "decisions": _decisions, "exp": _exp, "tool": _tool,
                "worker": _worker, "pair": _pair, "jobs": _jobs, "sim": _sim, "model": _model, "host": _host,
                "verify": _verify, "providers": _providers, "probe": _probe, "checks": _checks_freeze, "run": _run,
                "summary": _summary, "task": _task, "dispute": _dispute, "report": _report, "init": _init,
                "status": _status}
    handler = handlers.get(a.cmd)
    return handler(a) if handler else 1


def _doctor(a) -> int:
    from . import doctor
    return doctor.run(as_json=a.json, report=a.report)


def _task(a) -> int:
    return {"continue": _task_continue, "judge": _task_judge}.get(a.tcmd, _task_status)(a)


def _dispute(a) -> int:
    return _dispute_list(a) if a.dcmd == "list" else _dispute_resolve(a)


def _init(a) -> int:
    home = paths.ensure_layout()
    conn = db.connect(paths.db_path())
    try:
        _backfill_never_leaving(conn)
    finally:
        conn.close()
    print(f"initialised {home}")
    return 0


def _status(a) -> int:
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return 1
    from .ui import views
    conn = db.connect(paths.db_path())
    ov = views.overview(conn)
    print(f"model calls: {ov.model_calls}  spend: ${ov.spend_usd:.4f}")
    print(f"transmissions: {ov.sent} sent, {ov.blocked} blocked")
    print("transmission log chain: " + ("intact" if ov.chain_ok else f"BROKEN at seq {ov.chain_bad_seq}"))
    return 0 if ov.chain_ok else 2


def _providers(a) -> int:
    """`hera providers list` and `hera providers check <name>`. Never prints a key."""
    import os
    from . import config
    from .ledger import Ledger
    from .privacy.gateway import Gateway
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore, label_builtin
    from .privacy.policy import load_policy
    from .privacy.scanners import BLOCKING, default_scanners
    from .providers.base import Message, ProviderBlocked, ProviderError
    from .providers.registry import build_providers, effective_url, host_attachments, key_present, url_host
    from .modelhost import HostSettings
    from .ledger import BudgetExceeded
    cfg_path = paths.config_path()
    if not cfg_path.exists() or not paths.db_path().exists():
        print(_not_ready_msg(cfg_path), file=sys.stderr)
        return 2
    try:
        cfg = config.load(cfg_path)
    except Exception as e:
        print(f"error: could not read the configuration: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if a.pcmd == "list":
        hs = HostSettings.from_config(cfg)
        if not cfg.providers:
            print("no providers configured")
        for name, spec in sorted(cfg.providers.items()):
            present = key_present(spec, os.environ)
            key = "n/a (local)" if present is None else ("yes" if present else "no")
            print(f"{name}  kind={spec.kind}  tier={spec.tier}  host={url_host(effective_url(spec)) or '-'}  "
                  f"key present: {key}")
        if hs.command:
            attached = host_attachments(cfg)
            print(f"model host: supervised on 127.0.0.1:{hs.port}, attached to: "
                  + (", ".join(attached) if attached else
                     "NOTHING (no provider of tier 'local' points at that address; the host would never be used)"))
        return 0
    conn = db.connect(paths.db_path())
    host = None
    try:
        try:
            policy = load_policy(paths.policy_dir() / "policy.toml")
        except Exception as e:
            print(f"error: policy.toml: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        labels = LabelStore(conn)
        gateway = Gateway(conn, labels, GrantStore(conn), {}, scanners=default_scanners(policy),
                          blocking=BLOCKING)
        ledger = Ledger(conn, cfg.budget, cfg.prices)
        built = build_providers(cfg, gateway, ledger, os.environ)
        host = built.host
        if a.name not in cfg.providers:
            print(f"error: no provider named {a.name!r} in the configuration", file=sys.stderr)
            return 2
        if a.name not in built:
            print(f"error: provider {a.name!r} is not available: {built.absent.get(a.name, 'unknown')}",
                  file=sys.stderr)
            return 2
        from .providers import check as pcheck
        from .providers.registry import dialect_of
        spec, provider = cfg.providers[a.name], built[a.name]
        dialect = dialect_of(spec)
        _print_dialect_notes(spec, dialect, url_host(effective_url(spec)))
        print(f"this check makes {4 if a.full else 1} call(s); at most "
              f"{pcheck.PLAIN_TOKENS + (pcheck.TOTAL_OUTPUT_TOKENS - pcheck.PLAIN_TOKENS if a.full else 0)} "
              f"output tokens in all, ceiling about ${pcheck.ceiling_usd(provider, full=a.full):.6f} "
              "(every call goes through the gateway and the ledger)")
        prompt = pcheck.PLAIN_PROMPT
        aid = "hera:providers-check:v1"
        label_builtin(labels, artefact_id=aid, data=prompt)
        try:
            reply = provider.complete([Message("user", aid, prompt)], max_tokens=pcheck.PLAIN_TOKENS,
                                      purpose="provider-check")
        except ProviderBlocked as e:
            print(f"error: the request was blocked: {e.reason}", file=sys.stderr)
            return 3
        except BudgetExceeded as e:
            print(f"error: not sent, {e.cap} cap reached", file=sys.stderr)
            return 3
        except ProviderError as e:
            # no HTTP status: the message is HERA's own text (never a provider body), so say why
            print(f"error: provider failed" + (f" (HTTP {e.status})" if e.status else f": {e}"), file=sys.stderr)
            if e.kind:
                print(f"  what it looks like: {e.kind}", file=sys.stderr)
            if e.shape:
                print(f"  response shape (keys and value types only; safe to paste to a developer): "
                      f"{e.shape}", file=sys.stderr)
            return 3
        row = conn.execute("SELECT usd FROM model_calls ORDER BY id DESC LIMIT 1").fetchone()
        usd = row["usd"] if row else 0.0
        u = reply.usage
        print(f"reply: {reply.text.strip()}")
        print(f"tokens: {u.input_tokens} in, {u.output_tokens} out"
              + ("" if reply.usage_reported else " (estimated: the provider reported no usage)"))
        print(f"cost: ${usd:.6f}")
        results = pcheck.full_results(provider, reply, labels) if a.full else pcheck.plain_results(reply)
        print("capabilities:")
        for r in results:
            note = r.note if r.status != "not tested" or r.note else ("run with --full" if not a.full else "")
            print(f"  {r.name:<30} {r.status}" + (f"  ({note})" if note else ""))
            if r.shape:
                print(f"    response shape (keys and value types only): {r.shape}")
        if a.full:
            total = conn.execute("SELECT COALESCE(SUM(usd),0) FROM model_calls WHERE purpose LIKE 'provider-check%'"
                                 ).fetchone()[0]
            print(f"cost of every check call so far: ${total:.6f}")
            if any(r.status == "fail" for r in results):
                return 4
        return 0
    finally:
        _evict_host(host)
        conn.close()


def _probe(a) -> int:
    """`hera probe api <dest>` / `hera probe local` (E0): one call with a fixed public prompt, the reply's
    shape printed as JSON (never a body or a key). api: exit 0 answered, 2 configuration or no key (nothing
    sent), 3 refused by a cap or the gateway, or failed. local: exit 0 option tokens present, 1 answered but
    unusable for score, 2 configuration, 3 no answer (the host could not start or did not reply)."""
    import json
    import os
    from . import config, probe
    from .modelhost import HostError, HostSettings, ModelHost
    from .providers.registry import host_attachments
    cfg_path = paths.config_path()
    if not cfg_path.exists() or (a.pbcmd == "api" and not paths.db_path().exists()):
        print(_not_ready_msg(cfg_path), file=sys.stderr)
        return 2
    try:
        cfg = config.load(cfg_path)
        settings = HostSettings.from_config(cfg)
    except Exception as e:
        print(f"error: could not read the configuration: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if a.pbcmd == "local":
        if not settings.command:
            print("error: no model host is configured: set [local_model].runtime or [local_model].command "
                  "in hera.toml", file=sys.stderr)
            return 2
        attached = host_attachments(cfg)
        model = settings.model or (cfg.providers[attached[0]].model if attached else "")
        host = ModelHost(settings, home=paths.ensure_layout())
        try:
            rep = probe.local_probe(host, model=model)
        except HostError as e:
            print(json.dumps({"ok": False, "response_shape": "", "option_tokens_present": False,
                              "usable_for_score": False, "error": str(e)}, indent=2, sort_keys=True))
            return 3
        finally:
            _evict_host(host)
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0 if rep["option_tokens_present"] else (1 if rep["ok"] else 3)
    if a.dest not in cfg.providers:
        print(f"error: no provider named {a.dest!r} in the configuration", file=sys.stderr)
        return 2
    why = probe.key_problem(a.dest, cfg.providers[a.dest], os.environ)
    if why:                                    # before anything is built: zero calls
        print(f"error: {why}", file=sys.stderr)
        return 2
    from .ledger import Ledger
    from .privacy.gateway import Gateway
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore
    from .privacy.policy import load_policy
    from .privacy.scanners import BLOCKING, default_scanners
    from .providers.registry import build_providers
    conn = db.connect(paths.db_path())
    host = None
    try:
        try:
            policy = load_policy(paths.policy_dir() / "policy.toml")
        except Exception as e:
            print(f"error: policy.toml: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        labels = LabelStore(conn)
        gateway = Gateway(conn, labels, GrantStore(conn), {}, scanners=default_scanners(policy),
                          blocking=BLOCKING)
        built = build_providers(cfg, gateway, Ledger(conn, cfg.budget, cfg.prices), os.environ)
        host = built.host
        if a.dest not in built:
            print(f"error: provider {a.dest!r} is not available: {built.absent.get(a.dest, 'unknown')}",
                  file=sys.stderr)
            return 2
        before = conn.execute("SELECT COALESCE(MAX(id),0) FROM model_calls").fetchone()[0]
        rep = probe.api_probe(built[a.dest], labels)
        rep["usd"] = conn.execute("SELECT COALESCE(SUM(usd),0) FROM model_calls WHERE id > ?",
                                  (before,)).fetchone()[0]
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0 if rep["ok"] else 3
    finally:
        _evict_host(host)
        conn.close()


def _print_dialect_notes(spec, dialect, host: str) -> None:
    """Which dialect applies, what the URL suggests, and any required header that is missing."""
    from .providers.dialects import suggest_dialect
    how = "named in hera.toml" if spec.dialect else "the default for this kind"
    if getattr(dialect, "exercised", ""):
        print(f"dialect: {dialect.name} ({how}); exercised against the real service: {dialect.exercised}")
    else:
        print(f"dialect: {dialect.name} ({how}); built from documentation only, never exercised against "
              "the real service")
    hint = suggest_dialect(effective_url_of(spec))
    if hint and hint != dialect.name:
        print(f"  suggestion: the URL looks like {hint}; add  dialect = \"{hint}\"  to [providers.{spec.name}] "
              "if it fits (nothing is changed automatically)")
    have = {k.lower() for k in spec.extra_headers}
    for h, v in dialect.required_headers.items():
        if h.lower() not in have and spec.dialect == "":
            print(f"  warning: this kind needs the header {h} (documented value {v}); add it under extra_headers")


def effective_url_of(spec) -> str:
    from .providers.registry import effective_url
    return effective_url(spec)


def format_event(ev: dict) -> str:
    """One line for a task event (never prints check ids of hidden checks: events hold none in text)."""
    k, d = ev["kind"], ev["detail"]
    if k == "routing":
        if d.get("blocked"):
            return "routing: no provider is permitted for this repository; nothing was sent"
        extra = f", skipped rungs: {', '.join(d['skipped_rungs'])}" if d.get("skipped_rungs") else ""
        if d.get("arm", "hera") != "hera":
            extra += f", arm {d['arm']}"
        if d.get("summary"):
            sm = str(d["summary"])
            extra += ", summary " + (sm[:12] if len(sm) == 64 else _clean(sm, 40))
        return f"routing: implementer runs on `{d['impl']}` (repository class {d['repo_class']}){extra}"
    if k == "attempt_started":
        return (f"attempt {d['attempt']} started: candidate {d['candidate']} on `{d['provider_key']}` "
                f"({d['kind']})")
    if k == "attempt_ended":
        return f"attempt {d['attempt']} ended: {d['status']} after {d['turns']} turn(s), ${d['usd']:.4f}"
    if k == "verified":
        return f"attempt {d['attempt']} verified: {d['verdict']} (receipt {d['receipt_id'][:12]})"
    if k == "retry":
        return f"retry: attempt {d['attempt']} continues candidate {d['candidate']} ({d['why']})"
    if k == "fresh_candidate":
        return f"fresh candidate {d['candidate']} for attempt {d['attempt']} on `{d['provider_key']}` ({d['why']})"
    if k == "escalate":
        return f"escalate: strong candidate {d['candidate']} for attempt {d['attempt']}"
    if k == "diagnosis":
        return "diagnosis: " + (f"skipped ({d['skipped']})" if d.get("skipped") else "received")
    if k == "dispute_filed":
        return f"dispute filed for attempt {d['attempt']} ({d['dispute_id']})"
    if k == "dispute_rejected":
        return f"dispute from attempt {d['attempt']} rejected"
    if k == "continued":
        extra = []
        if d.get("max_usd") is not None:
            extra.append(f"cap ${d['max_usd']:.4f} for this continuation")
        if d.get("checkset_hash"):
            extra.append(f"check set {d['checkset_hash'][:12]}")
        if d.get("dispute_id"):
            extra.append(f"dispute {d['dispute_id']}: {d.get('outcome')}")
        if d.get("summary"):
            extra.append(f"summary {d['summary']}")
        return (f"continued after {d.get('from_status')} ({d.get('reason')})"
                + (": " + ", ".join(extra) if extra else ""))
    if k == "human_judgement":
        return (f"judged {d.get('verdict')} by {_clean(str(d.get('by')), 80)}"
                + (f": {_clean(d['note'], 120)}" if d.get("note") else "") + " (a person's opinion; no verdict changed)")
    if k == "summary_override":
        return f"resumed ({d.get('via')}) without an approved requirements summary (override)"
    if k == "stopped":
        return f"stopped: {d['status']}" + (f" ({d['reason']})" if d.get("reason") else "")
    return k


def _not_ready_msg(cfg_path) -> str:
    """Which of the two missing pieces to fix first: no hera.toml, or no `hera init` yet."""
    if not cfg_path.exists():
        return f"no hera.toml at {cfg_path}; run `hera setup` (or copy config/hera.example.toml there)"
    return "not initialised; run `hera init` (your hera.toml is kept)"


def _open_db():
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return None
    return db.connect(paths.db_path())


def _pytest_missing() -> bool:
    """True when pytest cannot be imported in HERA's own Python (the one native pytest checks run with)."""
    import importlib.util
    return importlib.util.find_spec("pytest") is None


def _read_spec(spec_path):
    """SPEC.toml -> (requirements, checks, files, adapter name). ValueError names the problem, never
    file content. The optional top-level ``adapter`` ("pytest", the default, or "node") selects the
    adapter, and is the default ``runner`` of every check that does not name one."""
    import tomllib
    from pathlib import Path
    from .oracle.adapters import ADAPTER_NAMES
    from .oracle.model import NATIVE_RUNNER, DraftCheck, Requirement
    sp = Path(spec_path)
    with sp.open("rb") as fh:
        raw = tomllib.load(fh)
    adapter_name = raw.get("adapter", "pytest")
    if adapter_name not in ADAPTER_NAMES:
        raise ValueError("adapter: must be one of " + ", ".join(ADAPTER_NAMES))
    raw_reqs, raw_checks = raw.get("requirement", []), raw.get("check", [])
    if not isinstance(raw_reqs, list) or not all(isinstance(r, dict) for r in raw_reqs):
        raise ValueError("requirement: must be a list of tables")
    if not isinstance(raw_checks, list) or not all(isinstance(c, dict) for c in raw_checks):
        raise ValueError("check: must be a list of tables")
    reqs = []
    for i, r in enumerate(raw_reqs, 1):
        try:
            reqs.append(Requirement(str(r["id"]), str(r["text"])))
        except KeyError as e:
            raise ValueError(f"requirement[{i}]: missing key {e.args[0]!r}") from None
    base = sp.resolve().parent
    checks, files = [], {}
    for i, c in enumerate(raw_checks, 1):
        try:
            rel = str(c["file"])
            vis = str(c["visibility"])
            rids = c["requirements"]
            if not isinstance(rids, list) or not all(isinstance(x, str) for x in rids):
                raise ValueError(f"check[{i}].requirements: must be a list of requirement ids")
            checks.append(DraftCheck(str(c["id"]), tuple(rids), vis, rel,
                                     str(c["node"]), author_role=str(c.get("author_role", vis)),
                                     author_model=str(c.get("author_model", "human")),
                                     kind=str(c.get("kind", "new")),
                                     runner=str(c.get("runner", NATIVE_RUNNER[adapter_name]))))
        except KeyError as e:
            raise ValueError(f"check[{i}]: missing key {e.args[0]!r}") from None
        target = (base / rel).resolve()
        if base not in target.parents or not target.is_file():
            raise ValueError("check.file: must name a file inside the spec's directory")
        files[rel] = target.read_bytes()
    return reqs, checks, files, adapter_name


def _checks_freeze(a) -> int:
    """Exit 0 when frozen, 3 when validation refused the check set, 2 for an error."""
    import os
    import tempfile
    import time
    from pathlib import Path
    from .oracle import checkstore
    from .oracle.adapters import get_adapter
    from .oracle.summary import approved_summary_for, canonical_json, requirement_diff
    from .oracle.validation import validate_on_base
    from .privacy.policy import load_policy
    from .workspace import TaskRepo, _rm_tree
    conn = _open_db()
    if conn is None:
        return 2
    scratch_home = None
    old_home = os.environ.get("HERA_HOME")
    checkouts = []
    repo = None
    health = None
    try:
        try:
            reqs, checks, files, adapter_name = _read_spec(a.spec)
            summary = approved_summary_for(conn, a.task, a.summary)
            differing = requirement_diff(summary, reqs)
            if differing:
                raise ValueError("the approved summary and the spec disagree on requirement(s) "
                                 + ", ".join(differing) + " (ids and texts must be exactly equal)")
            try:
                repo = TaskRepo.open(a.task)
                if a.base and a.base.lower() != repo.base_commit:
                    raise ValueError("the task already exists with a different base commit")
                origin = repo.source()          # meta.json, which candidate code cannot rewrite
                if not origin:                  # an older workspace: fall back to the clone's origin
                    r = repo._g(["config", "--get", "remote.origin.url"], check=False)
                    origin = r.stdout.decode().strip() if r.returncode == 0 else ""
                if not origin:
                    raise ValueError("the task workspace does not record its source repository, so it cannot be checked")
                source = Path(origin)
                given = Path(a.repo).expanduser()
                try:                            # the same folder, however its name is spelled (case, Unicode form)
                    same = os.path.samefile(given, source)
                except OSError:                 # one side is gone: only an exact path match counts
                    same = given.resolve() == source
                if not same:
                    raise ValueError("the task already exists with a different source repository "
                                     f"(it was frozen from {source})")
            except FileNotFoundError:
                repo = TaskRepo.create(a.task, a.repo, a.base)
                source = Path(a.repo).expanduser().resolve()
            adapter = get_adapter(adapter_name)
            if not a.skip_validation:
                scratch_home = tempfile.mkdtemp(prefix="hera-validate-")
                os.environ["HERA_HOME"] = scratch_home          # the draft is frozen in a scratch store
                scratch = db.connect(":memory:")
                draft = checkstore.freeze(scratch, task_id=a.task, requirements=reqs, checks=checks, files=files,
                                          adapter=adapter_name)

                def factory():
                    co = repo.verification_checkout(repo.base_commit)
                    checkouts.append(co)
                    return (co, repo.read_tree(repo.base_commit, adapter.is_protected),
                            repo.read_links(repo.base_commit, adapter.is_protected))
                report = validate_on_base(adapter, factory, draft, runs=3, allow_unsandboxed=a.allow_unsandboxed)
                for v in report.checks:
                    print(f"check {v.check_id}: {v.health.value} ({v.rule}: {v.reason})")
                no_pytest = adapter_name == "pytest" and _pytest_missing()
                if report.environment_broken:
                    if no_pytest:
                        print(f"pytest is not installed in HERA's environment; fix: {sys.executable} -m pip install pytest")
                    print("the validation environment is broken (a sentinel, timeout or result-file problem)")
                if not report.ok:
                    if no_pytest:   # freezing anyway would freeze checks nothing can run: do not suggest it
                        print("not frozen: the check set did not validate on the base commit")
                    else:
                        print("not frozen: the check set did not validate on the base commit "
                              "(use --skip-validation to freeze anyway)")
                    return 3
                health = report.health_rows()
        finally:
            if old_home is None:
                os.environ.pop("HERA_HOME", None)
            else:
                os.environ["HERA_HOME"] = old_home
            for co in checkouts:
                try:
                    repo.cleanup_verification(co)
                except Exception:
                    pass
            if scratch_home:
                _rm_tree(Path(scratch_home))
        cs = checkstore.freeze(conn, task_id=a.task, requirements=reqs, checks=checks, files=files,
                               adapter=adapter_name, summary_text=canonical_json(summary), summary_hash=a.summary.lower(),
                               health=health)
        stored = checkstore.health_counts(conn, cs.hash)
        by_id = {r["id"]: r["health"] for r in conn.execute(
            "SELECT id, health FROM checks WHERE checkset_hash=?", (cs.hash,))}
        policy = load_policy(paths.policy_dir() / "policy.toml")
        repo_id = policy.repo_for_path(source) or ""      # the workspace's own source
        conn.execute("INSERT OR IGNORE INTO tasks(id, repo_id, objective, status, created_at, updated_at) "
                     "VALUES(?,?,NULL,'new',?,?)", (a.task, repo_id, time.time(), time.time()))
        conn.execute("UPDATE tasks SET repo_id=? WHERE id=? AND (repo_id IS NULL OR repo_id='')",
                     (repo_id, a.task))
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if health is None:                       # --skip-validation: say what was stored, per check
        for check in cs.checks:
            print(f"check {check.check_id}: {by_id.get(check.check_id) or 'valid'} (not validated on the base commit)")
    line = checkstore.health_line(stored)
    if line:
        print(line)
    if cs.uncovered:
        print("note: requirement(s) with no check: " + ", ".join(cs.uncovered))
    if not repo_id:
        print("note: the repository is not in the privacy policy, so it counts as sensitive and "
              "no remote provider will be used for it")
    print(f"summary: {a.summary.lower()[:12]} (approved)")
    print(f"check-set hash: {cs.hash}")
    return 0


def _run(a) -> int:
    """Exit 0 for PASSED, 3 for any other final status, 2 for a configuration error."""
    import dataclasses
    import os
    from . import config
    from .agent.orchestrator import TaskConfigError, TaskSpec, load_events, run_task, select_roles
    from .ledger import Ledger
    from .oracle import checkstore
    from .privacy.gateway import Gateway
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore
    from .privacy.policy import load_policy
    from .privacy.scanners import BLOCKING, default_scanners
    from .providers.registry import build_providers
    from .workspace import TaskRepo
    cfg_path = paths.config_path()
    if not cfg_path.exists() or not paths.db_path().exists():
        print(_not_ready_msg(cfg_path), file=sys.stderr)
        return 2
    try:
        cfg = config.load(cfg_path)
    except Exception as e:
        print(f"error: could not read the configuration: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    conn = db.connect(paths.db_path())
    host = None
    try:
        try:
            cs = checkstore.load(conn, a.checkset)
        except KeyError:
            print("error: unknown check set; run `hera checks freeze` first", file=sys.stderr)
            return 2
        if cs.task_id != a.task:
            print("error: that check set belongs to a different task", file=sys.stderr)
            return 2
        earlier = next((e["detail"].get("checkset_hash") for e in load_events(conn, a.task)
                        if e["kind"] == "routing"), None)
        if earlier and earlier != cs.hash:
            print("error: this task ran against another check set; after an amended check use "
                  "`hera task continue`; otherwise start a new task id", file=sys.stderr)
            return 2
        tools = _resolve_tools(conn, a.tools)
        if tools is None:
            return 2
        summary_note = _summary_for_run(conn, cs, a.without_approved_summary)
        if summary_note is None:
            return 2
        row = conn.execute("SELECT repo_id FROM tasks WHERE id=?", (a.task,)).fetchone()
        repo_id = (row["repo_id"] if row else "") or ""
        policy = load_policy(paths.policy_dir() / "policy.toml")
        labels = LabelStore(conn)
        gateway = Gateway(conn, labels, GrantStore(conn), {}, scanners=default_scanners(policy), blocking=BLOCKING)
        budget = cfg.budget if a.max_usd is None else dataclasses.replace(cfg.budget, per_task_usd=a.max_usd)
        ledger = Ledger(conn, budget, cfg.prices)
        built = build_providers(cfg, gateway, ledger, os.environ)
        host = built.host
        roles = select_roles(built)
        if "default" not in roles and "local" not in roles:
            why = "; ".join(f"{n}: {r}" for n, r in sorted(built.absent.items())) or "none configured"
            print(f"error: no provider for the default tier ({why})", file=sys.stderr)
            return 2
        repo = TaskRepo.open(a.task)
        spec = TaskSpec(task_id=a.task, repo=repo, base_commit=repo.base_commit, checkset=cs,
                        objective=a.objective, repo_id=repo_id, limits=cfg.recovery,
                        allow_unsandboxed=a.allow_unsandboxed, summary=summary_note, arm=a.arm, tools=tools)
        out = run_task(conn, spec, providers=built, policy=policy,
                       on_event=lambda ev: print(f"[{ev['seq']}] {format_event(ev)}", flush=True),
                       tool_env=os.environ, provider_key_envs=_provider_key_envs(cfg))
    except (TaskConfigError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:                      # store, workspace, sandbox or resume problems
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        _evict_host(host)
        conn.close()
    return _print_outcome(out)


def _resolve_tools(conn, arg):
    """`--tools a,b` as pack hashes (docs/TOOLS.md section 5): each name is the pack of that name whose
    latest decision is an approval, the most recently approved if there are several. At most 8 names,
    none repeated. Prints the problem and returns None for an unknown, unapproved or repeated name or
    too many; nothing is recorded then. No flag: the empty set."""
    from .agent.orchestrator import MAX_TOOLS
    from .toolpacks import store as TS
    if arg is None:
        return ()
    names = [n.strip() for n in arg.split(",")]
    problem = None
    if any(not n for n in names):
        problem = "--tools: an empty name; give names separated by commas"
    elif len(names) > MAX_TOOLS:
        problem = f"--tools: at most {MAX_TOOLS} tool packs"
    elif len(set(names)) != len(names):
        problem = "--tools: a name is repeated: " + next(n for n in names if names.count(n) > 1)
    hashes = []
    for n in names if problem is None else ():
        h = TS.approved_by_name(conn, n)
        if h is None:
            problem = (f"--tools: no tool pack named {n!r} is approved; `hera tool list --name {n}`"
                       if TS.list_packs(conn, n) else
                       f"--tools: unknown tool pack {n!r}; import it with `hera tool import FILE`")
            break
        hashes.append(h)
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return None
    return tuple(hashes)


def _provider_key_envs(cfg) -> list[str]:
    """The providers' key variables: an http tool pack may never send one of them."""
    return sorted({p.key_env for p in cfg.providers.values() if p.key_env})


def _summary_for_run(conn, cs, override: bool):
    """What `hera run` records about the requirements summary: its hash when the check set was frozen
    against an approved one (and it still is), else "not approved (override)" when the person passed
    --without-approved-summary. Otherwise prints how to fix it and returns None."""
    from .agent.orchestrator import SUMMARY_OVERRIDE
    from .oracle import checkstore
    from .oracle.summary import approved_summary_for
    sh = checkstore.summary_hash_of(conn, cs.hash)
    try:
        if sh is None:
            raise ValueError("the check set was frozen without a requirements summary")
        approved_summary_for(conn, cs.task_id, sh)
        return sh
    except ValueError as e:
        if override:
            return SUMMARY_OVERRIDE
        fix = (f"approve it: `hera summary approve {sh} --by human:<name> --may-leave-machine yes|no`"
               if sh else
               "write a SUMMARY.toml, `hera summary import FILE`, `hera summary approve HASH --by human:<name> "
               "--may-leave-machine yes|no`, then freeze again with `hera checks freeze ... --summary HASH`")
        print(f"error: no approved requirements summary for this check set ({e}). To fix: {fix}. "
              "To run anyway: --without-approved-summary (recorded in the task's log).", file=sys.stderr)
        return None


def _print_outcome(out) -> int:
    lv = next((e["detail"] for e in reversed(out.events) if e["kind"] == "verified"), None)
    print(f"status: {out.status}")
    print(f"verdict: {out.verdict or 'none'}")
    print(f"attempts: {out.attempts}")
    print(f"spent: ${out.usd:.4f}")
    if lv:
        if lv["in_process_only"]:
            print("in_process_only: " + ", ".join(lv["in_process_only"])
                  + " (these requirements rest only on in-process checks, which a candidate can forge)")
        for n in lv["notes"]:
            if "WITHOUT sandbox" in n:
                print(f"note: {n}")
        print(f"receipt: {out.receipt_id}")
    if out.final_commit:
        print(f"final commit: {out.final_commit}")
    return 0 if out.status == "PASSED" else 3


def _task_continue(a) -> int:
    """Exit 0 for PASSED, 3 for any other final status or a refusal (nothing is logged then), 2 for a
    configuration error."""
    import os
    from . import config
    from .agent.orchestrator import (ContinueRefused, TaskConfigError, TaskSpec, continue_task, select_roles,
                                     task_checkset_hash)
    from .ledger import Ledger
    from .oracle import checkstore
    from .privacy.gateway import Gateway
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore
    from .privacy.policy import load_policy
    from .privacy.scanners import BLOCKING, default_scanners
    from .providers.registry import build_providers
    from .workspace import TaskRepo
    cfg_path = paths.config_path()
    if not cfg_path.exists() or not paths.db_path().exists():
        print(_not_ready_msg(cfg_path), file=sys.stderr)
        return 2
    try:
        cfg = config.load(cfg_path)
    except Exception as e:
        print(f"error: could not read the configuration: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    conn = db.connect(paths.db_path())
    host = None
    try:
        row = conn.execute("SELECT objective, repo_id FROM tasks WHERE id=?", (a.id,)).fetchone()
        if row is None or not row["objective"]:
            print(f"error: no such task: {a.id}", file=sys.stderr)
            return 2
        h = task_checkset_hash(conn, a.id)
        if h is None:
            print("error: cannot tell which check set the task uses", file=sys.stderr)
            return 2
        cs = checkstore.load(conn, h)
        policy = load_policy(paths.policy_dir() / "policy.toml")
        labels = LabelStore(conn)
        gateway = Gateway(conn, labels, GrantStore(conn), {}, scanners=default_scanners(policy), blocking=BLOCKING)
        ledger = Ledger(conn, cfg.budget, cfg.prices)
        built = build_providers(cfg, gateway, ledger, os.environ)
        host = built.host
        roles = select_roles(built)
        if "default" not in roles and "local" not in roles:
            why = "; ".join(f"{n}: {r}" for n, r in sorted(built.absent.items())) or "none configured"
            print(f"error: no provider for the default tier ({why})", file=sys.stderr)
            return 2
        repo = TaskRepo.open(a.id)
        spec = TaskSpec(task_id=a.id, repo=repo, base_commit=repo.base_commit, checkset=cs,
                        objective=row["objective"], repo_id=row["repo_id"] or "", limits=cfg.recovery,
                        allow_unsandboxed=a.allow_unsandboxed)
        try:
            out = continue_task(conn, a.id, spec=spec, providers=built, policy=policy, max_usd=a.max_usd,
                                on_event=lambda ev: print(f"[{ev['seq']}] {format_event(ev)}", flush=True),
                                tool_env=os.environ, provider_key_envs=_provider_key_envs(cfg))
        except ContinueRefused as e:
            print(f"not continued: {e}", file=sys.stderr)
            return 3
    except (TaskConfigError, FileNotFoundError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        _evict_host(host)
        conn.close()
    return _print_outcome(out)


_STATUS_WORDS = {"available": "available", "not_installed": "not installed", "incompatible": "incompatible"}


def _host_runtimes(a, settings) -> int:
    """`hera host runtimes [--json]`: every runtime port as available / not installed / incompatible with
    the reason, and which one `runtime = "auto"` would run. Reads the machine (the capability probe);
    starts nothing."""
    import json
    from . import runtimes
    from .modelhost import HostSettings
    s = settings or HostSettings()
    rec = runtimes.probe_record()
    sel = runtimes.select_ports(rec, runtimes.ModelSpec(s.model, s.model_format, s.model_thinks))
    configured = (f'runtime = "{s.runtime}"' if s.runtime else
                  "a raw command (no runtime port)" if s.command else "nothing (no [local_model].runtime)")
    machine = {"os": rec.os, "arch": rec.arch, "wsl2": rec.wsl2, "backends": [b.name for b in rec.backends],
               "ram_total_gb": rec.ram_total_gb}
    ports = [{**v.to_dict(), "name": runtimes.BY_ID[v.port_id].display_name} for v in sel.ranked]
    if a.json:
        print(json.dumps({"machine": machine, "configured": configured, "model_thinks": s.model_thinks,
                          "model_format": s.model_format, "ports": ports, "auto_pick": sel.pick,
                          "auto_why": sel.why}, indent=2, sort_keys=True))
        return 0
    print(f"machine: {rec.os or '?'} {rec.arch or '?'}{' (WSL2)' if rec.wsl2 else ''}, backends: "
          f"{', '.join(machine['backends']) or 'none seen'}, RAM {rec.ram_total_gb or '?'} GB")
    print(f"configured: {configured}; model assumed to think by default: {'yes' if s.model_thinks else 'no'}")
    for p in ports:
        print(f"  {p['port']:<10} {_STATUS_WORDS[p['status']]:<14} {p['reason']}")
    print(f"auto would pick: {sel.pick or 'nothing'} ({sel.why})")
    return 0


def _host_check(a, cfg) -> int:
    """`hera host check [--json]`: the conformance check against the live local endpoint, through the
    local provider. Exit 0 all pass, 1 any fail, 2 configuration, 3 the host cannot start."""
    import os
    from . import hostcheck
    from .ledger import Ledger
    from .modelhost import HostError, loopback_url
    from .privacy.gateway import Gateway
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore
    from .providers.registry import build_providers, host_attachments
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return 2
    attached = host_attachments(cfg)
    if not attached:
        from .doctor import url_origin
        from .modelhost import HostSettings
        from .providers.registry import effective_url
        port = HostSettings.from_config(cfg).port
        seen = sorted({url_origin(effective_url(p)) for p in cfg.providers.values()
                       if p.tier == "local" and effective_url(p)})   # origins only: never paths or credentials
        print(f"error: no provider of tier 'local' (kind openai_compat) points at the model host's "
              f"{loopback_url(port)}; add one to hera.toml"
              + (f" (local providers point at: {', '.join(seen)})" if seen else ""), file=sys.stderr)
        return 2
    conn = db.connect(paths.db_path())
    host = None
    try:
        gateway = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
        built = build_providers(cfg, gateway, Ledger(conn, cfg.budget, cfg.prices), os.environ)
        host = built.host
        if attached[0] not in built:
            print(f"error: provider {attached[0]!r} is not available: {built.absent.get(attached[0], 'unknown')}",
                  file=sys.stderr)
            return 2
        try:
            items = hostcheck.run_checks(host, built[attached[0]])
        except HostError as e:
            print(f"error: {e}", file=sys.stderr)
            return 3
        st = host.status()
        runtime = st.get("runtime", "command")
        url = loopback_url(host.settings.port)
        print(hostcheck.to_json(items, runtime=runtime, url=url) if a.json
              else hostcheck.format_text(items, runtime=runtime, url=url))
        return 0 if all(i.ok for i in items) else 1
    finally:
        _evict_host(host)
        conn.close()


def _evict_host(host) -> None:
    """End of a run: the model must not stay in memory. Never raises."""
    if host is None:
        return
    try:
        host.evict("run ended")
    except Exception:
        pass


def _host(a) -> int:
    """`hera host status|start|stop|reset`. Exit 2 when no [local_model].command is configured, 3 when
    the host cannot start. The supervisor lives inside one process, so `start` is a load check (it
    evicts again) and `stop` only affects a host loaded by this same process; see docs/MODELHOST.md."""
    from . import config
    from .modelhost import HostError, HostSettings, ModelHost
    cfg_path = paths.config_path()
    if not cfg_path.exists():
        if a.hcmd == "runtimes":
            return _host_runtimes(a, None)
        print(f"no hera.toml; copy config/hera.example.toml to {cfg_path}", file=sys.stderr)
        return 2
    try:
        cfg = config.load(cfg_path)
        settings = HostSettings.from_config(cfg)
    except Exception as e:
        print(f"error: could not read the configuration: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if a.hcmd == "runtimes":
        return _host_runtimes(a, settings)
    if not settings.command:
        print("no model host is configured: set [local_model].runtime or [local_model].command in hera.toml",
              file=sys.stderr)
        return 2
    if a.hcmd == "check":
        return _host_check(a, cfg)
    host = ModelHost(settings, home=paths.ensure_layout())
    if a.hcmd == "status":
        for k, v in host.status().items():
            print(f"{k}: {v}")
        return 0
    if a.hcmd == "reset":
        try:
            host.reset()
        except HostError as e:
            print(f"error: {e}", file=sys.stderr)
            return 3
        print("reset: the host can start again")
        return 0
    if a.hcmd == "stop":
        try:
            host.evict("hera host stop")
        except HostError as e:
            print(f"error: {e}", file=sys.stderr)
            return 3
        st = host.status()
        print("stopped: nothing of this process is loaded")
        if st["port_in_use"]:
            print(f"note: something is listening on 127.0.0.1:{settings.port}; HERA did not start it "
                  "and will not touch or use it")
        return 0
    try:
        with host.lease() as lease:
            print(f"url: {lease.url}")
            print(f"context cap: {lease.context_cap} tokens")
            print(f"pid: {host.status()['pid']}")
    except HostError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    finally:
        _evict_host(host)
    print("evicted again: `hera run` loads the model when a local provider needs it")
    return 0


def _clean(text: str, limit: int) -> str:
    """One line of printable text (a dispute argument is written by a model)."""
    flat = " ".join(str(text or "").split())
    return "".join(ch if ch.isprintable() else "?" for ch in flat)[:limit]


def _utc(ts) -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(ts)) if ts else "-"


def _dispute_list(a) -> int:
    conn = _open_db()
    if conn is None:
        return 2
    try:
        rows = conn.execute("SELECT * FROM disputes" + (" WHERE status='open'" if a.open else "")
                            + " ORDER BY opened_at, id").fetchall()
    finally:
        conn.close()
    if not rows:
        print("no open disputes" if a.open else "no disputes")
        return 0
    for r in rows:
        line = (f"{r['id']}  task={r['task_id']}  check={r['check_id']}  requirement={r['requirement_id']}  "
                f"status={r['status']}  opened={_utc(r['opened_at'])}")
        if r["status"] != "open":
            line += f"  outcome={r['outcome']}  resolver={_clean(r['resolver'], 80)}"
        print(line)
        print(f"  argument: {_clean(r['argument'], 200)}")
    return 0


def _dispute_resolve(a) -> int:
    """Exit 0 when resolved, 2 for a refusal or an error (the dispute is left as it was)."""
    from .oracle.disputes import resolve_dispute
    who = a.resolver.strip()
    if not who.startswith("human:") or not who[len("human:"):].strip():
        print("error: from the command line the resolver must be a person: --resolver human:<name>", file=sys.stderr)
        return 2
    if a.new_checkset and a.outcome != "check_amended":
        print("error: --new-checkset only goes with --outcome check_amended", file=sys.stderr)
        return 2
    if a.outcome == "check_amended" and not a.new_checkset:
        print("error: --outcome check_amended needs --new-checkset HASH (freeze the amended check set first)",
              file=sys.stderr)
        return 2
    conn = _open_db()
    if conn is None:
        return 2
    try:
        row = conn.execute("SELECT * FROM disputes WHERE id=?", (a.id,)).fetchone()
        if row is None:
            print(f"error: no such dispute: {a.id}", file=sys.stderr)
            return 2
        if row["status"] != "open":
            print("error: dispute is already resolved", file=sys.stderr)
            return 2
        if a.outcome == "check_amended":
            cs = conn.execute("SELECT task_id FROM checksets WHERE hash=?", (a.new_checkset,)).fetchone()
            if cs is None:
                print("error: unknown check set: freeze the amended check set first", file=sys.stderr)
                return 2
            if cs["task_id"] != row["task_id"]:
                print("error: that check set belongs to a different task", file=sys.stderr)
                return 2
        models = [r["model_id"] for r in conn.execute(
            "SELECT DISTINCT model_id FROM attempts WHERE task_id=? AND model_id IS NOT NULL AND model_id != ''",
            (row["task_id"],))]
        try:
            resolve_dispute(conn, a.id, outcome=a.outcome, resolver=who, implementer_model=models,
                            new_checkset_hash=a.new_checkset)
        except (ValueError, KeyError) as e:
            print(f"error: {e.args[0] if e.args else e}", file=sys.stderr)
            return 2
        task = row["task_id"]
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(f"dispute {a.id} resolved: {a.outcome} by {who}")
    print(f"the task can now be continued: hera task continue {task}")
    return 0


def _report_html(a, *, since: float | None = None) -> int:
    import time
    from pathlib import Path
    from .ui import html as ui_html
    from .ui import readonly
    target = Path(a.html)
    if target.name == a.html:                     # a bare file name: under <HERA_HOME>/reports/
        target = paths.hera_home() / "reports" / a.html
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"error: could not create the HTML reports folder ({type(exc).__name__})", file=sys.stderr)
            return 2
    elif not target.parent.is_dir():
        print(f"error: the folder {target.parent} does not exist", file=sys.stderr)
        return 2
    if target.exists() and not a.force:
        print(f"error: {target} exists; give --force to overwrite it", file=sys.stderr)
        return 2
    try:
        conn = readonly.open_readonly()
    except FileNotFoundError:
        print("not initialised; run `hera init`", file=sys.stderr)
        return 2
    except readonly.SchemaMismatch as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        conn.execute("BEGIN")  # Keep all report reads in one snapshot until the connection closes.
        generated_at = time.time()
        if a.task is not None or since is not None:
            doc = ui_html.render_attempts(conn, generated_at=generated_at, task_id=a.task, since=since)
        else:
            doc = ui_html.render(ui_html.collect_all(conn), generated_at=generated_at)
    finally:
        conn.close()
    try:
        ui_html.publish(target, doc.encode("utf-8"), force=a.force)
    except FileExistsError:
        print(f"error: {target} exists; give --force to overwrite it", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: cannot write HTML report to {target} ({type(exc).__name__})", file=sys.stderr)
        return 2
    print(target.resolve())
    return 0


def _parse_report_cutoff(value: str) -> float:
    import re
    from datetime import datetime

    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("expected YYYY-MM-DD")
    return datetime.fromisoformat(value).timestamp()


def _report(a) -> int:
    import json
    from . import report
    if a.force and not a.html:
        print("error: --force requires --html", file=sys.stderr)
        return 2
    if a.html == "":
        print("error: --html requires a nonempty destination", file=sys.stderr)
        return 2
    since = None
    if a.since is not None:
        try:
            since = _parse_report_cutoff(a.since)
        except (ValueError, OverflowError, OSError):
            print("error: --since must be a date like 2026-11-01", file=sys.stderr)
            return 2
    if a.html:
        return _report_html(a, since=since)
    conn = _open_db()
    if conn is None:
        return 2
    try:
        recs = report.attempt_records(conn, since=since, task_id=a.task)
        health = report.check_health(conn, sorted({r.task_id for r in recs}))
    finally:
        conn.close()
    summ = report.summary(recs)
    if a.json:
        print(json.dumps({"summary": summ, "check_health": health, "attempts": [r.to_dict() for r in recs]}, indent=2, sort_keys=True))
    else:
        print(report.render_summary(summ))
        if health["weak"]:
            print(f"weak checks: {health['weak']} of {health['checks']} in the check sets of "
                  f"{len(health['tasks_with_weak'])} task(s): {', '.join(health['tasks_with_weak'])} "
                  f"(a weak check passes before the change)")
    return 0


def _summary(a) -> int:
    """`hera summary import|show|approve|reject|list`. Exit 0 on success, 2 for an error or a refusal
    (nothing is recorded then)."""
    from .oracle import summary as sm
    conn = _open_db()
    if conn is None:
        return 2
    try:
        try:
            if a.scmd == "import":
                s = sm.load_summary(a.file)
                h = sm.import_summary(conn, s)
                print(f"summary hash: {h}")
                print(sm.render(s, sm.state(conn, h)[1]))
            elif a.scmd == "show":
                if bool(a.hash) == bool(a.task):
                    raise ValueError("give a summary hash or --task ID, not both and not neither")
                h = a.hash or sm.latest_for_task(conn, a.task)
                if h is None:
                    raise ValueError("no summary has been imported for that task")
                print(sm.render(sm.get_summary(conn, h), sm.state(conn, h)[1], full=a.full))
            elif a.scmd == "approve":
                d = sm.decide(conn, a.hash, sm.APPROVED, a.by, may_leave_machine=(a.may_leave_machine == "yes"))
                print(f"approved {d.summary_hash} by {d.decider}; text may leave the machine: "
                      f"{'yes' if d.may_leave_machine else 'no'}")
            elif a.scmd == "reject":
                d = sm.decide(conn, a.hash, sm.REJECTED, a.by, note=a.note)
                print(f"rejected {d.summary_hash} by {d.decider}")
            else:
                rows = sm.list_summaries(conn, a.task)
                if not rows:
                    print("no summaries")
                for r in rows:
                    d = r["decision"]
                    print(f"{r['hash']}  task={r['task_id']}  state={'not approved' if d is None else d.decision}"
                          + ("" if d is None else f"  by={_clean(d.decider, 80)}") + f"  imported={_utc(r['created_at'])}")
        except (ValueError, OSError) as e:
            print(f"error: {e.args[0] if isinstance(e, ValueError) and e.args else e}", file=sys.stderr)
            return 2
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    return 0


def _task_summary_line(conn, task_id: str) -> str:
    """`summary: <hash> <state>` for the check set the task currently uses."""
    from .agent.orchestrator import task_checkset_hash
    from .oracle import checkstore
    from .oracle.summary import APPROVED, state
    h = task_checkset_hash(conn, task_id)
    sh = checkstore.summary_hash_of(conn, h) if h else None
    if sh is None:
        return "summary: none (the check set was frozen without a requirements summary)"
    st, d = state(conn, sh)
    if st == APPROVED:
        return f"summary: {sh} approved by {_clean(d.decider, 80)} (text may leave the machine: " \
               f"{'yes' if d.may_leave_machine else 'no'})"
    return f"summary: {sh} NOT APPROVED ({'no decision yet' if st == 'none' else st})"


def _task_health_line(conn, task_id: str) -> str | None:
    """The check-health line of the task's current check set (None when all valid or no check set)."""
    from .agent.orchestrator import task_checkset_hash
    from .oracle import checkstore
    h = task_checkset_hash(conn, task_id)
    return checkstore.health_line(checkstore.health_counts(conn, h)) if h else None


def _task_judge(a) -> int:
    """`hera task judge`: record a person's opinion for the false-pass rate. Exit 0 when recorded, 2 for a
    refusal or an error (nothing is logged then)."""
    from .agent.orchestrator import JudgementRefused, judge_task
    conn = _open_db()
    if conn is None:
        return 2
    try:
        ev = judge_task(conn, a.id, a.verdict, a.by.strip(), a.note)
    except JudgementRefused as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(f"recorded: task {a.id} judged {a.verdict} by {a.by.strip()} (event {ev['seq']}); "
          "this is a person's opinion and changes no verdict")
    return 0


def _task_status(a) -> int:
    import json
    from .ui import views
    conn = _open_db()
    if conn is None:
        return 2
    try:
        tv = views.task_events(conn, a.id, limit=None)
        events = [{"seq": e.seq, "at": e.at, "kind": e.kind, "detail": json.loads(e.detail_json or "{}")}
                  for e in tv.events]
        summary_line = _task_summary_line(conn, a.id)
        health_line = _task_health_line(conn, a.id)
    finally:
        conn.close()
    if tv.status is None and not events:
        print(f"error: no such task: {a.id}", file=sys.stderr)
        return 2
    print(summary_line)
    if health_line:
        print(health_line)
    for ev in events:
        print(f"[{ev['seq']}] {format_event(ev)}")
    print(f"status: {tv.status if tv.status is not None else 'unknown'}")
    return 0


def _verify(a) -> int:
    """Exit 0 only for a full PASS (hidden checks run), 3 for any other verdict or for any --no-hidden run,
    2 for an environment or store error."""
    from .oracle import checkstore
    from .oracle.adapters import get_adapter
    from .oracle.verify import render_feedback, verify
    from .workspace import TaskRepo
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return 2
    conn = db.connect(paths.db_path())
    advisory = None
    try:
        repo = TaskRepo.open(a.task)
        cs = checkstore.load(conn, a.checkset)
        if getattr(a, "worker", None):
            advisory = _verify_on_worker(conn, repo, cs, a)
            if advisory is None:
                return 2
        out = verify(conn, repo, cs, a.commit, adapter=get_adapter(cs.adapter), include_hidden=not a.no_hidden,
                     allow_unsandboxed=a.allow_unsandboxed)
    except Exception as e:                      # store, workspace, sandbox or argument problems
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if a.no_hidden:
        print(f"verdict: {out.verdict.value} (visible checks only)")
        print("note: --no-hidden: hidden checks were NOT run; this is not a verification and must not be "
              "treated as one")
    else:
        print(f"verdict: {out.verdict.value}")
    for r in out.reasons:
        print(f"  reason: {r}")
    if out.attribution:
        print(f"attribution: {out.attribution.label.value} (confidence {out.attribution.confidence}, "
              f"rule {out.attribution.rule})")
    else:
        print("attribution: none")
    for rec in out.advisories:
        print(f"advisory: {rec.label.value} (rule {rec.rule})")
    for f in out.audit.block:
        print(f"audit block: {f.rule}: {f.path}")
    for f in out.audit.flags:
        print(f"audit flag: {f.rule}: {f.path}")
    for n in out.notes:
        print(f"note: {n}")
    print(f"receipt: {out.receipt_id}")
    print("--- feedback for the implementer ---")
    print(render_feedback(out))
    if advisory:
        mine = {r.check_id: r.status for r in out.receipt.results}
        differ = sorted(c.check_id for c in advisory if c.status is not None and mine.get(c.check_id) is not c.status)
        print("--- worker results (advice only; the verdict above is this computer's own) ---")
        print("the worker and this computer disagree on: " + (", ".join(differ) if differ else "nothing"))
    return 0 if out.verdict.value == "PASS" and not a.no_hidden else 3


def _backfill_never_leaving(conn) -> None:
    """`hera init`: label hidden checks and receipts stored before labels were minted, when the oracle
    offers it (`checkstore.backfill_never_leaving`, added by unit W4.5c); without it, nothing to do."""
    from .oracle import checkstore
    backfill = getattr(checkstore, "backfill_never_leaving", None)
    if callable(backfill):
        backfill(conn)


def _verify_on_worker(conn, repo, cs, a):
    """`hera verify --worker NAME`, the worker half: the visible checks as worker jobs (through the
    privacy gateway only), compared with their expectations here. Prints them and returns them (an
    empty tuple when the worker part could not run); None after an error that stops the command.
    Nothing here is a verdict: the caller then verifies exactly as `hera verify` does."""
    from .dhca import dispatch
    from .privacy.gateway import Gateway
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore
    from .privacy.policy import load_policy
    from .privacy.scanners import BLOCKING, default_scanners
    from .artifacts.store import LocalArtifactStore
    name = a.worker
    row = conn.execute("SELECT enabled FROM workers WHERE worker_id=?", (name,)).fetchone()
    if row is None:
        print("error: no worker with that name; see `hera worker list`", file=sys.stderr)
        return None
    if not row[0]:
        print("error: that worker is switched off", file=sys.stderr)
        return None
    try:
        cert, key = dispatch.coordinator_credentials(warn=lambda m: print(f"warning: {m}", file=sys.stderr))
    except dispatch.CredentialError as e:
        print(f"error: {e}", file=sys.stderr)
        return None
    print(f"worker {name}: visible checks (advice only; they never count toward the verdict)")
    try:                                        # advice only: whatever fails here, the local verification follows
        task = conn.execute("SELECT repo_id FROM tasks WHERE id=?", (repo.task_id,)).fetchone()
        policy = load_policy(paths.policy_dir() / "policy.toml")
        repo_class = policy.repo_class((task[0] if task else "") or "")
        if repo_class.value == "sensitive":
            print("  skipped: this task's repository has no class in policy.toml, or is sensitive, so its code "
                  "never goes to a worker")
            return ()
        labels = LabelStore(conn)
        gateway = Gateway(conn, labels, GrantStore(conn),
                          {name: dispatch.worker_destination(conn, name, client_cert=cert, client_key=key)},
                          scanners=default_scanners(policy), blocking=BLOCKING, **_WORKER_SEAMS)
        store = LocalArtifactStore()
        # No local fallback here: the verification that follows runs every check on this computer anyway.
        dispatcher = dispatch.Dispatcher(conn, gateway, store)
        results = dispatch.run_visible_checks(dispatcher, repo, cs, a.commit, repo_class=repo_class)
    except Exception as e:
        print(f"  the worker part stopped: {type(e).__name__}: {e}")
        return ()
    for r in results:
        print(f"  {r.check_id}: {r.status.name if r.status else 'not run'} ({r.worker_id or '-'})"
              + (f" {r.note}" if r.note else ""))
    if not results:
        print("  no visible contract checks to run on a worker")
    return results


# -- hera artifact (docs/ARTIFACTS.md sections 4, 6, 8) ---------------------------------------------------
def _artifact_parser(sub) -> None:
    from .artifacts import index
    ar = sub.add_parser("artifact", help="the content-addressed artifact store: put, get, ls, verify, gc")
    asub = ar.add_subparsers(dest="acmd", required=True)
    ap_ = asub.add_parser("put", help="store a file, or a directory as a tree; print the identifier")
    ap_.add_argument("path")
    ap_.add_argument("--kind", choices=index.KINDS, help="default: dataset for a file, manifest for a directory")
    ap_.add_argument("--label", choices=["public", "personal", "proprietary", "sensitive"],
                     help="privacy class; without it the artifact is recorded as sensitive")
    ag = asub.add_parser("get", help="write a stored file's bytes to a new path (--tree: unpack a tree)")
    ag.add_argument("hash")
    ag.add_argument("dest")
    ag.add_argument("--tree", action="store_true", help="the hash is a tree; write its files under dest")
    al = asub.add_parser("ls", help="indexed artifacts: hash, kind, size, label, origin, pins")
    al.add_argument("--kind", choices=index.KINDS)
    av = asub.add_parser("verify", help="re-hash an artifact (or --all objects); exit 1 if any is corrupt or missing")
    av.add_argument("hash", nargs="?")
    av.add_argument("--all", action="store_true")
    av.add_argument("--deep", action="store_true", help="also check every member of a tree")
    ac = asub.add_parser("gc", help="list what could be removed; --apply removes it")
    ac.add_argument("--apply", action="store_true", help="really delete (default is a dry run)")


def _artifact(a) -> int:
    from .artifacts import gc as agc, index, manifest
    from .artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore
    import os
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return 1
    conn = db.connect(paths.db_path())
    store = LocalArtifactStore()
    try:
        if a.acmd == "put":
            src = a.path
            try:
                is_dir = os.path.isdir(src) and not os.path.islink(src)
                ident = store.put_tree(src) if is_dir else store.put_file(src)
                kind = a.kind or ("manifest" if is_dir else "dataset")
                index.record(conn, store, ident, kind=kind, label=a.label, origin="local:cli")
                if is_dir:
                    for e in manifest.load_tree(store, ident):
                        index.record(conn, store, e["sha256"], kind=kind, label=a.label, origin="local:cli")
            except (OSError, ValueError, ArtifactCorrupt) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            print(ident)
            return 0
        if a.acmd == "get":
            try:
                store.verify(a.hash)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            except ArtifactNotFound:
                print(f"error: no such artifact {a.hash}", file=sys.stderr)
                return 1
            try:
                if a.tree:
                    manifest.materialize(store, a.hash, a.dest)
                else:
                    if os.path.lexists(a.dest):
                        print(f"error: {a.dest} already exists", file=sys.stderr)
                        return 1
                    tmp = f"{a.dest}.hera-part"
                    created = False             # only ever remove a temp file this run made
                    try:
                        with store.open(a.hash) as src:
                            with open(tmp, "xb") as out:
                                created = True
                                while True:
                                    block = src.read(1 << 20)
                                    if not block:
                                        break
                                    out.write(block)
                        os.replace(tmp, a.dest)
                    finally:
                        if created and os.path.lexists(tmp):
                            os.unlink(tmp)
            except (OSError, ValueError, ArtifactCorrupt, manifest.TreeError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            return 0
        if a.acmd == "ls":
            q = "SELECT hash,kind,size,label,origin FROM artifacts"
            rows = conn.execute(q + (" WHERE kind=?" if a.kind else "") + " ORDER BY created, hash",
                                (a.kind,) if a.kind else ()).fetchall()
            for h, kind, size, label, origin in rows:
                pins = ",".join(p[0] for p in index.pins(conn, h)) or "-"
                print(f"{h}\t{kind}\t{size}\t{label}\t{origin}\tpins={pins}")
            return 0
        if a.acmd == "verify":
            if a.all == bool(a.hash):
                print("error: give one hash or --all", file=sys.stderr)
                return 1
            if a.hash:
                targets = [a.hash]
            else:
                found = {h for h, _, _ in agc._objects(store)}
                targets = sorted(found | {r[0] for r in conn.execute("SELECT hash FROM artifacts")})
            bad = 0
            for h in targets:
                try:
                    ok = store.verify(h, deep=a.deep)
                    state = "ok" if ok else "corrupt"
                except ArtifactNotFound:
                    state = "missing"
                except ValueError as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 1
                if state != "ok":
                    bad += 1
                print(f"{h} {state}")
            return 1 if bad else 0
        if a.acmd == "gc":
            from contextlib import nullcontext
            from .dacp.coordinator import try_run_lock

            try:
                lock = try_run_lock() if a.apply else nullcontext()
            except compat.LockBusy:
                print("error: a DACP run is active; artifact gc --apply is refused until it stops", file=sys.stderr)
                return 3
            except (OSError, RuntimeError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            with lock:
                try:
                    p = agc.plan(conn, store)
                except agc.GcError as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 2
                verb = "removing" if a.apply else "would remove"
                for c in p.candidates:
                    print(f"{verb} {c.kind} {c.ident} {c.size} bytes")
                print(f"{len(p.candidates)} candidates, {p.total_bytes} bytes" + ("" if a.apply else " (dry run; use --apply)"))
                if a.apply:
                    try:
                        removed, skipped = agc.apply(conn, p)
                    except agc.GcError as exc:
                        print(f"error: {exc}", file=sys.stderr)
                        return 2
                    for c, why in skipped:
                        print(f"skipped {c.ident}: {why}")
                    print(f"removed {len(removed)}, skipped {len(skipped)}")
                return 0
        return 1
    finally:
        conn.close()


# -- hera dataset (docs/EXPERIMENTS.md section 10, W3b.2) ------------------------------------------------
def _dataset_parser(sub) -> None:
    ds = sub.add_parser("dataset", help="export verified trajectories as a training dataset: build, show")
    dsub = ds.add_subparsers(dest="dcmd", required=True)
    db_ = dsub.add_parser("build", help="build the dataset and record the build in the experiment ledger")
    db_.add_argument("--commit", required=True, help="the code commit (40 or 64 lower-case hex) the build ran at")
    db_.add_argument("--allow-class", action="append", dest="allow_class",
                     choices=["public", "personal", "proprietary", "sensitive"],
                     help="repository class to include; repeat for several (default: public only)")
    db_.add_argument("--heldout-fraction", type=float, default=None,
                     help="share of tasks held out, in [0, 1] (default 0.2)")
    db_.add_argument("--include-in-process-only", action="store_true",
                     help="also keep passes that rest on in-process checks alone")
    dw = dsub.add_parser("show", help="print a dataset's manifest: counts, filter settings, ledger builds")
    dw.add_argument("id", help="the dataset identifier printed by `hera dataset build`")


def _dataset(a) -> int:
    import json
    from . import dataset as dsmod
    from .artifacts import index, manifest
    from .artifacts.store import ArtifactNotFound, LocalArtifactStore
    from .experiments import store as xstore
    from .privacy.policy import load_policy, record_repo_class
    from .types import RepoClass
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return 1
    conn = db.connect(paths.db_path())
    store = LocalArtifactStore()
    try:
        if a.dcmd == "build":
            fraction = dsmod.DEFAULT_HELDOUT_FRACTION if a.heldout_fraction is None else a.heldout_fraction
            allow = tuple(RepoClass(c) for c in (a.allow_class or ["public"]))
            try:
                if not xstore._is_hex(a.commit, (40, 64)):
                    raise ValueError("--commit must be 40 or 64 lower-case hex characters")
                dsmod._check_fraction(fraction)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            try:
                policy = load_policy(paths.policy_dir() / "policy.toml")
            except (KeyError, OSError, TypeError, ValueError) as exc:
                print(f"error loading policy: {exc}", file=sys.stderr)
                return 2
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    for (repo_id,) in conn.execute("SELECT repo_id FROM repo_policy").fetchall():
                        record_repo_class(conn, repo_id, policy.repo_class(repo_id))
                res = dsmod.export_dataset(conn, store, allow_classes=allow, heldout_fraction=fraction,
                                           include_in_process_only=a.include_in_process_only,
                                           code_commit=a.commit, policy=policy)
                members = {e["path"]: e["sha256"] for e in manifest.load_tree(store, res.dataset_hash)}
                meta = json.loads(store.get(members[dsmod.MANIFEST_FILE]))
                cfg = store.put(dsmod.canonical(meta["filters"]))
                index.record(conn, store, cfg, kind="config", label=res.label, origin=dsmod.ORIGIN)
                exp = xstore.create(conn, kind="dataset", code_commit=a.commit, config_hash=cfg,
                                    dataset_hash=res.dataset_hash, heldout_hash=res.heldout_hash)
                xstore.link(conn, exp, "output", "train-split", res.train_hash)
                xstore.link(conn, exp, "output", "heldout", res.heldout_file_hash)
                xstore.link(conn, exp, "output", "heldout-tasks", res.heldout_hash)
                xstore.append(conn, exp, "finished", {"exported": res.counts["exported"],
                                                      "train": res.counts["train"],
                                                      "heldout": res.counts["heldout"]})
            except (OSError, ValueError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            c = res.counts
            print(f"dataset id: {res.dataset_hash}")
            print(f"heldout_hash: {res.heldout_hash}")
            print(f"label: {res.label.value}")
            print(f"counts: attempts_seen={c['attempts_seen']} exported={c['exported']} train={c['train']} "
                  f"heldout={c['heldout']} train_tasks={c['train_tasks']} heldout_tasks={c['heldout_tasks']}")
            print(f"skipped: " + " ".join(f"{k}={v}" for k, v in c["skipped"].items()))
            print(f"ledger experiment: {exp}")
            return 0
        # show
        try:
            entries = {e["path"]: e["sha256"] for e in manifest.load_tree(store, a.id)}
            meta = json.loads(store.get(entries[dsmod.MANIFEST_FILE]))
            if meta.get("format") != dsmod.FORMAT:
                raise ValueError("not a dataset manifest")
        except (ArtifactNotFound, KeyError, ValueError, OSError):
            print(f"error: no such dataset {a.id}", file=sys.stderr)
            return 1
        c, f = meta["counts"], meta["filters"]
        print(f"dataset id: {a.id}")
        print(f"label: {meta['label']}")
        print(f"code commit: {meta.get('code_commit') or '-'}")
        print(f"heldout_hash: {meta['heldout_hash']}")
        print(f"counts: attempts_seen={c['attempts_seen']} exported={c['exported']} train={c['train']} "
              f"heldout={c['heldout']} train_tasks={c['train_tasks']} heldout_tasks={c['heldout_tasks']}")
        print("skipped: " + " ".join(f"{k}={v}" for k, v in c["skipped"].items()))
        print(f"filters: outcome={f['outcome']} allow_classes={','.join(f['allow_classes'])} "
              f"include_in_process_only={str(f['include_in_process_only']).lower()} "
              f"sandboxed_only={str(f.get('sandboxed_only', False)).lower()} "
              f"heldout_fraction={f['heldout_fraction']} salt={f['salt']} split={f['split']}")
        rows = conn.execute("SELECT id, created, code_commit FROM experiments WHERE kind='dataset' "
                            "AND dataset_hash=? ORDER BY created, id", (a.id,)).fetchall()
        print(f"ledger builds: {len(rows)}")
        for r in rows:
            print(f"  {r[0]} commit={r[2]}")
        return 0
    finally:
        conn.close()


# -- hera decisions (docs/DECISIONS.md section 9, DL.3) -------------------------------------------------
def _decisions_parser(sub) -> None:
    dc = sub.add_parser("decisions", help="the decision log: export as a dataset artifact, show one row")
    csub = dc.add_subparsers(dest="dccmd", required=True)
    classes = ["public", "personal", "proprietary", "sensitive"]
    ex = csub.add_parser("export", help="export decision rows and outcomes as a dataset artifact, recorded in the ledger")
    ex.add_argument("--commit", required=True, help="the code commit (40 or 64 lower-case hex) the export ran at")
    ex.add_argument("--type", dest="dtype", default=None, help="only this decision type, e.g. route.impl")
    ex.add_argument("--allow-class", action="append", dest="allow_class", choices=classes,
                    help="class to include; repeat for several (default: public only)")
    sh = csub.add_parser("show", help="print one decision row and its outcomes")
    sh.add_argument("id", help="a decision id (dec-...)")
    sh.add_argument("--allow-class", action="append", dest="allow_class", choices=classes,
                    help="class whose context may be printed (default: public only)")


def _decisions(a) -> int:
    import json
    from . import decisions as dmod
    from .artifacts import index
    from .artifacts.store import LocalArtifactStore
    from .experiments import store as xstore
    from .types import RepoClass
    if not paths.db_path().exists():
        print("not initialised; run `hera init`", file=sys.stderr)
        return 1
    conn = db.connect(paths.db_path())
    try:
        allow = tuple(RepoClass(c) for c in (a.allow_class or ["public"]))
        if a.dccmd == "export":
            store = LocalArtifactStore()
            try:
                if not xstore._is_hex(a.commit, (40, 64)):
                    raise ValueError("--commit must be 40 or 64 lower-case hex characters")
                res = dmod.export_decisions(conn, store, decision_type=a.dtype, allow_classes=allow,
                                            code_commit=a.commit)
                cfg = store.put(dmod.canonical({"decision_type": a.dtype,
                                                "allow_classes": [c.value for c in dmod._allowed_classes(allow)]}).encode("ascii"))
                index.record(conn, store, cfg, kind="config", label=res.label, origin=dmod.EXPORT_ORIGIN)
                exp = xstore.create(conn, kind="dataset", code_commit=a.commit, config_hash=cfg,
                                    dataset_hash=res.dataset_hash)
                xstore.link(conn, exp, "output", "decisions", res.decisions_hash)
                xstore.link(conn, exp, "output", "outcomes", res.outcomes_hash)
                xstore.append(conn, exp, "finished", {"exported": res.counts["exported"],
                                                      "outcomes": res.counts["outcomes"]})
            except (OSError, ValueError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            c = res.counts
            print(f"dataset id: {res.dataset_hash}")
            print(f"label: {res.label.value}")
            print(f"counts: decisions_seen={c['decisions_seen']} exported={c['exported']} outcomes={c['outcomes']} "
                  f"skipped_class_not_allowed={c['skipped_class_not_allowed']}")
            print("rows_by_mode: " + " ".join(f"{k}={v}" for k, v in c["rows_by_mode"].items()))
            print(f"ope_usable: {str(res.ope_usable).lower()}")
            print(f"ledger experiment: {exp}")
            return 0
        try:
            cur = conn.execute(f"SELECT {','.join(dmod.EXPORT_LOG_COLUMNS)} FROM decision_log WHERE id = ?", (a.id,))
            found = cur.fetchone()
        except Exception:
            found = None
        if found is None:
            print(f"error: no such decision {a.id}", file=sys.stderr)
            return 1
        raw = dict(zip(dmod.EXPORT_LOG_COLUMNS, tuple(found)))
        row = dmod._export_row(raw, dmod.EXPORT_LOG_COLUMNS)
        if dmod._label(raw["label"]) not in {c.value for c in allow}:
            row["context"] = None
            row["context_artifact"] = None
            row["context_hidden"] = True
        outs = [dmod._export_row(dict(zip(dmod.EXPORT_OUTCOME_COLUMNS, tuple(o))), dmod.EXPORT_OUTCOME_COLUMNS)
                for o in conn.execute(f"SELECT {','.join(dmod.EXPORT_OUTCOME_COLUMNS)} FROM decision_outcomes "
                                      "WHERE decision_id = ? ORDER BY id", (a.id,)).fetchall()]
        for k, v in row.items():
            print(f"{k}: {v if isinstance(v, str) else dmod.canonical(v)}")
        print(f"outcomes: {len(outs)}")
        for o in outs:
            print("  " + dmod.canonical(o))
        if row.get("context_hidden"):
            print(f"context: not shown (class {raw['label']} not allowed); state_hash {raw['state_hash']}")
        return 0
    finally:
        conn.close()


# -- hera exp (docs/EXPERIMENTS.md section 9, W2.4) -----------------------------------------------------
def _exp_parser(sub) -> None:
    from .experiments import store as xstore
    ex = sub.add_parser("exp", help="the experiment ledger: list, show, lineage, promote, rollback")
    esub = ex.add_subparsers(dest="ecmd", required=True)
    el = esub.add_parser("list", help="experiments (`*` marks incumbents); with --target, its promotion history")
    el.add_argument("--kind", choices=xstore.KINDS, help="only this kind")
    el.add_argument("--target", help="a target such as adapter:<name>: print its decisions in order")
    es = esub.add_parser("show", help="one experiment: links, evaluations, decisions, metrics, chain head")
    es.add_argument("id")
    ey = esub.add_parser("lineage", help="the chain from an experiment or artifact hash back to base model, "
                                         "dataset, config and code commit")
    ey.add_argument("key", metavar="HASH|ID")
    ey.add_argument("--json", action="store_true", help="print the tree as JSON")
    ep = esub.add_parser("promote", help="promote an experiment to be the incumbent of its target (exit 3 if refused)")
    ep.add_argument("id")
    ep.add_argument("--by", help="who decides: human:<name> (a rule: actor is never accepted here)")
    ep.add_argument("--override", action="store_true", help="a human promotes a candidate the rule holds")
    ep.add_argument("--note", help="short reason, stored with the decision")
    er = esub.add_parser("rollback", help="restore an earlier incumbent of a target (exit 3 if refused)")
    er.add_argument("target")
    er.add_argument("--to", metavar="ID", help="experiment to restore (default: the previous incumbent)")
    er.add_argument("--by", help="who decides: human:<name> (a rule: actor is never accepted here)")
    er.add_argument("--note", help="short reason, stored with the decision")


def _exp_status(xstore, conn, experiment_id: str) -> str:
    row = conn.execute("SELECT type FROM experiment_events WHERE experiment_id=? AND type IN "
                       "('started','finished','failed','censored') ORDER BY seq DESC LIMIT 1",
                       (experiment_id,)).fetchone()
    return row[0] if row else "created"


def _exp_producers(conn, content_hash: str, exclude: str | None = None) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT experiment_id FROM experiment_artifacts WHERE role='output' AND hash=? "
        "ORDER BY experiment_id", (content_hash,)) if r[0] != exclude]


def _exp_artifact_node(conn, content_hash: str) -> dict:
    row = conn.execute("SELECT kind, label FROM artifacts WHERE hash=?", (content_hash,)).fetchone()
    return {"hash": content_hash, "kind": row[0] if row else None, "label": row[1] if row else None}


def _exp_lineage_node(xstore, conn, experiment_id: str, depth: int, path: tuple, expanded: set) -> dict:
    """One experiment with its parent chain and every hash it names, each followed back to the
    experiments that output it; a hash nobody produced is a root. Depth is capped (section 8).
    Each experiment is expanded once per tree (``expanded``); later mentions are a ``seen`` stub."""
    if experiment_id in expanded:
        return {"experiment": experiment_id, "seen": True}
    expanded.add(experiment_id)
    row = xstore.get(conn, experiment_id)
    node: dict = {"experiment": experiment_id, "kind": row["kind"], "target": row["target"],
                  "code_commit": row["code_commit"], "parent": row["parent"],
                  "status": _exp_status(xstore, conn, experiment_id), "inputs": []}
    if row["target"] is not None:
        node["decisions"] = [{"id": d["id"], "action": d["action"], "experiment": d["experiment_id"],
                              "actor": d["actor"]} for d in _exp_records().decisions(conn, row["target"])]
    refs = [("base_model", row["base_model_hash"]), ("dataset", row["dataset_hash"]),
            ("config", row["config_hash"]), ("heldout", row["heldout_hash"])]
    refs += [(f"input:{lk['name']}", lk["hash"]) for lk in xstore.links(conn, experiment_id, "input")]
    seen: set = set()
    for role, h in refs:
        if h is None or (role, h) in seen:
            continue
        seen.add((role, h))
        item = {"role": role, **_exp_artifact_node(conn, h), "produced_by": []}
        producers = _exp_producers(conn, h, exclude=experiment_id)
        item["root"] = not producers
        if depth < xstore.MAX_DEPTH:
            for pid in producers:
                if pid not in path:
                    item["produced_by"].append(_exp_lineage_node(xstore, conn, pid, depth + 1, path + (pid,),
                                                                   expanded))
        node["inputs"].append(item)
    if row["parent"] is not None and depth < xstore.MAX_DEPTH and row["parent"] not in path:
        node["parent_node"] = _exp_lineage_node(xstore, conn, row["parent"], depth + 1,
                                                path + (row["parent"],), expanded)
    return node


def _exp_records():
    from .experiments import records
    return records


def _exp_print_node(node: dict, indent: int) -> None:
    pad = "  " * indent
    if node.get("seen"):
        print(f"{pad}experiment {node['experiment']} (shown above)")
        return
    print(f"{pad}experiment {node['experiment']} kind={node['kind']} target={node['target'] or '-'} "
          f"status={node['status']}")
    print(f"{pad}  code commit: {node['code_commit']}")
    for d in node.get("decisions", []):
        print(f"{pad}  decision #{d['id']}: {d['action']} {d['experiment']} by {d['actor']}")
    for item in node["inputs"]:
        print(f"{pad}  {item['role']}: {item['hash']} kind={item['kind']} label={item['label']}"
              + (" (root)" if item["root"] else ""))
        for sub in item["produced_by"]:
            print(f"{pad}    produced by:")
            _exp_print_node(sub, indent + 3)
    if "parent_node" in node:
        print(f"{pad}  parent:")
        _exp_print_node(node["parent_node"], indent + 2)
    elif node["parent"] is not None:
        print(f"{pad}  parent: {node['parent']} (not expanded)")


def _exp(a) -> int:
    import json
    import time
    from .artifacts.store import LocalArtifactStore
    from .experiments import store as xstore
    records = _exp_records()
    conn = _open_db()
    if conn is None:
        return 1
    try:
        if a.ecmd == "list":
            if a.target is not None:
                rows = [d for d in records.decisions(conn, a.target)
                        if a.kind is None or xstore.get(conn, d["experiment_id"])["kind"] == a.kind]
                last = records.incumbent(conn, a.target)
                print(f"promotion history of {a.target}: {len(rows)} decisions")
                for i, d in enumerate(rows):
                    mark = "*" if i == len(rows) - 1 and d["experiment_id"] == last and a.kind is None else " "
                    print(f"{mark} #{d['id']} {d['action']} {d['experiment_id']} previous={d['previous_id'] or '-'} "
                          f"by {d['actor']} overridden={d['overridden']}")
                return 0
            from .ui import views
            for r in views.experiments(conn, kind=a.kind):
                print(f"{'*' if r.incumbent else ' '} {r.id} {r.kind} {r.target or '-'} "
                      f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(r.created))} {r.status}")
            return 0
        if a.ecmd == "show":
            row = xstore.get(conn, a.id)
            if row is None:
                print(f"error: no such experiment {a.id}", file=sys.stderr)
                return 1
            for col in row.keys():
                print(f"{col}: {row[col] if row[col] is not None else '-'}")
            print(f"status: {_exp_status(xstore, conn, a.id)}")
            if row["target"] is not None:
                print(f"incumbent of target: {'yes' if records.incumbent(conn, row['target']) == a.id else 'no'}")
            print("links:")
            for lk in xstore.links(conn, a.id):
                print(f"  {lk['role']} {lk['name']} {lk['hash']}")
            print("contributions:")
            for c in records.contributions(conn, a.id):
                print(f"  #{c['id']} worker={c['worker_id']} role={c['role']} input={c['input_hash']} "
                      f"output={c['output_hash'] or '-'}")
            print("evaluations:")
            for e in records.evaluations(conn, a.id):
                print(f"  #{e['id']} {e['purpose']} task={e['task_id']} receipt={e['receipt_id']} "
                      f"verdict={e['verdict'] or '-'}")
            print("decisions:")
            for d in conn.execute("SELECT * FROM decisions WHERE experiment_id=? ORDER BY id", (a.id,)):
                print(f"  #{d['id']} {d['action']} {d['target']} by {d['actor']} overridden={d['overridden']}")
            first: dict = {}
            lastv: dict = {}
            for ev in xstore.events(conn, a.id):
                if ev["type"] == "metric":
                    m = json.loads(ev["payload_json"])
                    first.setdefault(m["name"], m["value"])
                    lastv[m["name"]] = m["value"]
            print("metrics:")
            for name in sorted(first):
                print(f"  {name}: first={first[name]} last={lastv[name]}")
            ok, bad = xstore.verify(conn)
            print(f"chain: {'ok' if ok else 'BROKEN' + (f' at seq {bad}' if bad is not None else '')}")
            print(f"chain head: {xstore.head(conn)}")
            return 0 if ok else 1
        if a.ecmd == "lineage":
            exp_ids = [a.key] if xstore.get(conn, a.key) is not None else (
                _exp_producers(conn, a.key) if xstore._is_hash(a.key) else [])
            if not exp_ids and not (xstore._is_hash(a.key) and conn.execute(
                    "SELECT 1 FROM artifacts WHERE hash=?", (a.key,)).fetchone()):
                print(f"error: no such experiment or artifact {a.key}", file=sys.stderr)
                return 1
            trees = [_exp_lineage_node(xstore, conn, e, 0, (e,), set()) for e in exp_ids]
            if a.json:
                print(json.dumps({"key": a.key, "artifact": _exp_artifact_node(conn, a.key)
                                  if xstore._is_hash(a.key) else None, "experiments": trees},
                                 indent=2, sort_keys=True))
                return 0
            if xstore._is_hash(a.key):
                n = _exp_artifact_node(conn, a.key)
                print(f"artifact {a.key} kind={n['kind']} label={n['label']}"
                      + ("" if trees else " (root: no experiment produced it)"))
            for t in trees:
                _exp_print_node(t, 0)
            return 0
        # promote / rollback: only through records.add_decision, human actors only
        action = "promote" if a.ecmd == "promote" else "rollback"
        try:
            if not isinstance(a.by, str) or not a.by.startswith("human:"):
                raise xstore.LedgerError("refused: --by human:<name> is required (the CLI records only human decisions)")
            kw = dict(actor=a.by, note=a.note, objects=LocalArtifactStore())
            if action == "promote":
                row = records.add_decision(conn, "promote", experiment_id=a.id, override=a.override, **kw)
            else:
                row = records.add_decision(conn, "rollback", target=a.target, experiment_id=a.to, **kw)
        except (xstore.LedgerError, OSError) as exc:
            print(f"refused: {str(exc).removeprefix('refused: ')}", file=sys.stderr)
            return 3
        res = json.loads(row["rule_result_json"])
        print(f"recorded: {action} {row['experiment_id']} for {row['target']} by {row['actor']} "
              f"(previous: {row['previous_id'] or '-'}, overridden: {row['overridden']})")
        print(f"decide: {res.get('action', 'rollback_due=' + str(res.get('rollback_due')))}")
        for reason in res.get("reasons", []):
            print(f"  reason: {reason}")
        print(f"thresholds: {row['thresholds_json']}")
        return 0
    finally:
        conn.close()


# -- hera tool (docs/TOOLS.md section 5, TP.3) ------------------------------------------------------------
def _tool_parser(sub) -> None:
    tl = sub.add_parser("tool", help="tool packs: draft, import, show, approve, reject, list")
    tsub = tl.add_subparsers(dest="tlcmd", required=True)
    td = tsub.add_parser("draft", help="print a draft pack (nothing is stored or approved); put options "
                                       "before --argv, which takes the rest of the line")
    td.add_argument("name")
    td.add_argument("--url", help="print an http skeleton for this https URL; nothing is sent")
    td.add_argument("--method", choices=("GET", "POST"), default="GET")
    td.add_argument("--allow-unsandboxed", action="store_true",
                    help="run the probe with NO network or filesystem isolation if no sandbox mechanism exists")
    td.add_argument("--argv", nargs=argparse.REMAINDER, metavar="PROG [ARG ...]",
                    help="probe PROG --help and --version in the sandbox, print a command draft")
    ti = tsub.add_parser("import", help="store a pack file; print its hash and the approval screen")
    ti.add_argument("file")
    ts = tsub.add_parser("show", help="the approval screen of a stored pack")
    ts.add_argument("hash", nargs="?", help="full hash or a unique prefix of at least 8 characters")
    ts.add_argument("--name", help="the latest imported pack of this name")
    ta = tsub.add_parser("approve", help="a person approves a stored pack")
    ta.add_argument("hash")
    ta.add_argument("--by", help="human:<name>")
    ta.add_argument("--may-leave-machine", dest="leave", help="yes or no (no default; http needs yes)")
    tr = tsub.add_parser("reject", help="a person rejects a stored pack")
    tr.add_argument("hash")
    tr.add_argument("--by", help="human:<name>")
    tr.add_argument("--note", help="why (required)")
    tlst = tsub.add_parser("list", help="stored packs: hash, name, kind, host, state, decider")
    tlst.add_argument("--name")


def _tool_clean(raw: bytes) -> str:
    text = raw[:1500].decode("utf-8", "replace")
    return "".join(ch if ch == "\n" or ch.isprintable() else "?" for ch in text)


def _tool_probe_files(argv: list) -> tuple[list, list, list]:
    """The probe argv with each existing regular file named by a path (one containing a separator)
    replaced by its real path, and those real paths, to be made readable (never writable) inside
    the sandbox. Only the files themselves are exposed, not their directories. A file whose real
    path is on or under an entry of the sandbox's deny list (or is the same file, e.g. a hard
    link) is never exposed and is passed on as given, so it stays unreadable inside. Nor is any
    file with more than one hard link (it may be a link to a file inside a denied folder); a
    note naming its argument position is returned for it.
    The program (argv[0]) is run as given and only its real path is exposed: a program reached
    through a link (e.g. another venv's python) outside the paths the sandbox already shows
    cannot start under bwrap; write that pack by hand."""
    import os
    from . import sandbox
    deny = sandbox._default_deny(())

    def denied(real: str) -> bool:
        for d in deny:
            if sandbox._is_under(real, d):
                return True
            try:
                if os.path.isfile(d) and os.path.samefile(real, d):
                    return True
            except OSError:
                pass
        return False

    out, files, notes = [], [], []
    for i, a in enumerate(argv):
        if os.sep in a and os.path.isfile(a):
            real = os.path.realpath(a)
            try:
                linked = os.stat(real).st_nlink > 1
            except OSError:
                linked = True
            if linked:                       # a hard link may be a file inside a denied folder
                notes.append(f"note: argument {i} is a file with more than one hard link; "
                             "it was not made readable inside the sandbox")
            elif not denied(real):
                files.append(real)
                a = a if i == 0 else real
        out.append(a)
    return out, list(dict.fromkeys(files)), notes


def _tool_probe(argv: list, allow_unsandboxed: bool) -> str:
    """Run argv + --help and argv + --version in the sandbox, in an empty temporary directory."""
    import dataclasses
    import tempfile
    from . import sandbox
    argv, files, notes = _tool_probe_files(argv)
    base = sandbox.Limits()
    parts = list(notes)
    for flag in ("--help", "--version"):
        with tempfile.TemporaryDirectory() as tmp:
            limits = dataclasses.replace(base, wall_s=10)
            try:
                r = sandbox.run([*argv, flag], cwd=tmp, limits=limits, read_only=files,
                                allow_unsandboxed=allow_unsandboxed)
            except sandbox.SandboxUnavailable:
                raise
            except (ValueError, OSError):
                parts.append(f"{flag}: the program could not be started")
                continue
        head = f"{flag}: exit code {r.returncode}" if r.returncode is not None else f"{flag}: timed out"
        out = r.stdout + (b"\n" if r.stdout and r.stderr else b"") + r.stderr
        parts.append(head + "\n" + _tool_clean(out))
    return "\n".join(parts)


def _tool_draft(a) -> int:
    import json
    import os
    import sys as _sys
    from . import sandbox
    from .toolpacks import pack as P
    if (a.url is None) == (not a.argv):
        print("error: give exactly one of --argv PROG [ARG ...] or --url URL", file=sys.stderr)
        return 2
    try:
        P._name(a.name)
        q = json.dumps
        head = [f"name = {q(a.name)}", f'kind = "{"http" if a.url else "command"}"', 'description = ""',
                'usage = "Say what to pass and what comes back."', ""]
        if a.url:
            P.HttpSpec(method=a.method, url=a.url)
            body = ["[http]", f"method = {q(a.method)}", f"url = {q(a.url)}", "params = []",
                    "# key_env = \"EXAMPLE_API_KEY\"", "# key_header = \"Authorization\"", ""]
            print("\n".join([*head, *body]).rstrip("\n"))
            return 0
        argv = list(a.argv)
        P.CommandSpec(argv=argv, max_args=10, timeout_s=30)
        if argv[0] == "{node}":
            print("error: draft cannot probe {node}; write the pack by hand", file=sys.stderr)
            return 2
        real = [_sys.executable if argv[0] == "{python}" else argv[0], *argv[1:]]
        probe = _tool_probe(real, a.allow_unsandboxed)
    except sandbox.SandboxUnavailable:
        print("error: no sandbox is available; pass --allow-unsandboxed to probe without isolation",
              file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    lines = ["# Probe output (edit the description and usage below; delete these comments)."]
    lines += [("# " + ln).rstrip() for ln in probe.split("\n")]
    body = ["[command]", f"argv = {q(argv)}", "max_args = 10", "timeout_s = 30", "languages = []",
            "readable_paths = []"]
    print("\n".join([*lines, *head, *body]))
    return 0


def _tool_resolve(conn, tps, a) -> str | None:
    name = getattr(a, "name", None)
    if (a.hash is None) == (name is None):
        print("error: give a hash or --name NAME", file=sys.stderr)
        return None
    if name is not None:
        h = tps.latest_imported(conn, name)
        if h is None:
            print("error: no imported pack of that name", file=sys.stderr)
        return h
    if len(a.hash) == 64:
        return a.hash
    hits = [p.hash for p in tps.list_packs(conn) if len(a.hash) >= 8 and p.hash.startswith(a.hash)]
    if len(hits) != 1:
        print("error: no single stored pack matches that hash prefix", file=sys.stderr)
        return None
    return hits[0]


def _tool_screen(conn, tps, P, h: str) -> str:
    _, d = tps.state(conn, h)
    return P.render(tps.get_pack(conn, h), d.to_pack_decision() if d else None)


def _tool(a) -> int:
    if a.tlcmd == "draft":
        return _tool_draft(a)
    from .toolpacks import pack as P
    from .toolpacks import store as tps
    conn = _open_db()
    if conn is None:
        return 2
    try:
        if a.tlcmd == "import":
            try:
                pack = P.load_pack(a.file)
                if pack.command is not None:
                    from .toolpacks.runtime import readable_path_problem
                    for n, rp in enumerate(pack.command.readable_paths):
                        why = readable_path_problem(rp)
                        if why is not None:
                            raise ValueError(f"command.readable_paths[{n}]: {why}")
                h = tps.import_pack(conn, pack)
                print(f"hash: {h}")
                print(_tool_screen(conn, tps, P, h))
            except (ValueError, OSError, tps.PackCorrupt) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            return 0
        if a.tlcmd == "list":
            for sp in tps.list_packs(conn, a.name):
                st, d = tps.state(conn, sp.hash)
                print("  ".join([sp.hash[:12], sp.name, sp.kind, sp.host or "-",
                                 {"none": "not approved"}.get(st, st), d.decider if d else "-"]))
            return 0
        h = _tool_resolve(conn, tps, a)
        if h is None:
            return 2
        try:
            if a.tlcmd == "show":
                print(_tool_screen(conn, tps, P, h))
                return 0
            by = a.by if a.by is not None else ""
            if a.tlcmd == "approve":
                if a.leave not in ("yes", "no"):
                    raise ValueError("--may-leave-machine: say yes or no (there is no default)")
                from .toolpacks.runtime import readable_path_problem
                stored_pack = tps.get_pack(conn, h)
                if stored_pack.command is not None:
                    for n, rp in enumerate(stored_pack.command.readable_paths):
                        why = readable_path_problem(rp)
                        if why is not None:
                            raise ValueError(f"command.readable_paths[{n}]: {why}")
                tps.decide(conn, h, P.APPROVED, by, may_leave_machine=a.leave == "yes")
            else:
                if not a.note:
                    raise ValueError("--note: a rejection needs a reason")
                tps.decide(conn, h, P.REJECTED, by, note=a.note)
            print(_tool_screen(conn, tps, P, h))
            return 0
        except (ValueError, tps.PackCorrupt) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    finally:
        conn.close()


# -- hera worker / jobs / sim (docs/DHCA-v2.md sections 3, 4; W4.C) --------------------------------------
# This is the ONLY code that writes the `workers` table: its address, pinned certificate fingerprint, allowed
# labels and enabled flag are trust fields, set by a person here and never taken from a probe reply.
_WORKER_ID_RE = r"[a-z0-9-]{1,32}"
_WORKER_LABELS = ("public", "personal", "proprietary")
_FP_SHOWN = 12               # characters of a fingerprint ever printed (ui/views.py shows the same)
_WORKER_SEAMS: dict = {}     # tests only: Gateway(resolver=..., worker_connector=...) for `worker probe`


def _worker_parser(sub) -> None:
    wk = sub.add_parser("worker", help="the other computers that may run jobs for you: pair, add, list, probe, remove",
                        description="A worker is another computer on your own network that runs jobs for HERA. "
                                    "You add each one by hand, with the fingerprint of its certificate, so HERA "
                                    "only ever talks to the machine you named.")
    wsub = wk.add_subparsers(dest="wcmd", required=True)
    wa = wsub.add_parser("add", help="register a worker (needs its address and certificate fingerprint)",
                         description="Register one worker. Give it a short name (lowercase letters, digits and "
                                     "dashes, up to 32), its https address on your network, and the fingerprint "
                                     "of its certificate (64 hex characters; colons are fine). HERA refuses "
                                     "addresses that point back at this computer. Nothing is sent to the "
                                     "worker until you run `hera worker probe`.")
    wa.add_argument("worker_id", metavar="NAME", help="short name, for example pc-1")
    wa.add_argument("--url", required=True, help="the worker's https address, for example https://192.168.1.20:8443/v1/dhca")
    wa.add_argument("--fingerprint", required=True, metavar="HEX",
                    help="SHA-256 fingerprint of the worker's certificate (required)")
    wa.add_argument("--labels", default="public",
                    help="what the worker may ever receive, comma separated, from: public, personal, "
                         "proprietary (default: public; sensitive data never goes to a worker)")
    wa.add_argument("--by", default="human:owner", help="who is adding it: human:<name> (default human:owner)")
    wl = wsub.add_parser("list", help="show every registered worker (the fingerprint is shortened)")
    wl.add_argument("--json", action="store_true", help="print the list as JSON")
    wp = wsub.add_parser("probe", help="ask one worker what it can do (a real connection through the privacy gateway)",
                         description="Connects to the worker, checks that its certificate is the one you pinned, "
                                     "and prints what it says about itself. What it says is a claim and is never "
                                     "trusted for privacy or results.")
    wp.add_argument("worker_id", metavar="NAME")
    wp.add_argument("--client-cert", help="this computer's certificate file (default: <HERA home>/certs/coordinator.crt)")
    wp.add_argument("--client-key", help="this computer's private key file (default: <HERA home>/certs/coordinator.key)")
    wp.add_argument("--timeout", type=float, default=15.0, help="seconds to wait in total (default 15)")
    wp.add_argument("--json", action="store_true", help="print the worker's answer as JSON")
    wr = wsub.add_parser("remove", help="forget a worker (if it already ran jobs it is switched off instead)")
    wr.add_argument("worker_id", metavar="NAME")
    wq = wsub.add_parser("pair", help="run ON THE WORKER: turn on pairing for 10 minutes and print the line to paste "
                                      "into `hera pair` on the coordinator",
                         description="Run this on the worker computer, not the coordinator. It makes this "
                                     "computer's own key and certificate once (the key never leaves it), turns on "
                                     "pairing mode in the running worker program for 10 minutes, and prints one "
                                     "line. Paste that line into `hera pair NAME '<line>'` on the coordinator. "
                                     "The code in it works once, for 10 minutes, and 3 wrong tries lock it.")
    wq.add_argument("--address", help="this computer's address as the coordinator reaches it: its Tailscale name "
                                      "(for example my-pc.tailnet-name.ts.net) or 100.x.y.z address; never "
                                      "localhost. Without it the line has a placeholder you must replace.")
    wq.add_argument("--port", type=int, default=8443, help="the worker program's port (its `port` setting; default 8443)")


def _worker_fingerprint(text: str) -> str | None:
    """A pasted fingerprint (colons, spaces, upper case, `sha256:` prefix are fine) as 64 lower-case hex."""
    t = text.strip().lower()
    if t.startswith("sha256:"):
        t = t[7:]
    t = t.replace(":", "").replace(" ", "")
    return t if len(t) == 64 and all(c in "0123456789abcdef" for c in t) else None


def _check_worker_labels(text: str) -> list[str] | None:
    labels = [x.strip() for x in text.split(",") if x.strip()]
    bad = [x for x in labels if x not in _WORKER_LABELS]
    if bad or not labels or len(set(labels)) != len(labels):
        return None
    return labels


def _insert_worker(conn, wid: str, url: str, fp: str, labels: list[str], by: str) -> str | None:
    """The one write of a new `workers` row (`hera worker add` and `hera pair`); an error text or None."""
    import json
    import sqlite3
    import time
    try:
        with conn:
            conn.execute("INSERT INTO workers (worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, "
                         "enabled, added_by, added_at) VALUES (?,?,?,?,?,1,?,?)",
                         (wid, wid, url, fp, json.dumps(sorted(labels)), by, time.time()))
    except sqlite3.IntegrityError as exc:
        return ("a worker with that name already exists" if "never replaced" in str(exc) or "UNIQUE" in str(exc)
                else "the store refused it")
    return None


def _worker_add(a) -> int:
    import re
    from .privacy.gateway import worker_url_problem
    wid = a.worker_id
    if not re.fullmatch(_WORKER_ID_RE, wid) or wid == "local":
        print("error: the worker name must be 1 to 32 lowercase letters, digits or dashes, and not 'local'",
              file=sys.stderr)
        return 2
    fp = _worker_fingerprint(a.fingerprint)
    if fp is None:
        print("error: the fingerprint must be 64 hex characters (the SHA-256 of the worker's certificate)",
              file=sys.stderr)
        return 2
    problem = worker_url_problem(a.url)
    if problem is not None:
        why = {"loopback host": "that address points at this same computer; a worker must be another machine",
               "scheme must be https": "the address must start with https://"}.get(problem, problem)
        print(f"error: not an acceptable worker address: {why}", file=sys.stderr)
        return 2
    labels = _check_worker_labels(a.labels)
    if labels is None:
        print("error: --labels must be a list from: " + ", ".join(_WORKER_LABELS)
              + " (sensitive data can never go to a worker)", file=sys.stderr)
        return 2
    if not a.by.startswith("human:") or len(a.by) == 6:
        print("error: --by must look like human:<name>", file=sys.stderr)
        return 2
    conn = _open_db()
    if conn is None:
        return 1
    try:
        err = _insert_worker(conn, wid, a.url, fp, labels, a.by)
    finally:
        conn.close()
    if err is not None:
        print(f"error: {err}", file=sys.stderr)
        return 2
    print(f"added worker {wid} (certificate {fp[:_FP_SHOWN]}...). Run `hera worker probe {wid}` to check it.")
    return 0


def _worker_rows(conn) -> list[dict]:
    from .ui import views
    return [{"worker_id": w.worker_id, "url": w.url, "fingerprint_prefix": w.fingerprint_prefix,
             "labels": list(w.labels), "enabled": w.enabled, "jobs_running": w.jobs_running}
            for w in views.workers(conn)]


def _worker_list(a) -> int:
    import json
    conn = _open_db()
    if conn is None:
        return 1
    try:
        rows = _worker_rows(conn)
    finally:
        conn.close()
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no workers registered; add one with `hera worker add`")
        return 0
    for r in rows:
        print("  ".join([r["worker_id"], "on" if r["enabled"] else "off", r["url"], r["fingerprint_prefix"] + "...",
                         ",".join(r["labels"]) or "-", f"running={r['jobs_running']}"]))
    return 0


def _valid_worker_timeout(timeout: float) -> bool:
    return 0 < timeout < float("inf")


def _worker_probe(a) -> int:
    import dataclasses
    import json
    from .dhca import protocol as P
    from .privacy.gateway import Destination, Gateway, Segment, WorkerEndpoint
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore
    if not _valid_worker_timeout(a.timeout):
        print("error: --timeout must be finite and above 0", file=sys.stderr)
        return 2
    conn = _open_db()
    if conn is None:
        return 1
    try:
        row = conn.execute("SELECT endpoint_url, cert_fingerprint, enabled FROM workers WHERE worker_id=?",
                           (a.worker_id,)).fetchone()
        if row is None:
            print("error: no worker with that name; see `hera worker list`", file=sys.stderr)
            return 2
        if not row[2]:
            print("error: that worker is switched off", file=sys.stderr)
            return 2
        from .dhca.dispatch import CredentialError, coordinator_credentials
        try:                                    # the same checks as every coordinator request (key not readable by others)
            cert, key = coordinator_credentials(cert=a.client_cert or None, key=a.client_key or None,
                                                warn=lambda m: print(f"warning: {m}", file=sys.stderr))
        except CredentialError as e:
            hint = "" if (a.client_cert or a.client_key) else " (or pass --client-cert and --client-key)"
            print(f"error: {e}{hint}", file=sys.stderr)
            return 2
        dest = Destination(a.worker_id, row[0], worker=WorkerEndpoint(fingerprint=row[1], client_cert=cert,
                                                                      client_key=key, timeout_s=a.timeout))
        labels = LabelStore(conn)
        gateway = Gateway(conn, labels, GrantStore(conn), {a.worker_id: dest}, **_WORKER_SEAMS)
        header = P.encode(P.ProbeRequest(worker_id=a.worker_id))
        label = P.label_control(labels, header, allowed_hashes=set())
        res = gateway.send(a.worker_id, [Segment(label.artefact_id, header)], purpose="dhca:probe",
                           envelope=P.envelope)
        if not res.sent:
            print(f"error: the worker was not reached: {res.reason}", file=sys.stderr)
            return 1
        if res.status != 200:
            print(f"error: the worker answered with an error (status {res.status})", file=sys.stderr)
            return 1
        try:
            msg, _ = P.unframe(res.body)
        except P.ProtocolError:
            print("error: the worker's answer was not understood", file=sys.stderr)
            return 1
        if not isinstance(msg, P.ProbeReply) or msg.worker_id != a.worker_id:
            print("error: the worker's answer did not match the name you registered", file=sys.stderr)
            return 1
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if a.json:
        print(json.dumps(dataclasses.asdict(msg), indent=2, sort_keys=True))
        return 0
    gpus = ", ".join(f"{g.vendor} ({g.vram_bytes // 2**30} GiB)" for g in msg.gpus) or "none"
    print(f"worker {msg.worker_id} answered (this is what it claims; HERA does not take its word for results):")
    print(f"  system: {msg.os} {msg.arch}, {msg.cpu_cores} cores, {msg.total_ram_bytes // 2**30} GiB memory")
    print(f"  sandbox: {msg.sandbox_mechanism}, self-test {'passed' if msg.sandbox_ok else 'FAILED'}")
    print(f"  backends: {', '.join(msg.backends) or 'none'}; graphics cards: {gpus}")
    print(f"  mode: {msg.mode}; program version {msg.worker_program_version}; protocol {msg.protocol_version}")
    return 0


def _worker_remove(a) -> int:
    import sqlite3
    conn = _open_db()
    if conn is None:
        return 1
    try:
        if conn.execute("SELECT 1 FROM workers WHERE worker_id=?", (a.worker_id,)).fetchone() is None:
            print("error: no worker with that name; see `hera worker list`", file=sys.stderr)
            return 2
        try:
            with conn:
                conn.execute("DELETE FROM workers WHERE worker_id=?", (a.worker_id,))
            print(f"removed worker {a.worker_id}")
        except sqlite3.IntegrityError:      # it has job history: keep the rows, stop using it
            with conn:
                conn.execute("UPDATE workers SET enabled=0 WHERE worker_id=?", (a.worker_id,))
            print(f"worker {a.worker_id} already ran jobs, so its history is kept and it is switched off instead")
    finally:
        conn.close()
    return 0


def _worker(a) -> int:
    return {"add": _worker_add, "list": _worker_list, "probe": _worker_probe,
            "remove": _worker_remove, "pair": _worker_pair}[a.wcmd](a)


# -- hera worker pair / hera pair (unit R9.3; hera/dhca/pairing.py, docs/TWO-MACHINES.md section 9) ------
WORKER_CERT_NAME = "worker"          # <HERA_HOME>/certs/worker.{crt,key}: the worker's own pair, made once
PAIRING_FILE_NAME = "worker-pairing.json"


def _own_keypair(name: str):
    """(key, cert) of this computer's own pair under certs_dir(), made with openssl on first use.
    Refuses half a pair and a key other users can read."""
    import os
    from . import certs
    root = paths.certs_dir()
    key, crt = root / f"{name}.key", root / f"{name}.crt"
    if not key.exists() and not crt.exists():
        key, crt = certs.make_keypair(name, root)
        print(f"made this computer's {name} key and certificate in {root} (the key never leaves this computer)",
              file=sys.stderr)
    elif not (key.is_file() and crt.is_file()):
        raise certs.CertError(f"only one of {key.name} and {crt.name} is in {root}; move it away and run this again")
    if os.name == "posix" and os.stat(key).st_mode & 0o077:
        raise certs.CertError(f"the key {key} can be read by other users of this computer; fix it with: chmod 600 {key}")
    return key, crt


def _worker_pair(a) -> int:
    """On the worker: arm pairing mode and print the one line to paste."""
    import os
    import time
    from . import certs
    from .dhca import pairing as PR
    host = PR.PLACEHOLDER_HOST
    try:
        if a.address is not None:
            host = PR.check_host(a.address.strip())
        port = PR.check_port(a.port)
        _key, crt = _own_keypair(WORKER_CERT_NAME)
        fingerprint = certs.fingerprint(crt)
    except (PR.PairingError, certs.CertError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    code = PR.new_code()
    expires_at = int(time.time()) + PR.TTL_S
    target = paths.hera_home() / PAIRING_FILE_NAME
    tmp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(PR.encode_arm(PR.code_hash(code), expires_at, fingerprint))
        os.replace(tmp, target)                 # only the code's hash is stored, never the code
    except OSError as e:
        print(f"error: could not write {target}: {e.strerror or type(e).__name__}", file=sys.stderr)
        return 1
    line = PR.format_line(host, port, fingerprint, code)
    until = time.strftime("%H:%M", time.localtime(expires_at))
    print(f"Pairing is on until {until} (10 minutes). On the coordinator, run (NAME is a short name you pick, "
          "for example pc-1):", file=sys.stderr)
    print(f"  hera pair NAME '{line}'", file=sys.stderr)
    if host == PR.PLACEHOLDER_HOST:
        print(f"Replace {PR.PLACEHOLDER_HOST} with this computer's Tailscale name first (or run again with "
              "--address); the coordinator refuses the line until you do.", file=sys.stderr)
    print("The worker program must be running, with \"pairing_file\" set to "
          f"{target} in its config. The code works once; 3 wrong tries lock it.", file=sys.stderr)
    print(line, flush=True)
    return 0


def _pair_parser(sub) -> None:
    pp = sub.add_parser("pair", help="pair this computer (the coordinator) with a worker, using the line "
                                     "`hera worker pair` printed on the worker",
                        description="Paste the whole line that `hera worker pair` printed on the worker, in "
                                    "quotes. HERA connects through the privacy gateway, checks that the worker's "
                                    "certificate matches the fingerprint in the line BEFORE sending anything, then "
                                    "sends the one-time code and this computer's public certificate (never its "
                                    "key). On success the worker is registered here, as `hera worker add` would.")
    pp.add_argument("worker_id", metavar="NAME", help="short name for the worker, for example pc-1")
    pp.add_argument("line", metavar="LINE", help="the line from `hera worker pair`, in quotes")
    pp.add_argument("--labels", default="public",
                    help="what the worker may ever receive, comma separated, from: public, personal, "
                         "proprietary (default: public; sensitive data never goes to a worker)")
    pp.add_argument("--by", default="human:owner", help="who is pairing: human:<name> (default human:owner)")
    pp.add_argument("--timeout", type=float, default=15.0, help="seconds to wait in total (default 15)")


def _pair(a) -> int:
    """On the coordinator: pair with a worker through the gateway's pinned worker path."""
    import re
    from . import certs
    from .dhca import pairing as PR
    from .dhca.dispatch import CredentialError, coordinator_credentials
    from .privacy.gateway import (PAIR_ID_PREFIX, PAIR_ORIGIN, PIN_MISMATCH, Destination, Gateway, Segment,
                                  WorkerEndpoint, worker_url_problem)
    from .privacy.grants import GrantStore
    from .privacy.labels import LabelStore, content_hash
    from .privacy.policy import load_policy
    from .privacy.scanners import BLOCKING, default_scanners
    from .types import Label, RepoClass
    wid = a.worker_id
    if not re.fullmatch(_WORKER_ID_RE, wid) or wid == "local":
        print("error: the worker name must be 1 to 32 lowercase letters, digits or dashes, and not 'local'",
              file=sys.stderr)
        return 2
    if not _valid_worker_timeout(a.timeout):
        print("error: --timeout must be finite and above 0", file=sys.stderr)
        return 2
    try:
        line = PR.parse_line(a.line)
    except PR.PairingError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    problem = worker_url_problem(line.url)
    if problem is not None:
        print(f"error: not an acceptable worker address: {problem}", file=sys.stderr)
        return 2
    labels = _check_worker_labels(a.labels)
    if labels is None or not a.by.startswith("human:") or len(a.by) == 6:
        print("error: --labels must be a list from: " + ", ".join(_WORKER_LABELS) + "; --by must look like "
              "human:<name>", file=sys.stderr)
        return 2
    conn = _open_db()
    if conn is None:
        return 1
    try:
        if conn.execute("SELECT 1 FROM workers WHERE worker_id=?", (wid,)).fetchone() is not None:
            print("error: a worker with that name already exists; pick another name", file=sys.stderr)
            return 2
        try:
            _own_keypair("coordinator")
            cert, key = coordinator_credentials(warn=lambda m: print(f"warning: {m}", file=sys.stderr))
            with open(cert, encoding="ascii") as f:
                pem = f.read()
            message = PR.encode_pair_request(line.code, pem)       # the public certificate only
        except (certs.CertError, CredentialError, PR.PairingError, OSError, ValueError) as e:
            print(f"error: this computer's certificate: {e}", file=sys.stderr)
            return 2
        digest = content_hash(message)
        label = Label(PAIR_ID_PREFIX + digest, RepoClass.PUBLIC, digest, (), (PAIR_ORIGIN,))
        store = LabelStore(conn)
        store.put(label)
        try:
            policy = load_policy(paths.policy_dir() / "policy.toml")
        except Exception as e:
            print(f"error: policy.toml: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        dest = Destination(wid, line.url, worker=WorkerEndpoint(fingerprint=line.fingerprint, client_cert=cert,
                                                               client_key=key, timeout_s=a.timeout))
        gateway = Gateway(conn, store, GrantStore(conn), {wid: dest}, scanners=default_scanners(policy),
                          blocking=BLOCKING, **_WORKER_SEAMS)
        res = gateway.send(wid, [Segment(label.artefact_id, message)], purpose="dhca:pair",
                           envelope=PR.envelope)
        if not res.sent:
            if res.reason == PIN_MISMATCH:
                print("error: the worker's certificate does NOT match the fingerprint in the line; nothing was "
                      "sent. Check you pasted the line from the right computer.", file=sys.stderr)
            elif res.transport_error:
                print(f"error: the worker was not reached ({res.reason}). Is the worker program running, and "
                      "was `hera worker pair` run there in the last 10 minutes?", file=sys.stderr)
            else:
                print(f"error: the privacy gateway refused the pair message: {res.reason}", file=sys.stderr)
            return 1
        try:
            status = PR.decode_pair_reply(res.body) if res.status == 200 else None
        except PR.PairingError:
            status = None
        if status != "paired":
            why = {"wrong_code": "the code was wrong (check the line; tries are limited)",
                   "locked": "3 wrong codes: pairing is locked; run `hera worker pair` on the worker again",
                   "expired": "the code expired; run `hera worker pair` on the worker again",
                   "closed": "pairing mode is not on; run `hera worker pair` on the worker again",
                   "failed": "the worker could not store this computer's certificate; see its output"}
            print(f"error: the worker did not pair: {why.get(status, 'its answer was not understood')}",
                  file=sys.stderr)
            return 1
        err = _insert_worker(conn, wid, line.url, line.fingerprint, labels, a.by)
        if err is not None:
            print(f"error: the worker paired but could not be registered here: {err}", file=sys.stderr)
            return 1
    finally:
        conn.close()
    print(f"paired with worker {wid} (certificate {line.fingerprint[:_FP_SHOWN]}...). "
          f"Run `hera worker probe {wid}` to check it.")
    return 0


def _jobs_parser(sub) -> None:
    jb = sub.add_parser("jobs", help="jobs sent to workers")
    jsub = jb.add_subparsers(dest="jcmd", required=True)
    jl = jsub.add_parser("list", help="the newest jobs: job, task, worker, state, attempt (no secrets are shown)")
    jl.add_argument("--task", help="only the jobs of this task")
    jl.add_argument("--limit", type=int, default=50, help="how many to show (default 50)")
    jl.add_argument("--json", action="store_true", help="print the list as JSON")


def _jobs(a) -> int:
    import json
    if not 1 <= a.limit <= 100_000:
        print("error: --limit must be between 1 and 100000", file=sys.stderr)
        return 2
    import dataclasses
    from .ui import views
    conn = _open_db()
    if conn is None:
        return 1
    try:
        rows = [dataclasses.asdict(j) for j in views.jobs(conn, a.task, a.limit)]
    finally:
        conn.close()
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no jobs yet")
    for r in rows:
        print("  ".join([r["job_id"], r["task_id"], r["worker_id"] or "-", r["state"], f"attempt={r['attempt']}"]))
    return 0


def _sim_parser(sub) -> None:
    sm = sub.add_parser("sim", help="try the job scheduler on invented workers (simulated numbers, nothing real runs)",
                        description="Runs the scheduler simulator on made-up scenarios and prints how long each "
                                    "scheduling policy takes. The numbers are SIMULATED, not measured. The same "
                                    "seed always gives the same answer.")
    sm.add_argument("--scenario", default="all", help="a scenario name, or 'all' (default)")
    sm.add_argument("--seed", type=int, default=None, help="random seed (default: each scenario's own)")
    sm.add_argument("--list", action="store_true", help="list the scenarios and stop")
    sm.add_argument("--json", action="store_true", help="print the scenario list or results as JSON")


def _sim_secs(ms: int | None) -> str:
    return "did not finish" if ms is None else f"{ms // 1000}.{(ms % 1000) // 100} s"


def _sim(a) -> int:
    import json
    from .dhca import sim
    if a.list:
        if a.json:
            print(json.dumps([{"scenario": entry.name, "description": entry.description}
                              for entry in sim.SCENARIOS.values()], indent=2))
        else:
            for s in sim.SCENARIOS.values():
                print(f"{s.name:<16} {s.description}")
        return 0
    names = list(sim.SCENARIOS) if a.scenario == "all" else [a.scenario]
    if any(n not in sim.SCENARIOS for n in names):
        print(f"error: unknown scenario; known: {', '.join(sim.SCENARIOS)}", file=sys.stderr)
        return 2
    out = []
    for n in names:
        sc = sim.SCENARIOS[n]
        seed = sc.seed if a.seed is None else a.seed
        res = {pol: sim.simulate(sc, pol, seed) for pol in sim.POLICIES}
        done = {p: r.makespan_ms for p, r in res.items() if r.makespan_ms is not None}
        best = min(done, key=lambda p: (done[p], sim.POLICIES.index(p))) if done else None
        out.append({"scenario": n, "description": sc.description, "seed": seed, "fastest": best,
                    "policies": {p: {"makespan_ms": r.makespan_ms, "lost_attempts": r.lost_attempts,
                                     "backups": r.backups} for p, r in res.items()}})
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    for k, o in enumerate(out):
        if k:
            print()
        print(f"{o['scenario']}: {o['description']} (simulated, seed {o['seed']})")
        for p, r in o["policies"].items():
            print(f"  {p:<11} all jobs done in {_sim_secs(r['makespan_ms'])}; "
                  f"{r['lost_attempts']} lost attempts, {r['backups']} backup runs")
        print(f"  fastest: {o['fastest'] or 'none finished'}")
    return 0


# -- hera model add | list | remove (SEC.3b: the models HERA's local runtimes may load, models.lock) -------
_MODEL_PREFIX_MIN = 6          # hex characters a `remove` prefix needs at least


def _model_parser(sub) -> None:
    md = sub.add_parser("model", help="the models HERA may run on this computer: add, list, remove",
                        description="HERA only starts a local model whose files you added here. Adding a model "
                                    "records a fingerprint of each file (no file paths are kept); if a file "
                                    "changes later, HERA refuses it until you add it again.")
    msub = md.add_subparsers(dest="mcmd", required=True)
    ma = msub.add_parser("add", help="allow a model: a .gguf file, or a folder with .safetensors files (MLX)",
                         description="Allow one model that is already on this computer: a .gguf file, or a "
                                     "model folder with .safetensors files (for example an MLX model). Older "
                                     "formats that can run code (.bin, .pt, .pth, .pkl, .ckpt) are refused, "
                                     "and so are shortcuts (symbolic links) and model names that would need a "
                                     "download.")
    ma.add_argument("path", metavar="FILE_OR_FOLDER")
    msub.add_parser("list", help="show every allowed model file")
    mr = msub.add_parser("remove", help="stop allowing a model file (by the start of its fingerprint)")
    mr.add_argument("digest", metavar="FINGERPRINT",
                    help=f"the start of the fingerprint `hera model list` shows (at least {_MODEL_PREFIX_MIN} "
                         "characters)")
    mr.add_argument("--yes", action="store_true", help="do not ask for confirmation")


def _model_size(n: int) -> str:
    for unit, scale in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= scale:
            return f"{n / scale:.1f} {unit}"
    return f"{n} bytes"


def _model(a) -> int:
    from . import modelpolicy as mp
    if a.mcmd == "add":
        try:
            real, entries = mp.add_model(a.path)
        except mp.ModelRefused as e:
            print(f"Not added: {e}", file=sys.stderr)
            return 2
        except OSError as e:
            print(f"Not added: could not save the list of allowed models ({type(e).__name__})", file=sys.stderr)
            return 2
        kind = "model folder" if real.is_dir() else "model file"
        total = sum(e["size"] for _, e in entries)
        print(f"Added the {kind} {real.name}: {len(entries)} file(s), {_model_size(total)}.")
        for digest, e in entries:
            print(f"  name: {e['name']}  format: {e['format']}  size: {_model_size(e['size'])}  "
                  f"fingerprint: {digest}")
        print("HERA may now run it. If any of these files changes, add the model again.")
        return 0
    try:
        data = mp.load_lock()
    except mp.ModelRefused as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    models = (data or {}).get("models", {})
    if a.mcmd == "list":
        if not models:
            print("No models are allowed yet. Add one with: hera model add <model file or folder>")
            return 0
        for digest, e in sorted(models.items(), key=lambda kv: (kv[1].get("note", ""), kv[1]["name"], kv[0])):
            note = f"  ({e['note']})" if e.get("note") else ""
            print(f"{digest[:19]}  {e['name']}  {e['format']}  {_model_size(e['size'])}{note}")
        print(f"{len(models)} allowed model file(s). Remove one with: hera model remove <fingerprint start>")
        return 0
    want = a.digest.strip().lower()
    want = want if want.startswith("sha256:") else "sha256:" + want
    if len(want) - len("sha256:") < _MODEL_PREFIX_MIN or not all(c in "0123456789abcdef" for c in want[7:]):
        print(f"error: give at least the first {_MODEL_PREFIX_MIN} characters (0-9, a-f) of the fingerprint "
              "that `hera model list` shows", file=sys.stderr)
        return 2
    hits = sorted(d for d in models if d.startswith(want))
    if not hits:
        print("error: no allowed model has a fingerprint starting like that (see `hera model list`)",
              file=sys.stderr)
        return 2
    if len(hits) > 1:
        print("error: more than one model matches; give more of the fingerprint:", file=sys.stderr)
        for d in hits:
            print(f"  {d}  {models[d]['name']}", file=sys.stderr)
        return 2
    digest = hits[0]
    name = models[digest]["name"]
    if not a.yes:
        try:
            answer = input(f"Stop allowing {name} ({digest[:19]})? HERA will then refuse to run it. [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing removed.")
            return 1
    try:
        mp.remove_entry(digest)
    except (mp.ModelRefused, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Removed {name}. HERA will no longer run it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
