"""TP.8, docs/TOOLS.md section 8: on a task offered a ``readable_paths`` pack, everything the model
writes (its turns and their calls) and every built-in tool result is ``sensitive`` with the
``toolpack:readable_paths`` marker, even on a public repository, so nothing the pack read can later
leave the machine through the conversation. Without such a pack nothing changes. Invented data only."""
import json

from hera.agent import orchestrator as orch
from hera.agent.loop import attempt_id_for, replay_messages, run_attempt
from hera.agent.orchestrator import load_events
from hera.agent.tools import PRIVATE_PATHS_FINDING, OfferedPack, PackWiring, ToolBox
from hera.privacy.labels import LabelStore
from hera.privacy.policy import Policy
from hera.types import RepoClass, ToolCall
from scripted_llm import step
from test_orchestrator import (BAD, GOOD, cached_baseline, rig, shared_dir, tp_add,  # noqa: F401
                               tp_command)

PRIVATE_NOTE = "orchid-ledger-7731"          # invented content of a "private" readable path
PACK_RESULT = "toy-a1:3:0:result"            # the x_reader call of reader_script: turn 3, call 0


def reader_script(code):
    """One attempt: read a file, run a command, call the pack, then write and submit."""
    return [step("look", ("read_file", {"path": "calc.py"})),
            step("run", ("run_command", {"argv": ["{python}", "-c", "print('ok-31')"]})),
            step("x", ("x_reader", {"args": [PRIVATE_NOTE]})),
            *code]


def turn_labels(conn, task="toy"):
    """artefact id -> label row for every assistant, calls and tool-result artefact of the task."""
    rows = conn.execute("SELECT * FROM labels WHERE artefact_id LIKE ?", (task + "-a%",)).fetchall()
    return {r["artefact_id"]: r for r in rows}


def kinds_of(ids):
    return {("result" if i.endswith(":result") else "calls" if not i.endswith(":assistant") else "assistant")
            for i in ids}


def test_every_turn_calls_and_builtin_result_is_sensitive_with_a_readable_paths_pack(rig, conn, tmp_path, real_sandbox):
    reader = tp_add(conn, tp_command("reader", readable=[shared_dir(tmp_path)]))
    rig.add("local", "openai", reader_script(BAD) + GOOD, local=True)
    out = rig.run(tools=(reader,))
    assert out.status == "PASSED" and out.attempts == 2
    labels = turn_labels(conn)
    assert kinds_of(labels) == {"assistant", "calls", "result"}
    assert any(i.startswith("toy-a2:") for i in labels)                       # the retry too
    for aid, r in labels.items():
        assert r["repo_class"] == "sensitive", aid
        assert json.loads(r["derived_from_json"]) == [PRIVATE_PATHS_FINDING], aid
    # the pack ran once (turn 3 of the first attempt), and its result is among the labels checked above
    assert conn.execute("SELECT COUNT(*) FROM tool_uses").fetchone()[0] == 1
    assert PACK_RESULT in labels


def test_a_later_remote_request_from_that_history_is_blocked_by_the_gateway(rig, conn, tmp_path, real_sandbox):
    reader = tp_add(conn, tp_command("reader", readable=[shared_dir(tmp_path)]))
    default = rig.add("default", "openai", GOOD)
    carry = [step("keep " + PRIVATE_NOTE, ("write_file", {"path": "notes.txt", "content": PRIVATE_NOTE})),
             step("again", ("read_file", {"path": "notes.txt"}))]
    rig.add("local", "openai", reader_script(carry + GOOD), local=True)
    assert rig.run(tools=(reader,)).status == "PASSED"
    r = orch._Run(conn, rig.spec(), rig.providers, rig.policy, None)
    events = load_events(conn, "toy")
    r._settle_tools(events)
    r._settle_arm(events)
    toolbox = r._toolbox(1, 1)                                                # as the orchestrator replays it
    start = r._initial(None, tool_packs=True)
    history = replay_messages(conn, attempt_id_for("toy", 1), toolbox, start)
    # leave out the pack's own turn (its call and result): what is left is the model's text and
    # the built-in results, which carried what the pack read into the candidate and back
    pack_turn = {"toy-a1:3:assistant", PACK_RESULT}
    history = [m for m in history if m.artefact_id not in pack_turn]
    assert any(PRIVATE_NOTE.encode() in m.data for m in history if m.role == "tool")
    # an escalation-like attempt on the remote provider, continuing that conversation
    res = run_attempt(conn, task_id="toy", attempt_seq=9, provider=rig.providers["default"],
                      toolbox=r._toolbox(1), messages=history)
    assert res.status == "blocked"
    assert default.requests == []                                             # nothing left the machine


