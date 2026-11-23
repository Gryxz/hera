"""`hera checks freeze`, `hera run` and `hera task status` against scripted loopback providers
configured in a temporary hera.toml."""
import re

import pytest

from hera import cli
from scripted_llm import ScriptedLLM, step
from toyrepo import CALC, CHECK_FILES, CORRECT_CALC, approve_toy_summary, make_toy

OBJECTIVE = "Add parse_amount to calc.py."
WRONG_CALC = CALC + "\n\ndef parse_amount(text):\n    return 0.0\n"

SPEC = '''
[[requirement]]
id = "R-1"
text = "parse_amount('12.50') returns 12.5"

[[requirement]]
id = "R-2"
text = "parse_amount('') raises ValueError"

[[requirement]]
id = "R-3"
text = "add is unchanged"

[[check]]
id = "chk-r1-basic"
requirements = ["R-1"]
visibility = "visible"
file = "test_parse_amount.py"
node = "test_basic_amount"

[[check]]
id = "chk-r2-empty"
requirements = ["R-2"]
visibility = "visible"
file = "test_parse_amount.py"
node = "test_empty_raises"

[[check]]
id = "chk-hidden-r1-seven"
requirements = ["R-1"]
visibility = "hidden"
file = "test_parse_hidden_zq.py"
node = "test_zq_hidden_seven"

[[check]]
id = "chk-r3-add"
requirements = ["R-3"]
visibility = "visible"
file = "test_calc_unchanged.py"
node = "test_add_unchanged"
kind = "regression"
'''

BAD_SPEC = SPEC.replace('file = "test_calc_unchanged.py"', 'file = "test_broken_regression.py"')


def attempt(code):
    return [step("w", ("write_file", {"path": "calc.py", "content": code})),
            step("s", ("submit", {"summary": "done", "declared_scope": ["calc.py"]}))]


@pytest.fixture
def world(hera_home, tmp_path, monkeypatch):
    """An initialised HERA home, the toy source repository (class public in the policy) and a spec directory."""
    toy = make_toy(tmp_path / "t")
    assert cli.main(["init"]) == 0
    (hera_home / "policy" / "policy.toml").write_text(
        f'[[repo]]\nid = "toy-src"\npath = "{toy.source}"\nclass = "public"\n', encoding="utf-8")
    specdir = tmp_path / "spec"
    specdir.mkdir()
    for name, data in CHECK_FILES.items():
        (specdir / name).write_bytes(data)
    (specdir / "test_broken_regression.py").write_text(
        "from calc import add\n\n\ndef test_add_unchanged():\n    assert add(2, 3) == 6\n", encoding="utf-8")
    (specdir / "spec.toml").write_text(SPEC, encoding="utf-8")
    (specdir / "bad.toml").write_text(BAD_SPEC, encoding="utf-8")
    monkeypatch.setenv("HERA_TEST_KEY", "invented-key-for-cli-tests-0001")
    servers = []

    def configure(default=None, strong=None, extra=""):
        parts = ['[budget]\nper_task_usd = 3.0\n',
                 '[prices]\nas_of = "2026-11-16"\n[prices.tiers.default]\ninput = 2.0\noutput = 10.0\n'
                 '[prices.tiers.strong]\ninput = 8.0\noutput = 40.0\n']
        for name, tier, script in (("default", "default", default), ("strong", "strong", strong)):
            if script is None:
                continue
            llm = ScriptedLLM("openai", script)
            servers.append(llm)
            parts.append(f'[providers.{name}]\nkind = "openai_compat"\nurl = "{llm.url}"\nmodel = "mock-{name}"\n'
                         f'key_env = "HERA_TEST_KEY"\ntier = "{tier}"\n')
        (hera_home / "hera.toml").write_text("\n".join(parts) + extra, encoding="utf-8")
        return servers
    world_ = type("World", (), {})()
    world_.toy, world_.specdir, world_.configure, world_.home = toy, specdir, configure, hera_home
    yield world_
    for s in servers:
        s.close()


def freeze(world, task, spec="spec.toml", *extra, capsys=None):
    """Imports and approves a summary of the toy requirements for the task, then freezes against it
    (unless the caller passes its own --summary)."""
    if "--summary" not in extra:
        extra = ("--summary", approve_toy_summary(task, world.specdir), *extra)
    return cli.main(["checks", "freeze", "--task", task, "--repo", str(world.toy.source),
                     "--spec", str(world.specdir / spec), "--allow-unsandboxed", *extra])


