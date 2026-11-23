"""The implementer loop end to end against scripted mock models: success, crash and resume without a
repeated request, privacy and budget stops, and the odd things a model can do."""
import json

import pytest

from hera.agent import loop as loop_mod
from hera.agent.loop import ResumeMismatch, run_attempt
from hera.config import Budget
from hera.oracle.adapters.pytest_adapter import PytestAdapter
from hera.oracle.checkstore import freeze
from hera.oracle.verify import render_feedback, run_baseline, verify
from hera.types import RepoClass, Verdict as V
from scripted_llm import KEY, MODEL_ID, PRICES, Crash, Env, ScriptedLLM, step
from toyrepo import CHECK_FILES, CHECKS, CORRECT_CALC, REQUIREMENTS

KINDS = ["openai", "anthropic"]
_BASELINE = []


def baseline_for(toy):
    if not _BASELINE:
        _BASELINE.append(run_baseline(toy.repo, PytestAdapter(), allow_unsandboxed=True))
    return _BASELINE[0]


def good_script():
    return [
        step("Look around.", ("list_files", {"path": "."})),
        step("Read it.", ("read_file", {"path": "calc.py"})),
        step("Write it.", ("write_file", {"path": "calc.py", "content": CORRECT_CALC})),
        step("Check.", ("run_visible_checks", {})),
        step("Done.", ("submit", {"summary": "added parse_amount", "declared_scope": ["calc.py"]})),
    ]


@pytest.fixture
def llms():
    made = []

    def make(kind="openai", script=(), fail_on=None):
        m = ScriptedLLM(kind, script, fail_on)
        made.append(m)
        return m
    yield make
    for m in made:
        m.close()


@pytest.fixture
def cs(conn, hera_home):
    return freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))


def make_env(conn, toy, llm, name="cand1", **kw):
    wt = toy.repo.new_candidate(name)
    return Env(conn, llm, wt, **kw)


def visible_verifier(conn, toy, cs):
    def run(commit):
        out = verify(conn, toy.repo, cs, commit, include_hidden=False, allow_unsandboxed=True,
                     baseline=baseline_for(toy))
        return render_feedback(out)
    return run


class CrashingProvider:
    """Delegates to a real provider but dies (like a killed process) before call number ``n``."""
    def __init__(self, inner, n):
        self.inner, self.n, self.count = inner, n, 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def complete(self, *a, **kw):
        self.count += 1
        if self.count == self.n:
            raise Crash()
        return self.inner.complete(*a, **kw)


def crash_in_tools(env, nth, *, stray=False):
    """The nth tool execution (1-based, across the run) runs for real, then the process 'dies'."""
    real, state = env.toolbox.execute, {"n": 0}

    def execute(call, *, artefact_id):
        state["n"] += 1
        if state["n"] == nth:
            if stray:
                real(call, artefact_id=artefact_id)
                (env.wt.path / "stray.txt").write_text("left behind by the crashed run")
            raise Crash()
        return real(call, artefact_id=artefact_id)
    env.toolbox.execute = execute


# ---- the headline: a scripted model fixes the toy repository and the oracle passes it ----------
@pytest.mark.parametrize("kind", KINDS)
def test_scripted_model_fixes_toy_repo_and_oracle_passes(conn, toy, cs, llms, kind):
    llm = llms(kind, good_script())
    env = make_env(conn, toy, llm, verify_visible=None)
    env.toolbox.verify_visible = visible_verifier(conn, toy, cs)
    res = env.run()
    assert res.status == "submitted" and res.turns == 5 and res.reason == ""
    assert res.summary == "added parse_amount" and res.declared_scope == ("calc.py",) and res.twin_pattern == ""
    assert len(llm.requests) == 5
    # the final commit verifies with the full check set
    out = verify(conn, toy.repo, cs, res.final_commit, allow_unsandboxed=True,
                 baseline=baseline_for(toy), declared_scope=list(res.declared_scope))
    assert out.verdict is V.PASS, (out.verdict, out.reasons)
    assert toy.repo.changed_paths(toy.base, res.final_commit) == ["calc.py"]
    # the ledger has one row per model call with the right dollars
    rows = env.calls()
    assert len(rows) == 5 and all(r["task_id"] == "toy" and r["purpose"] == "implement" for r in rows)
    assert all(r["model_id"] == MODEL_ID and r["tier"] == "default" for r in rows)
    assert [r["usd"] for r in rows] == [pytest.approx((1000 * 2.0 + 100 * 10.0) / 1e6)] * 5
    assert res.usd == pytest.approx(sum(r["usd"] for r in rows)) and res.usd == pytest.approx(0.015)
    # what the model was shown
    first = llm.requests[0]
    assert len(first["tools"]) == 10
    flat = json.dumps(llm.requests[3])
    assert "list_files" in json.dumps(llm.requests[1]) and "def add" in json.dumps(llm.requests[2])
    assert "parse_amount" in flat
    assert "Verification result: PASS" in json.dumps(llm.requests[4])
    # attempt and turn rows
    a = dict(conn.execute("SELECT * FROM attempts").fetchone())
    assert (a["id"], a["task_id"], a["seq"], a["status"]) == ("toy-a1", "toy", 1, "submitted")
    assert (a["tier"], a["provider"], a["model_id"], a["candidate"]) == ("default", "mock", "mock-model", "cand1")
    assert a["base_commit"] == toy.base and a["final_commit"] == res.final_commit
    assert json.loads(a["declared_scope_json"]) == ["calc.py"] and a["started_at"] and a["ended_at"]
    turns = [dict(r) for r in conn.execute("SELECT * FROM turns ORDER BY seq")]
    assert [t["seq"] for t in turns] == [1, 2, 3, 4, 5] and all(len(t["request_sha256"]) == 64 for t in turns)
    assert turns[-1]["checkpoint_commit"] == res.final_commit
    assert all(t["reply_json"] and t["tool_results_json"] and t["checkpoint_commit"] for t in turns)
    # the key reached the server in a header only; it is nowhere in a body or in the database
    assert all(KEY in h.get("x-api-key", h.get("authorization", "")) for h in llm.headers)
    assert all(KEY not in json.dumps(b) for b in llm.requests)
    assert KEY not in "\n".join(conn.iterdump())
    # an attempt that is over is returned as stored; nothing is requested again
    assert env.run() == res and len(llm.requests) == 5