def test_without_a_readable_paths_pack_turns_and_results_keep_the_repository_class(rig, conn, real_sandbox):
    echo = tp_add(conn, tp_command("reader"))                                  # no readable_paths
    rig.add("default", "openai", reader_script(GOOD))
    assert rig.run(tools=(echo,)).status == "PASSED"
    labels = turn_labels(conn)
    assert kinds_of(labels) == {"assistant", "calls", "result"}
    for aid, r in labels.items():
        assert r["repo_class"] == "public", aid
        if aid != PACK_RESULT:
            assert PRIVATE_PATHS_FINDING not in json.loads(r["derived_from_json"]), aid


def test_without_any_pack_labels_are_unchanged(rig, conn):
    rig.add("default", "openai", [step("look", ("read_file", {"path": "calc.py"})), *GOOD])
    assert rig.run().status == "PASSED"
    labels = turn_labels(conn)
    assert kinds_of(labels) == {"assistant", "calls", "result"}
    for aid, r in labels.items():
        assert r["repo_class"] == "public", aid
        assert PRIVATE_PATHS_FINDING not in json.loads(r["derived_from_json"]), aid


# ---- the toolbox on its own -------------------------------------------------------------------------
def _box(conn, toy, packs=(), **kw):
    wt = toy.repo.candidate("tp8-c1")
    wiring = PackWiring(conn, tuple(packs)) if packs else None
    return ToolBox(wt, repo_id="toy", label_store=LabelStore(conn),
                   policy=Policy(repos={"toy": (None, RepoClass.PUBLIC)}), allow_unsandboxed=True,
                   packs=wiring, **kw)


def test_toolbox_labels_fixed_and_repository_results_sensitive_with_a_readable_paths_pack(conn, toy, tmp_path):
    pack = tp_command("reader", readable=[shared_dir(tmp_path)])
    box = _box(conn, toy, [OfferedPack("0" * 64, pack)])
    assert box.reads_private
    for call, aid in ((ToolCall("1", "read_file", {"path": "calc.py"}), "t:1:0:result"),
                      (ToolCall("2", "write_file", {"path": "n.txt", "content": "x"}), "t:1:1:result"),
                      (ToolCall("3", "no_such_tool", {}), "t:1:2:result")):
        out = box.execute(call, artefact_id=aid)
        assert out.label.repo_class is RepoClass.SENSITIVE and out.label.derived_from == (PRIVATE_PATHS_FINDING,)
        assert box.label_store.get(aid) == out.label
    restored = box.make_output(b"wrote n.txt", "t:1:1:result", True)          # the resume path
    assert restored.label.repo_class is RepoClass.SENSITIVE and restored.builtin is True
    assert box.label_model_text("t:1:assistant", b"thinking").repo_class is RepoClass.SENSITIVE


def test_toolbox_without_readable_paths_labels_as_before(conn, toy):
    for box in (_box(conn, toy), _box(conn, toy, [OfferedPack("1" * 64, tp_command("plain"))])):
        assert not box.reads_private
        fixed = box.execute(ToolCall("1", "no_such_tool", {}), artefact_id="u:1:0:result")
        assert fixed.label.repo_class is RepoClass.PUBLIC and fixed.label.derived_from == ("hera-builtin",)
        repo = box.execute(ToolCall("2", "read_file", {"path": "calc.py"}), artefact_id="u:1:1:result")
        assert repo.label.repo_class is RepoClass.PUBLIC and repo.label.derived_from == ()
        assert box.label_model_text("u:1:assistant", b"x").derived_from == ()


def test_the_flag_can_be_given_without_an_offered_pack(conn, toy):
    box = _box(conn, toy, reads_private=True)
    out = box.execute(ToolCall("1", "read_file", {"path": "calc.py"}), artefact_id="v:1:0:result")
    assert out.label.repo_class is RepoClass.SENSITIVE
    assert box.specs == _box(conn, toy).specs                                  # nothing else changes


def test_a_later_attempt_not_offered_the_pack_is_still_labelled_sensitive(rig, conn, tmp_path, real_sandbox):
    from test_orchestrator import RejectingProvider, offers
    reader = tp_add(conn, tp_command("reader", readable=[shared_dir(tmp_path)]))
    rig.add("local", "openai", BAD + [step("look", ("read_file", {"path": "calc.py"})), *GOOD], local=True)
    # a person rejects the pack during the first attempt: the retry is not offered it
    rig.providers["local"] = RejectingProvider(rig.providers["local"], conn, reader, 2)
    out = rig.run(tools=(reader,))
    assert out.status == "PASSED" and out.attempts == 2
    got = offers(conn)
    assert got["toy-a1"]["reader"][0] == 1 and got["toy-a2"]["reader"] == (0, "not approved")
    second = {a: r for a, r in turn_labels(conn).items() if a.startswith("toy-a2:")}
    assert kinds_of(second) == {"assistant", "calls", "result"}
    for aid, r in second.items():
        assert r["repo_class"] == "sensitive", aid
        assert json.loads(r["derived_from_json"]) == [PRIVATE_PATHS_FINDING], aid