def hash_of(out):
    m = re.search(r"check-set hash: ([0-9a-f]{64})", out)
    assert m, out
    return m.group(1)


def test_freeze_refuses_an_invalid_spec_and_freezes_a_valid_one(world, capsys):
    assert freeze(world, "ck1", "bad.toml") == 3
    out = capsys.readouterr().out
    assert "chk-r3-add: invalid" in out and "regression_fails_on_base" in out and "not frozen" in out
    assert "check-set hash" not in out
    from hera import paths
    assert not (paths.checks_dir() / "ck1").exists()                         # nothing was frozen
    assert freeze(world, "ck1", "bad.toml", "--skip-validation") == 0       # an explicit override
    capsys.readouterr()
    assert freeze(world, "ck2") == 0
    out = capsys.readouterr().out
    assert "chk-r1-basic: valid" in out and "chk-hidden-r1-seven: valid" in out
    h = hash_of(out)
    assert (paths.checks_dir() / "ck2" / h / "manifest.json").is_file()
    assert "sensitive" not in out                                            # the repository is in the policy
    assert freeze(world, "ck2") == 0 and hash_of(capsys.readouterr().out) == h       # idempotent


def _stored_health(task):
    from hera import paths
    from hera.store import db
    conn = db.connect(paths.db_path())
    try:
        return {r["id"]: (r["health"], r["health_evidence_json"]) for r in conn.execute("SELECT * FROM checks WHERE checkset_hash IN "
                                                                                      "(SELECT hash FROM checksets WHERE task_id=?)", (task,))}
    finally:
        conn.close()


def test_freeze_stores_the_validated_health_of_every_check(world, capsys):
    import json
    assert freeze(world, "hl1") == 0
    out = capsys.readouterr().out
    assert "check chk-r1-basic: valid (missing_feature" in out                 # the one-line summary per check
    stored = _stored_health("hl1")
    assert {k: v[0] for k, v in stored.items()} == {"chk-r1-basic": "valid", "chk-r2-empty": "valid",
                                                    "chk-hidden-r1-seven": "valid", "chk-r3-add": "valid"}
    ev = json.loads(stored["chk-r3-add"][1])
    assert ev["rule"] == "regression_passes" and ev["runs"] == 3 and ev["statuses"] == ["pass"] * 3
    assert "check health" not in out                                           # nothing weak: no extra line


def test_freeze_with_skip_validation_records_unvalidated_not_empty(world, capsys):
    assert freeze(world, "hl2", "spec.toml", "--skip-validation") == 0
    out = capsys.readouterr().out
    assert "check chk-r1-basic: unvalidated (not validated on the base commit)" in out
    assert "check health: 4 unvalidated of 4" in out
    stored = _stored_health("hl2")
    assert {v[0] for v in stored.values()} == {"unvalidated"} and len(stored) == 4


def test_validation_replaces_unvalidated_when_the_same_set_is_frozen_again(world, capsys):
    assert freeze(world, "hl3", "spec.toml", "--skip-validation") == 0
    assert freeze(world, "hl3") == 0                                           # same content, now validated
    assert {v[0] for v in _stored_health("hl3").values()} == {"valid"}
    assert freeze(world, "hl3", "spec.toml", "--skip-validation") == 0         # skipping never erases a result
    assert {v[0] for v in _stored_health("hl3").values()} == {"valid"}