# ---- resume -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", KINDS)
def test_crash_after_turn_three_resumes_without_repeating_a_request(conn, toy, cs, llms, kind):
    llm = llms(kind, good_script())
    env = make_env(conn, toy, llm)
    env.toolbox.verify_visible = visible_verifier(conn, toy, cs)
    real = env.provider
    env.provider = CrashingProvider(real, 4)
    with pytest.raises(Crash):
        env.run()
    assert len(llm.requests) == 3 and len(env.calls()) == 3
    assert conn.execute("SELECT status FROM attempts").fetchone()[0] == "running"
    assert conn.execute("SELECT COUNT(*) FROM turns WHERE checkpoint_commit IS NOT NULL").fetchone()[0] == 3
    env.provider = real
    res = env.run()
    assert res.status == "submitted" and res.turns == 5
    assert len(llm.requests) == 5 and len(env.calls()) == 5                  # exactly one request per turn
    out = verify(conn, toy.repo, cs, res.final_commit, allow_unsandboxed=True, baseline=baseline_for(toy))
    assert out.verdict is V.PASS


def test_crash_after_reply_stored_before_tools_ran(conn, toy, cs, llms):
    llm = llms("openai", good_script())
    env = make_env(conn, toy, llm)
    env.toolbox.verify_visible = visible_verifier(conn, toy, cs)
    real_execute = env.toolbox.execute
    crash_in_tools(env, 3)                  # turn 3's write_file: reply stored, tool dies first
    with pytest.raises(Crash):
        env.run()
    assert len(llm.requests) == 3
    t3 = conn.execute("SELECT reply_json, tool_results_json FROM turns WHERE seq=3").fetchone()
    assert t3["reply_json"] and t3["tool_results_json"] is None
    env.toolbox.execute = real_execute
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 5 and len(env.calls()) == 5
    assert toy.repo.changed_paths(toy.base, res.final_commit) == ["calc.py"]


def test_partial_tool_effects_are_undone_before_the_tools_run_again(conn, toy, cs, llms):
    llm = llms("anthropic", good_script())
    env = make_env(conn, toy, llm)
    env.toolbox.verify_visible = visible_verifier(conn, toy, cs)
    real_execute = env.toolbox.execute
    crash_in_tools(env, 3, stray=True)      # the write happened, a stray file appeared, then death
    with pytest.raises(Crash):
        env.run()
    assert (env.wt.path / "stray.txt").exists() and "parse_amount" in (env.wt.path / "calc.py").read_text()
    env.toolbox.execute = real_execute
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 5
    assert not (env.wt.path / "stray.txt").exists()
    assert toy.repo.changed_paths(toy.base, res.final_commit) == ["calc.py"]
    assert verify(conn, toy.repo, cs, res.final_commit, allow_unsandboxed=True,
                  baseline=baseline_for(toy)).verdict is V.PASS


def test_crash_while_the_first_tools_run_resets_to_the_attempt_start(conn, toy, llms):
    llm = llms("openai", [step("w", ("write_file", {"path": "a.txt", "content": "1"})),
                          step("s", ("submit", {"summary": "x", "declared_scope": ["a.txt"]}))])
    env = make_env(conn, toy, llm)
    real_execute = env.toolbox.execute
    crash_in_tools(env, 1, stray=True)
    with pytest.raises(Crash):
        env.run()
    env.toolbox.execute = real_execute
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 2
    assert toy.repo.changed_paths(toy.base, res.final_commit) == ["a.txt"]


def test_resume_mismatch_when_messages_change(conn, toy, llms):
    llm = llms("openai", good_script())
    env = make_env(conn, toy, llm)
    real = env.provider
    env.provider = CrashingProvider(real, 3)
    with pytest.raises(Crash):
        env.run()
    assert len(llm.requests) == 2
    env.provider = real
    with pytest.raises(ResumeMismatch):
        env.run(messages=env.messages("A different objective."))
    assert len(llm.requests) == 2
    assert conn.execute("SELECT status FROM attempts").fetchone()[0] == "running"     # nothing was changed
    real.model_id = "another-model"                                                   # also part of the hash
    with pytest.raises(ResumeMismatch):
        env.run()
    real.model_id = "mock-model"
    assert env.run().status == "submitted" and len(llm.requests) == 5


