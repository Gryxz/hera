"""A lone UTF-16 surrogate in a model reply (text or tool arguments) must not crash the loop after
the call was paid for: the reply is stored with U+FFFD in its place and the attempt carries on."""
import json

import pytest

from scripted_llm import Env, ScriptedLLM, step

KINDS = ["openai", "anthropic"]
LONE = "\ud83d"


@pytest.fixture
def llms():
    made = []

    def make(kind="openai", script=()):
        m = ScriptedLLM(kind, script)
        made.append(m)
        return m
    yield make
    for m in made:
        m.close()


def _env(conn, toy, llm):
    return Env(conn, llm, toy.repo.new_candidate("cand1"))


@pytest.mark.parametrize("kind", KINDS)
def test_lone_surrogate_in_arguments_does_not_crash(conn, toy, llms, kind):
    args = ('{"path": "a.txt", "content": "x\\ud83d"}' if kind == "openai"
            else {"path": "a.txt", "content": "x" + LONE})
    llm = llms(kind, [step("", ("write_file", args)),
                      step("", ("submit", {"summary": "x", "declared_scope": ["a.txt"]}))])
    env = _env(conn, toy, llm)
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 2
    rows = conn.execute("SELECT reply_json FROM turns ORDER BY seq").fetchall()
    assert len(rows) == 2 and "�" in json.loads(rows[0]["reply_json"])["tool_calls"][0]["arguments"]["content"]
    # a finished attempt is returned as stored: no new paid call
    assert env.run().status == "submitted" and len(llm.requests) == 2


@pytest.mark.parametrize("kind", KINDS)
def test_lone_surrogate_in_reply_text_does_not_crash(conn, toy, llms, kind):
    llm = llms(kind, [step("hi " + LONE, ("list_files", {})),
                      step("", ("submit", {"summary": "x", "declared_scope": []}))])
    env = _env(conn, toy, llm)
    res = env.run()
    assert res.status == "submitted" and len(llm.requests) == 2
    text = json.loads(conn.execute("SELECT reply_json FROM turns WHERE seq=1").fetchone()["reply_json"])["text"]
    assert text == "hi �"