def test_weak_checks_are_stored_and_surfaced_in_task_status_and_report(world, capsys):
    (world.specdir / "weak.toml").write_text(SPEC.replace('kind = "regression"', 'kind = "new"'))
    world.configure(default=attempt(CORRECT_CALC), strong=[])
    assert freeze(world, "hl4", "weak.toml") == 0                              # weak is allowed, but recorded
    out = capsys.readouterr().out
    assert "check chk-r3-add: weak (passes_before_change" in out and "check health: 1 weak" in out
    assert _stored_health("hl4")["chk-r3-add"][0] == "weak"
    h = hash_of(out)
    assert cli.main(["run", "--task", "hl4", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"]) == 0
    capsys.readouterr()
    assert cli.main(["task", "status", "hl4"]) == 0
    assert "check health: 1 weak (pass before the change) of 4" in capsys.readouterr().out
    assert cli.main(["report"]) == 0
    assert "weak checks: 1 of 4 in the check sets of 1 task(s): hl4" in capsys.readouterr().out
    assert cli.main(["report", "--json"]) == 0
    import json
    assert json.loads(capsys.readouterr().out)["check_health"] == {
        "checks": 4, "weak": 1, "tasks_with_weak": ["hl4"]}


def test_task_status_without_weak_or_unvalidated_checks_has_no_health_line(world, capsys):
    assert freeze(world, "hl5") == 0
    capsys.readouterr()
    assert cli.main(["task", "status", "hl5"]) == 0
    assert "check health" not in capsys.readouterr().out


def test_freeze_reports_spec_errors(world, capsys):
    (world.specdir / "missing.toml").write_text(SPEC.replace("test_parse_amount.py", "test_no_such_file.py"))
    assert freeze(world, "ck3", "missing.toml") == 2
    assert "inside the spec's directory" in capsys.readouterr().err
    (world.specdir / "escape.toml").write_text(SPEC.replace('file = "test_parse_amount.py"', 'file = "../x/test_a.py"'))
    assert freeze(world, "ck4", "escape.toml") == 2
    assert cli.main(["checks", "freeze", "--task", "ck5", "--repo", str(world.toy.source), "--summary", "0" * 64,
                     "--spec", str(world.specdir / "nope.toml")]) == 2


def test_run_happy_path_and_task_status(world, capsys):
    servers = world.configure(default=attempt(CORRECT_CALC), strong=[])
    assert freeze(world, "run1") == 0
    h = hash_of(capsys.readouterr().out)
    code = cli.main(["run", "--task", "run1", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "status: PASSED" in out and "verdict: PASS" in out and "spent: $" in out and "attempts: 1" in out
    assert "in_process_only: R-1" in out                                      # a pytest-only check set says so
    assert re.search(r"\[1\] routing: implementer runs on `default`", out)
    assert "verified: PASS" in out and "stopped: PASSED" in out
    assert servers[1].requests == []                                          # the strong server was never asked
    assert cli.main(["task", "status", "run1"]) == 0
    out = capsys.readouterr().out
    assert "[1] routing" in out and "attempt 1 started" in out and "attempt 1 verified: PASS" in out
    assert out.strip().splitlines()[-1] == "status: PASSED"
    assert cli.main(["task", "status", "nope"]) == 2
    # running a finished task again changes nothing and still exits 0
    assert cli.main(["run", "--task", "run1", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"]) == 0
    assert len(servers[0].requests) == 2


def test_run_exits_3_when_the_task_fails(world, capsys):
    servers = world.configure(default=attempt(WRONG_CALC) * 4)
    assert freeze(world, "run2", "spec.toml", "--skip-validation") == 0
    h = hash_of(capsys.readouterr().out)
    code = cli.main(["run", "--task", "run2", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"])
    out = capsys.readouterr().out
    assert code == 3 and "status: FAILED" in out and "verdict: FAIL" in out
    assert out.count("verified: FAIL") == 4
    assert len(servers[0].requests) == 8


def test_run_exits_3_when_the_cap_ends_the_task(world, capsys):
    servers = world.configure(default=attempt(CORRECT_CALC))
    assert freeze(world, "run3", "spec.toml", "--skip-validation") == 0
    h = hash_of(capsys.readouterr().out)
    code = cli.main(["run", "--task", "run3", "--checkset", h, "--objective", OBJECTIVE, "--max-usd", "0.001",
                     "--allow-unsandboxed"])
    assert code == 3 and "status: BUDGET_CENSORED" in capsys.readouterr().out
    assert servers[0].requests == []


def test_run_exits_3_for_a_repository_that_is_not_in_the_policy(world, capsys):
    servers = world.configure(default=attempt(CORRECT_CALC))
    (world.home / "policy" / "policy.toml").write_text("", encoding="utf-8")
    assert freeze(world, "run4", "spec.toml", "--skip-validation") == 0
    out = capsys.readouterr().out
    assert "counts as sensitive" in out
    h = hash_of(out)
    code = cli.main(["run", "--task", "run4", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"])
    assert code == 3 and "status: BLOCKED_PRIVACY" in capsys.readouterr().out
    assert servers[0].requests == []


def test_run_configuration_errors_exit_2(world, capsys):
    world.configure(default=attempt(CORRECT_CALC))
    assert freeze(world, "run5", "spec.toml", "--skip-validation") == 0
    h = hash_of(capsys.readouterr().out)
    assert cli.main(["run", "--task", "run5", "--checkset", "0" * 64, "--objective", OBJECTIVE]) == 2
    assert "unknown check set" in capsys.readouterr().err
    assert cli.main(["run", "--task", "other", "--checkset", h, "--objective", OBJECTIVE]) == 2
    world.configure(default=None, strong=[])                                  # no provider for the default tier
    assert cli.main(["run", "--task", "run5", "--checkset", h, "--objective", OBJECTIVE]) == 2
    assert "no provider for the default tier" in capsys.readouterr().err
    (world.home / "hera.toml").unlink()
    assert cli.main(["run", "--task", "run5", "--checkset", h, "--objective", OBJECTIVE]) == 2


def test_run_arm_bare_makes_one_attempt_records_the_arm_and_refuses_a_conflicting_one(world, capsys):
    servers = world.configure(default=attempt(WRONG_CALC) * 4, strong=[step("a diagnosis"), *attempt(CORRECT_CALC)])
    assert freeze(world, "arm1", "spec.toml", "--skip-validation") == 0
    h = hash_of(capsys.readouterr().out)
    base = ["run", "--task", "arm1", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"]
    assert cli.main([*base, "--arm", "bare"]) == 3
    out = capsys.readouterr().out
    assert "status: FAILED" in out and "attempts: 1" in out and out.count("verified: FAIL") == 1
    assert "arm bare" in out.split("\n")[0]
    assert len(servers[0].requests) == 2 and servers[1].requests == []
    assert cli.main([*base, "--arm", "hera"]) == 2                            # a conflicting arm is refused
    assert "`bare` arm" in capsys.readouterr().err
    assert cli.main(base) == 3 and "attempts: 1" in capsys.readouterr().out    # no flag: the recorded arm stands
    with pytest.raises(SystemExit):
        cli.main([*base, "--arm", "both"])


def test_task_judge_records_a_persons_opinion_and_the_report_counts_it(world, capsys):
    world.configure(default=attempt(CORRECT_CALC) + attempt(WRONG_CALC) * 4)
    assert freeze(world, "jg1") == 0
    h = hash_of(capsys.readouterr().out)
    assert cli.main(["run", "--task", "jg1", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"]) == 0
    capsys.readouterr()
    judge = ["task", "judge", "jg1"]
    for bad in (["--verdict", "wrong", "--by", "connor"], ["--verdict", "wrong", "--by", "human:"],
                ["--verdict", "wrong", "--by", "agent:claude"]):
        assert cli.main([*judge, *bad]) == 2
        assert "must be a person" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main([*judge, "--verdict", "maybe", "--by", "human:connor"])
    with pytest.raises(SystemExit):
        cli.main([*judge, "--verdict", "wrong"])                              # --by is required
    capsys.readouterr()
    assert cli.main([*judge, "--verdict", "wrong", "--by", "human:connor", "--note", "only handles the plain case"]) == 0
    assert "task jg1 judged wrong by human:connor" in capsys.readouterr().out
    assert cli.main(["report"]) == 0
    out = capsys.readouterr().out
    assert "false-pass rate (PASS tasks a person judged wrong): 1/1 (100%) (n<5); PASS tasks not yet judged: 0" in out
    assert cli.main([*judge, "--verdict", "correct", "--by", "human:connor"]) == 0      # a later one supersedes
    capsys.readouterr()
    assert cli.main(["report", "--json"]) == 0
    import json
    fp = json.loads(capsys.readouterr().out)["summary"]["false_pass"]
    assert (fp["wrong"], fp["judged"], fp["not_judged"]) == (0, 1, 0)
    assert cli.main(["task", "status", "jg1"]) == 0
    out = capsys.readouterr().out
    assert "judged wrong by human:connor: only handles the plain case (a person's opinion; no verdict changed)" in out
    assert "judged correct by human:connor" in out and out.strip().splitlines()[-1] == "status: PASSED"
    assert cli.main(["run", "--task", "jg1", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"]) == 0
    assert "status: PASSED" in capsys.readouterr().out                                 # still finished, as stored
    # a task that did not pass cannot be judged, and an unknown task neither
    assert freeze(world, "jg2", "spec.toml", "--skip-validation") == 0
    h2 = hash_of(capsys.readouterr().out)
    assert cli.main(["run", "--task", "jg2", "--checkset", h2, "--objective", OBJECTIVE, "--allow-unsandboxed",
                     "--arm", "bare"]) == 3
    capsys.readouterr()
    assert cli.main(["task", "judge", "jg2", "--verdict", "wrong", "--by", "human:connor"]) == 2
    assert "no final PASS" in capsys.readouterr().err
    assert cli.main(["task", "judge", "nope", "--verdict", "wrong", "--by", "human:connor"]) == 2
    assert "no such task" in capsys.readouterr().err


# ---- hera run --tools (TP.7, docs/TOOLS.md section 5) -------------------------------------------------
TOOL_PACK = '''name = "{name}"
kind = "command"
description = "Echo the arguments."
usage = "Pass words in args."

[command]
argv = ["{{python}}", "-c", "import sys; print(sys.argv[1:])"]
max_args = 4
timeout_s = 30
'''


def tool_pack(world, capsys, name, *, approve=True):
    f = world.specdir / f"{name}.pack.toml"
    f.write_text(TOOL_PACK.format(name=name), encoding="utf-8")
    assert cli.main(["tool", "import", str(f)]) == 0
    h = capsys.readouterr().out.split("hash: ")[1].split()[0]
    if approve:
        assert cli.main(["tool", "approve", h, "--by", "human:alex", "--may-leave-machine", "yes"]) == 0
        capsys.readouterr()
    return h


def _events(task):
    import sqlite3
    from hera import paths
    c = sqlite3.connect(paths.db_path())
    try:
        return [(k, d) for k, d in c.execute("SELECT kind, detail_json FROM task_events WHERE task_id=? ORDER BY seq",
                                              (task,))]
    finally:
        c.close()


def _rows(sql, *args):
    import sqlite3
    from hera import paths
    c = sqlite3.connect(paths.db_path())
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def test_run_tools_refuses_unknown_unapproved_repeated_or_nine_names_with_nothing_logged(world, capsys):
    world.configure(default=attempt(CORRECT_CALC))
    for i in range(9):
        tool_pack(world, capsys, f"p{i}")
    tool_pack(world, capsys, "draftonly", approve=False)
    assert freeze(world, "tl1", "spec.toml", "--skip-validation") == 0
    h = hash_of(capsys.readouterr().out)
    base = ["run", "--task", "tl1", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed", "--tools"]
    task_row = _rows("SELECT * FROM tasks WHERE id='tl1'")                   # written by the freeze
    for names, why in (("nope", "unknown tool pack 'nope'"), ("draftonly", "no tool pack named 'draftonly' is approved"),
                       ("p1,p2,p1", "a name is repeated: p1"), (",".join(f"p{i}" for i in range(9)), "at most 8"),
                       ("p1,", "an empty name")):
        assert cli.main([*base, names]) == 2, names
        assert why in capsys.readouterr().err
    assert _events("tl1") == [] and _rows("SELECT * FROM tasks WHERE id='tl1'") == task_row
    assert _rows("SELECT * FROM attempt_tools") == []


def test_run_tools_records_the_packs_refuses_another_set_and_continue_reuses_them(world, capsys, real_sandbox):
    import json
    servers = world.configure(default=attempt(CORRECT_CALC))
    echo, other = tool_pack(world, capsys, "echo"), tool_pack(world, capsys, "other")
    assert freeze(world, "tl2", "spec.toml", "--skip-validation") == 0
    h = hash_of(capsys.readouterr().out)
    base = ["run", "--task", "tl2", "--checkset", h, "--objective", OBJECTIVE, "--allow-unsandboxed"]
    assert cli.main([*base, "--tools", "echo", "--max-usd", "0.001"]) == 3
    assert "status: BUDGET_CENSORED" in capsys.readouterr().out and servers[0].requests == []
    routing = json.loads(next(d for k, d in _events("tl2") if k == "routing"))
    assert routing["tools"] == [{"name": "echo", "hash": echo, "kind": "command"}]
    n = len(_events("tl2"))
    for names in ("echo,other", "other", None):                               # another set (or none) is refused
        assert cli.main([*base, *(["--tools", names] if names else [])]) == 2
        assert "different set of tool packs" in capsys.readouterr().err
    assert len(_events("tl2")) == n
    assert cli.main(["task", "continue", "tl2", "--max-usd", "1.5", "--allow-unsandboxed"]) == 0
    assert "status: PASSED" in capsys.readouterr().out
    assert _rows("SELECT attempt_id, pack_hash, offered FROM attempt_tools ORDER BY attempt_id") == \
        [("tl2-a1", echo, 1), ("tl2-a2", echo, 1)]
    assert "x_echo" in json.dumps(servers[0].requests[0]) and other not in json.dumps(_events("tl2"))
    with pytest.raises(SystemExit):
        cli.main(["task", "continue", "tl2", "--tools", "echo"])               # continue takes no --tools