def test_resume_mismatch_when_a_stored_reply_was_altered(conn, toy, llms):
    llm = llms("openai", good_script())
    env = make_env(conn, toy, llm)
    real = env.provider
    env.provider = CrashingProvider(real, 3)
    with pytest.raises(Crash):
        env.run()
    row = conn.execute("SELECT reply_json FROM turns WHERE seq=1").fetchone()[0]
    conn.execute("UPDATE turns SET reply_json=? WHERE seq=1", (row.replace('"."', '"tests"'),))
    env.provider = real
    with pytest.raises(ResumeMismatch):
        env.run()
    assert len(llm.requests) == 2


def test_a_second_run_of_a_new_attempt_number_is_independent(conn, toy, llms):
    llm = llms("openai", good_script() + good_script())
    env = make_env(conn, toy, llm)
    assert env.run(attempt_seq=1).status == "submitted"
    assert env.run(attempt_seq=2).status == "submitted" and len(llm.requests) == 10
    assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 2


# ---- privacy ------------------------------------------------------------------------------------------
def test_sensitive_repository_is_blocked_on_the_first_turn(conn, toy, llms):
    llm = llms("openai", good_script())
    env = make_env(conn, toy, llm, repo_class=RepoClass.SENSITIVE, scanners=True)
    res = env.run()
    assert res.status == "blocked" and res.reason == "destination not permitted for these labels"
    assert llm.requests == [] and env.calls() == [] and res.turns == 0 and res.usd == 0
    rows = env.transmissions()
    assert [r["decision"] for r in rows] == ["blocked"]
    a = conn.execute("SELECT status, summary FROM attempts").fetchone()
    assert (a["status"], a["summary"]) == ("blocked", res.reason)
    assert env.run() == res and llm.requests == []                      # terminal: no retry on its own


def test_unknown_repository_defaults_to_sensitive_and_is_blocked(conn, toy, llms):
    llm = llms("anthropic", good_script())
    env = make_env(conn, toy, llm)
    env.policy.repos.clear()
    assert env.run().status == "blocked" and llm.requests == []


@pytest.mark.parametrize("kind", KINDS)
def test_tool_result_with_a_planted_key_is_blocked(conn, toy, llms, kind):
    key = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5"
    llm = llms(kind, [step("", ("read_file", {"path": "settings.py"})),
                      step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm, scanners=True)
    (env.wt.path / "settings.py").write_text(f"# settings\nTOKEN = '{key}'\n")
    res = env.run()
    assert res.status == "blocked" and res.reason == "restricted data finding"
    assert len(llm.requests) == 1 and key not in json.dumps(llm.requests)
    assert [r["decision"] for r in env.transmissions()] == ["sent", "blocked"]
    assert len(env.calls()) == 1


def test_a_secret_the_model_writes_is_blocked_on_the_way_back(conn, toy, llms):
    key = "AKIA" + "TESTFAKE0000KEY1"
    llm = llms("openai", [step("", ("write_file", {"path": "cfg.py", "content": "# c\n" + key + "\n"})),
                          step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm, scanners=True)
    res = env.run()
    assert res.status == "blocked" and len(llm.requests) == 1
    assert (env.wt.path / "cfg.py").exists()          # the tool ran; only sending it back was refused


# ---- budget -------------------------------------------------------------------------------------------
def test_per_task_cap_ends_the_attempt_as_budget_censored(conn, toy, llms):
    llm = llms("openai", [step("", ("list_files", {}), usage=(10000, 2000)) for _ in range(10)])
    env = make_env(conn, toy, llm, tier="cheap", budget=Budget(per_task_usd=0.05, per_day_usd=100, per_month_usd=1000))
    res = env.run()
    assert res.status == "budget_censored" and res.reason == "per-task cap reached"
    assert len(llm.requests) == 2 and len(env.calls()) == 2 and res.turns == 2
    assert res.usd == pytest.approx(2 * (10000 * 1.0 + 2000 * 4.0) / 1e6)
    assert env.run() == res and len(llm.requests) == 2


# ---- odd model behaviour ------------------------------------------------------------------------------
def tool_contents(request):
    """The text of every tool result in a request body, either wire format."""
    out = []
    for m in request["messages"]:
        if m["role"] == "tool":
            out.append(m["content"])
        elif isinstance(m["content"], list):
            out += [b["content"] for b in m["content"] if b.get("type") == "tool_result"]
    return out


@pytest.mark.parametrize("kind", KINDS)
def test_malformed_arguments_get_an_error_result_not_a_crash(conn, toy, llms, kind):
    bad = "{not json" if kind == "openai" else "garbage"
    llm = llms(kind, [step("", ("read_file", bad)),
                      step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm)
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 2
    (content,) = tool_contents(llm.requests[1])
    assert content.startswith("error:") and "valid JSON" in content
    assert "__invalid__" in json.dumps(llm.requests[1])          # the echo of the bad call is well-formed


@pytest.mark.parametrize("kind", KINDS)
def test_unknown_tool_and_bad_argument_types(conn, toy, llms, kind):
    llm = llms(kind, [step("", ("format_disk", {"path": "/"}), ("read_file", {"path": 12})),
                      step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm)
    assert env.run().status == "submitted"
    contents = tool_contents(llm.requests[1])
    assert len(contents) == 2 and all(c.startswith("error:") for c in contents)


@pytest.mark.parametrize("kind", KINDS)
def test_several_calls_in_one_reply_run_in_order(conn, toy, llms, kind):
    llm = llms(kind, [step("", ("write_file", {"path": "a.txt", "content": "A"}),
                           ("read_file", {"path": "a.txt"}), ("list_files", {})),
                      step("", ("submit", {"summary": "x", "declared_scope": ["a.txt"]}))])
    env = make_env(conn, toy, llm)
    assert env.run().status == "submitted"
    c = tool_contents(llm.requests[1])
    assert c[0].startswith("ok:") and c[1] == "A" and "a.txt" in c[2]


def test_submit_stops_the_remaining_calls_of_that_reply(conn, toy, llms):
    llm = llms("openai", [step("", ("submit", {"summary": "x", "declared_scope": []}),
                               ("write_file", {"path": "late.txt", "content": "x"}))])
    env = make_env(conn, toy, llm)
    assert env.run().status == "submitted"
    assert not (env.wt.path / "late.txt").exists()


def test_dispute_ends_the_attempt_and_round_trips(conn, toy, llms):
    llm = llms("anthropic", [step("", ("dispute", {"check_id": "chk-r1-basic", "requirement_id": "R-1",
                                                   "argument": "the example contradicts the requirement"}))])
    env = make_env(conn, toy, llm)
    res = env.run()
    assert res.status == "disputed" and res.summary == ""
    assert res.dispute == {"check_id": "chk-r1-basic", "requirement_id": "R-1",
                           "argument": "the example contradicts the requirement"}
    assert env.run() == res and len(llm.requests) == 1


def test_empty_replies_get_two_nudges_then_no_progress(conn, toy, llms):
    llm = llms("openai", [step(""), step("I think I am done."), step("")])
    env = make_env(conn, toy, llm)
    res = env.run()
    assert res.status == "no_progress" and res.turns == 3 and len(llm.requests) == 3
    msgs = llm.requests[2]["messages"]
    assert [m["role"] for m in msgs[-4:]] == ["assistant", "user", "assistant", "user"]
    assert msgs[-1]["content"] == "Use the tools. Call submit when you are done."
    assert msgs[-4]["content"] == "(no reply)" and msgs[-2]["content"] == "I think I am done."


@pytest.mark.parametrize("kind", KINDS)
def test_a_nudge_can_recover(conn, toy, llms, kind):
    llm = llms(kind, [step(""), step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm)
    assert env.run().status == "submitted" and len(llm.requests) == 2


def test_nudge_count_resets_after_a_tool_call(conn, toy, llms):
    llm = llms("openai", [step(""), step(""), step("", ("list_files", {})), step(""), step(""),
                          step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm)
    assert env.run().status == "submitted" and len(llm.requests) == 6


def test_provider_failing_twice_on_a_turn_is_provider_error(conn, toy, llms):
    llm = llms("openai", good_script(), fail_on={1: 500, 2: 500})
    env = make_env(conn, toy, llm)
    res = env.run()
    assert res.status == "provider_error" and res.reason == "provider error (HTTP 500)"
    assert len(llm.requests) == 2 and env.calls() == [] and llm.served == 0
    assert "scripted failure" not in res.reason


def test_one_provider_failure_is_retried_within_the_turn(conn, toy, llms):
    llm = llms("anthropic", good_script(), fail_on={3: 500})
    env = make_env(conn, toy, llm)
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 6 and llm.served == 5
    assert len(env.calls()) == 5


def test_an_exhausted_script_is_a_provider_error(conn, toy, llms):
    llm = llms("openai", [])
    env = make_env(conn, toy, llm)
    assert env.run().status == "provider_error" and len(llm.requests) == 2


def test_turn_limit(conn, toy, llms):
    llm = llms("openai", [step("", ("list_files", {})) for _ in range(5)])
    env = make_env(conn, toy, llm)
    res = env.run(max_turns=2)
    assert res.status == "out_of_turns" and res.reason == "turn limit" and res.turns == 2
    assert len(llm.requests) == 2
    assert res.final_commit == conn.execute("SELECT checkpoint_commit FROM turns WHERE seq=2").fetchone()[0]


def test_tool_result_budget(conn, toy, llms, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_TOOL_RESULT_BYTES", 100)
    llm = llms("openai", [step("", ("read_file", {"path": "pad.txt"})) for _ in range(5)])
    env = make_env(conn, toy, llm)
    (env.wt.path / "pad.txt").write_text("p" * 500)
    res = env.run()
    assert res.status == "out_of_turns" and res.reason == "context budget" and len(llm.requests) == 1


def test_max_tokens_and_purpose_are_passed_through(conn, toy, llms):
    llm = llms("openai", [step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm)
    env.run(max_tokens=777, purpose="implement:retry")
    assert llm.requests[0]["max_tokens"] == 777
    assert env.calls()[0]["purpose"] == "implement:retry"


def test_the_system_and_user_messages_arrive_labelled_and_first(conn, toy, llms):
    llm = llms("openai", [step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = make_env(conn, toy, llm)
    env.run()
    first = llm.requests[0]["messages"]
    assert [m["role"] for m in first] == ["system", "user"]
    assert "never edit" in first[0]["content"].lower() and "Add parse_amount" in first[1]["content"]
    sent = env.transmissions()[0]
    assert sent["decision"] == "sent" and json.loads(sent["artefacts_json"])[0]["repo_class"] == "public"


# ---- Worktree.reset_to ------------------------------------------------------------------------------
def test_worktree_reset_to(toy):
    wt = toy.repo.new_candidate("r1")
    (wt.path / "calc.py").write_text("changed\n")
    c1 = wt.commit_all("one")
    (wt.path / "calc.py").write_text("changed again\n")
    (wt.path / "untracked.txt").write_text("u")
    (wt.path / "tests" / "new_dir").mkdir()
    (wt.path / "tests" / "new_dir" / "f.txt").write_text("u")
    (wt.path / "__pycache__").mkdir()
    (wt.path / "__pycache__" / "x.pyc").write_text("u")
    assert wt.reset_to(c1) == c1 and wt.head() == c1
    assert (wt.path / "calc.py").read_text() == "changed\n"
    assert not (wt.path / "untracked.txt").exists() and not (wt.path / "tests" / "new_dir").exists()
    assert not (wt.path / "__pycache__").exists()
    assert wt.reset_to(toy.base) == toy.base and (wt.path / "calc.py").read_text().startswith("def add")
    with pytest.raises(ValueError):
        wt.reset_to("main")
    with pytest.raises(ValueError):
        wt.reset_to("0" * 40)
    with pytest.raises(ValueError):
        wt.reset_to("--hard")


# ---- TP.6: tool packs (docs/TOOLS.md sections 9 and 11) -----------------------------------------------
# Golden: with no packs the requests are byte-identical to the ones the loop sent before TP.6. The hashes
# below were captured from the code at f59c0b9 (before any TP.6 change) with this exact script: the
# hash of every request body the gateway sent (payload_hash, the exact bytes) and every stored
# request_sha256 (so a stored turn written before TP.6 still resumes).
GOLDEN_SCRIPT = [
    step("Look around.", ("list_files", {"path": "."})),
    step("Read it.", ("read_file", {"path": "calc.py"})),
    step("Write it.", ("write_file", {"path": "calc.py", "content": CORRECT_CALC})),
    step("Done.", ("submit", {"summary": "added parse_amount", "declared_scope": ["calc.py"]})),
]
GOLDEN = {}


def _golden_capture(conn, toy, llms, kind, **toolbox_kw):
    llm = llms(kind, GOLDEN_SCRIPT)
    env = make_env(conn, toy, llm)
    if toolbox_kw:
        from hera.agent.tools import ToolBox
        env.toolbox = ToolBox(env.wt, repo_id="toy", label_store=env.labels, policy=env.policy,
                              allow_unsandboxed=True, **toolbox_kw)
    assert env.run().status == "submitted"
    payloads = [r["payload_hash"] for r in env.transmissions()]
    shas = [r[0] for r in conn.execute("SELECT request_sha256 FROM turns ORDER BY seq")]
    return payloads, shas
GOLDEN["openai"] = (
    ["8fc66bf2f78761c0efb68b3c61e0bebe77626adaf4abb2259430d28a50a74097",
     "39344e7ed006113449177346df664db96deefab6d2f5374a08ceeb424288dd4a",
     "42799937556e8a3f661fe8e99943a5d3e8332226d26e339cbbe15e4ffe998e8d",
     "297410760deb1f80aa12b1f54663d0209fd8c70c222149f35d5b30eef8558695"],
    ["4f55fc324f8175f80b335ef4b666079de9b6d0c4b8a6123a3af58eb23b6ef90e",
     "b5071ac2ea09ac67db24542b1812d17549d04a237c417417df3dfc9fae8ad1e2",
     "0ba890625d3e6a79921d4ca88f9816fb5d4063f74f7dd649f2bfd68138aad1c5",
     "cafd4618d1977eeae1d31f692616d6f82974d47ace35804930bab413ffd6324b"])
GOLDEN["anthropic"] = (
    ["019bd8c92bf37207220e14810746f60bf50447addd3906909a3811224a52b512",
     "91afac367ed3fe073ed6f5860a1e78ab1d0af2ae714790e9a21fed304f381781",
     "c37dd18360e5a101f7f2b3abeb8a2a08e7d401e80f56e746324c18c573706642",
     "48722bb28c31925002b397c9d2f3caa8b3c198542f0334766513d27eef3f603c"],
    ["4f55fc324f8175f80b335ef4b666079de9b6d0c4b8a6123a3af58eb23b6ef90e",
     "4f020ddba84bce38eefe7292527515fd63e8d57b8440fda31a84bb2de67081e2",
     "5c5c9c38b684541bdd731a8ce98aec6b4e70d030b7da1a51576b066a781375ab",
     "cce0d410aa72ab0da3261bfff43e6361e9f2b1fab76fa6abdb364dd25414bf86"])
# the stored tool results of the same run (same for both kinds): their format is unchanged too
GOLDEN_RESULTS = ["d6cbed862ded632aac85e6c2325db65da4e680103bf729abe5d7dfc469d4e197",
                  "49f5208905b43e7c5a5bf621a4a609b194fd9a6d9d96ccbe669029fb9f9d2578",
                  "a4c494a3222257070db9b1e96dab29c89794296e1f4ba5b5f06f242809e49256",
                  "73c040cb828e3112a34f38e3e5bdeed1501a56b39f1b81dd60ad4b39575b6ed9"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("wired", [False, True])
def test_with_no_packs_the_requests_are_byte_identical_to_before(conn, toy, llms, kind, wired):
    import hashlib
    from hera.agent.tools import PackWiring
    kw = {"packs": PackWiring(conn, ())} if wired else {}
    payloads, shas = _golden_capture(conn, toy, llms, kind, **kw)
    assert (payloads, shas) == GOLDEN[kind]
    results = [hashlib.sha256(r[0].encode()).hexdigest()
               for r in conn.execute("SELECT tool_results_json FROM turns ORDER BY seq")]
    assert results == GOLDEN_RESULTS
    # the same segments as before: no toolspec segment, no tools sentence
    for t in conn.execute("SELECT artefacts_json FROM transmissions"):
        ids = [a["id"] for a in json.loads(t[0])]
        assert ids[0] == "hera:system:implementer:v1" and not any("toolspec" in i for i in ids)


# ---- packs offered: a rig around the scripted model ----------------------------------------------------
TP_ECHO = "import sys, json; print(json.dumps(sys.argv[1:]))"
TP_HOST = "pkgindex.example"


def tp_command_pack(name="echo"):
    from hera.toolpacks import pack as P
    return P.from_mapping({"name": name, "kind": "command", "description": "Echo the arguments.",
                           "usage": "Pass words in args; they come back as a JSON list.",
                           "command": {"argv": ["{python}", "-c", TP_ECHO], "max_args": 4, "timeout_s": 30,
                                       "languages": [], "readable_paths": []}})


def tp_http_pack(name="pkgdocs"):
    from hera.toolpacks import pack as P
    return P.from_mapping({"name": name, "kind": "http", "description": "Look up a package.",
                           "usage": "Give 'package', a package name.",
                           "http": {"method": "GET", "url": f"https://{TP_HOST}/api/v1/lookup",
                                    "params": ["package"], "max_param_chars": 50, "timeout_s": 20,
                                    "max_response_kb": 64}})


class TPResponse:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self, n=-1):
        return self._body if n is None or n < 0 else self._body[:n]


class TPNet:
    """The gateway's resolver and connector seams: nothing reaches a network."""
    def __init__(self, body=b'{"doc":"invented reply body 77"}'):
        self.body, self.requests, self.resolves = body, [], []
        net = self

        class Conn:
            def connect(self):
                pass

            def request(self, method, url, body=None, headers=None):
                net.requests.append({"method": method, "url": url})

            def getresponse(self):
                return TPResponse(200, net.body)

            def close(self):
                pass
        self._conn = Conn

    def resolve(self, host, port):
        self.resolves.append(host)
        return ["93.184.216.34"]

    def connect(self, address, port, server_hostname, timeout):
        return self._conn()


def pack_env(conn, toy, llm, tmp_path, packs, *, leave=True, local=False):
    """An Env whose toolbox offers ``packs`` (imported and approved), with fake network seams and a
    no-op scanner (the tool rules need one). ``local``: the model is a loopback, local-tier one."""
    from hera.agent.tools import OfferedPack, PackWiring, ToolBox
    from hera.artifacts.store import LocalArtifactStore
    from hera.privacy.gateway import Destination
    from hera.providers import AnthropicProvider, OpenAICompatProvider
    from hera.toolpacks import runtime as R
    from hera.toolpacks import store as S
    env = make_env(conn, toy, llm)
    env.objs = LocalArtifactStore(tmp_path / "packobjs")
    env.net = TPNet()
    env.gw.resolver, env.gw.connector, env.gw.scanners = env.net.resolve, env.net.connect, (lambda d: [],)
    offered = []
    for p in packs:
        h = S.import_pack(conn, p, store=env.objs)
        S.decide(conn, h, "approved", "human:alex", may_leave_machine=leave if p.http is None else True,
                 store=env.objs)
        if p.http is not None:
            assert R.register(env.gw, p, {}, ()) is None
        offered.append(OfferedPack(h, p))
    if local:
        env.gw.add_destination(Destination("mocklocal", llm.url, dict(env.gw.destinations["mock"].headers),
                                           local=True))
        cls = AnthropicProvider if llm.kind == "anthropic" else OpenAICompatProvider
        env.provider = cls("mocklocal", "local", "mock-model", env.gw, env.ledger)
    env.toolbox = ToolBox(env.wt, repo_id="toy", label_store=env.labels, policy=env.policy,
                          allow_unsandboxed=True, packs=PackWiring(conn, tuple(offered), gateway=env.gw,
                                                                   store=env.objs))
    env.hashes = [o.pack_hash for o in offered]
    return env


def pack_messages(env):
    from hera.agent.prompts import initial_messages
    return initial_messages(task_objective="Add parse_amount to calc.py.",
                            requirements=[("R-1", "parse_amount works")], visible_check_files={},
                            repo_file_list=["calc.py"], label_store=env.labels, policy=env.policy,
                            repo_id="toy", tool_packs=True)


def tool_uses(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM tool_uses ORDER BY id")]


SUBMIT = ("submit", {"summary": "done", "declared_scope": []})


@pytest.mark.parametrize("kind", KINDS)
def test_one_offered_pack_reaches_the_model_labelled_and_runs(conn, toy, llms, tmp_path, kind):
    from hera.agent.prompts import SYSTEM_ARTEFACT_ID_TOOLS, TOOLS_SENTENCE
    from hera.agent.tools import TOOL_SPECS
    llm = llms(kind, [step("Echo.", ("x_echo", {"args": ["alpha-word-31", "beta"]})), step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_command_pack()])
    res = env.run(messages=pack_messages(env))
    assert res.status == "submitted"
    first = llm.requests[0]
    names = [t["name"] if kind == "anthropic" else t["function"]["name"] for t in first["tools"]]
    assert len(names) == 11 and names[-1] == "x_echo" and names[:10] == [t["name"] for t in TOOL_SPECS]
    x = first["tools"][-1] if kind == "anthropic" else first["tools"][-1]["function"]
    assert "Pass words in args; they come back as a JSON list." in x["description"]
    assert "Runs in your workspace with no network; at most 4 extra arguments." in x["description"]
    assert TOOLS_SENTENCE in json.dumps(first)
    # every request carries toolspec:<hash> as a labelled segment, after the messages
    spec_id = "toolspec:" + env.hashes[0]
    for t in env.transmissions():
        arts = json.loads(t["artefacts_json"])
        assert t["decision"] == "sent" and arts[0]["id"] == SYSTEM_ARTEFACT_ID_TOOLS
        assert {"id": spec_id, "repo_class": "public"} in arts
    d = conn.execute("SELECT id FROM tool_pack_decisions").fetchone()[0]
    assert env.labels.get(spec_id).derived_from == (f"tool_pack_decision:{d}",)
    # the call went to the runtime: its output came back to the model and one tool_uses row says so
    assert "alpha-word-31" in json.dumps(llm.requests[1])
    rows = tool_uses(conn)
    assert len(rows) == 1
    r = rows[0]
    assert (r["task_id"], r["attempt_id"], r["turn_seq"], r["call_index"], r["execution"]) == ("toy", "toy-a1", 1, 0, 1)
    assert (r["pack_hash"], r["decision_id"], r["kind"], r["outcome"], r["exit_code"], r["n_args"]) == \
        (env.hashes[0], d, "command", "ok", 0, 2)
    assert r["result_artefact_id"] == "toy-a1:1:0:result"
    assert not any("alpha-word-31" in str(v) or "beta" in str(v) for v in r.values())


@pytest.mark.parametrize("kind", KINDS)
def test_a_pack_approved_with_no_is_blocked_by_the_gateway_for_a_remote_model(conn, toy, llms, tmp_path, kind):
    """The label works, not only the offer: the toolbox is given the pack anyway (as if offer had
    been skipped) and the gateway refuses the very first request; nothing reaches the server."""
    llm = llms(kind, [step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_command_pack()], leave=False)
    res = env.run(messages=pack_messages(env))
    assert res.status == "blocked" and res.reason == "destination not permitted for these labels"
    assert llm.requests == []
    (t,) = env.transmissions()
    assert t["decision"] == "blocked" and t["destination"] == "mock"
    assert {"id": "toolspec:" + env.hashes[0], "repo_class": "sensitive"} in json.loads(t["artefacts_json"])


def test_a_pack_approved_with_no_still_works_with_the_local_model(conn, toy, llms, tmp_path):
    llm = llms("openai", [step("Echo.", ("x_echo", {"args": ["gamma"]})), step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_command_pack()], leave=False, local=True)
    res = env.run(messages=pack_messages(env))
    assert res.status == "submitted" and len(llm.requests) == 2
    assert [u["outcome"] for u in tool_uses(conn)] == ["ok"]


def test_a_decision_changed_since_the_offer_relabels_the_spec_at_the_next_attempt_start(conn, toy, llms, tmp_path):
    from hera.toolpacks import store as S
    llm = llms("openai", [step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_command_pack()])
    S.decide(conn, env.hashes[0], "rejected", "human:alex", note="no longer wanted", store=env.objs)
    res = env.run(messages=pack_messages(env))
    assert res.status == "blocked" and llm.requests == []
    assert env.labels.get("toolspec:" + env.hashes[0]).repo_class is RepoClass.SENSITIVE


def test_an_http_call_writes_one_tool_uses_row_without_argument_or_response_text(conn, toy, llms, tmp_path):
    llm = llms("openai", [step("Look it up.", ("x_pkgdocs", {"package": "invented-pkg-9931"})), step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_http_pack()])
    res = env.run(messages=pack_messages(env))
    assert res.status == "submitted"
    assert len(env.net.requests) == 1 and "invented-pkg-9931" in env.net.requests[0]["url"]
    assert "invented reply body 77" in json.dumps(llm.requests[1])          # the framed reply reached the model
    (r,) = tool_uses(conn)
    assert (r["kind"], r["outcome"], r["exit_code"], r["execution"], r["n_args"]) == ("http", "ok", 200, 1, 1)
    sent = [t for t in env.transmissions() if t["destination"] == "tool:pkgdocs"]
    assert len(sent) == 1 and sent[0]["decision"] == "sent" and r["transmission_seq"] == sent[0]["seq"]
    dump = json.dumps(r)
    assert "invented-pkg-9931" not in dump and "invented reply body" not in dump and TP_HOST not in dump


def test_a_crash_after_an_http_call_before_the_turn_is_saved_gives_execution_2(conn, toy, llms, tmp_path):
    llm = llms("openai", [step("Look it up.", ("x_pkgdocs", {"package": "leftpad"})), step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_http_pack()])
    real = env.toolbox.execute_pack

    def dies_after(call, **kw):
        real(call, **kw)                 # the http call is made and recorded, then the process dies
        raise Crash()
    env.toolbox.execute_pack = dies_after
    messages = pack_messages(env)
    with pytest.raises(Crash):
        env.run(messages=messages)
    t1 = conn.execute("SELECT reply_json, tool_results_json FROM turns WHERE seq=1").fetchone()
    assert t1["reply_json"] and t1["tool_results_json"] is None
    assert [u["execution"] for u in tool_uses(conn)] == [1] and len(env.net.requests) == 1
    env.toolbox.execute_pack = real
    res = env.run(messages=messages)
    assert res.status == "submitted" and len(llm.requests) == 2           # the model was not asked again
    rows = tool_uses(conn)
    assert [(u["turn_seq"], u["call_index"], u["execution"]) for u in rows] == [(1, 0, 1), (1, 0, 2)]
    assert len(env.net.requests) == 2                                     # the repeat is on record, not silent
    sent = [t["seq"] for t in env.transmissions() if t["destination"] == "tool:pkgdocs"]
    assert [u["transmission_seq"] for u in rows] == sent and len(sent) == 2


def test_a_stored_pack_result_keeps_its_label_on_resume(conn, toy, llms, tmp_path):
    llm = llms("openai", [step("Look it up.", ("x_pkgdocs", {"package": "leftpad"})), step("Done.", SUBMIT)])
    env = pack_env(conn, toy, llm, tmp_path, [tp_http_pack()])
    real = env.provider
    env.provider = CrashingProvider(real, 2)
    messages = pack_messages(env)
    with pytest.raises(Crash):
        env.run(messages=messages)
    stored = json.loads(conn.execute("SELECT tool_results_json FROM turns WHERE seq=1").fetchone()[0])
    assert stored[0]["pack"] is True
    env.provider = real
    assert env.run(messages=messages).status == "submitted"
    label = env.labels.get("toy-a1:1:0:result")
    assert label.repo_class is RepoClass.PUBLIC and label.derived_from == ("toy-a1:1:0:result:request",)
    assert len(env.net.requests) == 1 and len(tool_uses(conn)) == 1        # replayed, not run again


def _sensitive_note(env, aid="hera:notes:invented"):
    from hera.privacy.labels import label_bytes
    from hera.privacy.policy import Policy
    from hera.providers.base import Message
    data = b"Invented private note that must not leave the machine."
    label_bytes(env.labels, Policy(repos={"sens": (None, RepoClass.SENSITIVE)}), artefact_id=aid,
                repo_id="sens", data=data)
    return Message("user", aid, data)


HTTP_LATE = [step("Look.", ("list_files", {"path": "."})), step("Read.", ("read_file", {"path": "calc.py"})),
             step("Look it up.", ("x_pkgdocs", {"package": "leftpad"})), step("Done.", SUBMIT)]


@pytest.mark.parametrize("sensitive_early", [True, False])
def test_a_sensitive_segment_early_in_the_history_blocks_a_later_http_call(conn, toy, llms, tmp_path,
                                                                           monkeypatch, sensitive_early):
    """Coordinator requirement: call_http gets the COMPLETE list of messages and calls artefact ids
    of the attempt so far, plus every toolspec and system segment id, never a subset. A sensitive
    message at the very start (the model is local, so it may see it) blocks an http call two turns
    later; without it the same call is sent."""
    from hera.agent import tools as tools_mod
    from hera.toolpacks import runtime as R
    llm = llms("openai", HTTP_LATE)
    env = pack_env(conn, toy, llm, tmp_path, [tp_http_pack()], local=True)
    messages = pack_messages(env)
    if sensitive_early:
        messages = [messages[0], messages[1], _sensitive_note(env)]
    seen = []
    real_call = R.call_http

    def spy(*a, **kw):
        seen.append(kw)
        return real_call(*a, **kw)
    monkeypatch.setattr(R, "call_http", spy)
    res = env.run(messages=messages)
    assert res.status == "submitted" and len(seen) == 1
    kw = seen[0]
    expected = [m.artefact_id for m in messages] + [
        "toy-a1:1:assistant", "toy-a1:1:assistant#calls", "toy-a1:1:0:result",
        "toy-a1:2:assistant", "toy-a1:2:assistant#calls", "toy-a1:2:0:result",
        "toy-a1:3:assistant", "toy-a1:3:assistant#calls"]
    assert kw["history"] == expected
    assert kw["toolspecs"] == [tools_mod.BUILTIN_SPECS_ID, "toolspec:" + env.hashes[0]]
    assert kw["system"] == ["hera:system:implementer:v1:tools"]
    request = env.labels.get("toy-a1:3:0:result:request")
    assert list(request.derived_from) == expected + kw["toolspecs"] + kw["system"]
    (use,) = tool_uses(conn)
    tool_rows = [t for t in env.transmissions() if t["destination"] == "tool:pkgdocs"]
    assert len(tool_rows) == 1 and use["transmission_seq"] == tool_rows[0]["seq"]
    if sensitive_early:
        assert request.repo_class is RepoClass.SENSITIVE
        assert use["outcome"] == "blocked" and env.net.requests == [] and env.net.resolves == []
        assert tool_rows[0]["decision"] == "blocked"
        assert tool_rows[0]["reason"] == "tool destinations take public data only"
        assert "blocked by the privacy gateway; nothing was sent" in json.dumps(llm.requests[3])
    else:
        assert request.repo_class is RepoClass.PUBLIC
        assert use["outcome"] == "ok" and len(env.net.requests) == 1 and tool_rows[0]["decision"] == "sent"
