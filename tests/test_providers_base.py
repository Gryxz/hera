"""TP.6: BaseProvider.complete's extra segments (docs/TOOLS.md section 9). The tool text of an offered
pack reaches the body through ``tools``, so it travels as a labelled ``toolspec:<hash>`` segment and
every string of it must be in the body, or nothing is sent. Invented data; a 127.0.0.1 scripted model."""
from __future__ import annotations

import json

import pytest

from hera.agent.tools import spec_bytes
from hera.config import Budget
from hera.ledger import Ledger
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, label_builtin
from hera.providers import AnthropicProvider, OpenAICompatProvider
from hera.providers.base import Message, ProviderError, spec_strings
from hera.types import Label, RepoClass
from scripted_llm import KEY, PRICES, ScriptedLLM, step

KINDS = ["openai", "anthropic"]
SPEC = {"name": "x_echo", "description": "Echo the arguments.\n\nPass words in \"args\".\n\n(Runs in your "
                                         "workspace with no network; at most 4 extra arguments.)",
        "parameters": {"type": "object", "properties": {
            "args": {"type": "array", "items": {"type": "string"}, "maxItems": 4}}}}
SPEC_ID = "toolspec:" + "ab" * 32
MISSING = "request body does not match inspected segments"


class Rig:
    def __init__(self, conn, kind, script=None):
        self.conn, self.kind = conn, kind
        self.llm = ScriptedLLM(kind, script or [step("ok")])
        self.labels = LabelStore(conn)
        headers = {"content-type": "application/json",
                   ("x-api-key" if kind == "anthropic" else "Authorization"):
                       (KEY if kind == "anthropic" else "Bearer " + KEY)}
        self.gw = Gateway(conn, self.labels, GrantStore(conn), {"mock": Destination("mock", self.llm.url, headers)},
                          timeout=10)
        self.ledger = Ledger(conn, Budget(), PRICES)
        cls = AnthropicProvider if kind == "anthropic" else OpenAICompatProvider
        self.provider = cls("mock", "default", "mock-model", self.gw, self.ledger)
        self.messages = []
        for role, aid, text in (("system", "hera:sys:test", b"You are a test."), ("user", "hera:user:test", b"Hi.")):
            label_builtin(self.labels, artefact_id=aid, data=text)
            self.messages.append(Message(role, aid, text))

    def spec_segment(self, spec=SPEC, aid=SPEC_ID, cls=RepoClass.PUBLIC):
        from hera.privacy.labels import content_hash
        data = spec_bytes(spec)
        self.labels.put(Label(aid, cls, content_hash(data), (), ("tool_pack_decision:1",)))
        return Segment(aid, data)

    def complete(self, specs, **kw):
        return self.provider.complete(self.messages, max_tokens=64, task_id="t",
                                      tools=self.provider.render_tools(specs), **kw)

    def transmissions(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM transmissions ORDER BY seq")]

    def close(self):
        self.llm.close()


@pytest.fixture
def rig(conn):
    made = []

    def make(kind="openai", script=None):
        r = Rig(conn, kind, script)
        made.append(r)
        return r
    yield make
    for r in made:
        r.close()


def test_spec_strings_are_every_string_but_the_top_level_keys():
    got = spec_strings(spec_bytes(SPEC))
    assert "x_echo" in got and SPEC["description"] in got
    assert {"type", "object", "properties", "args", "array", "items", "string", "maxItems"} <= set(got)
    assert "parameters" not in got and "name" not in got and "description" not in got
    assert spec_strings(spec_bytes([SPEC, {**SPEC, "name": "x_two"}])).count("x_echo") == 1
    for bad in (b"not json", b"[1]", b'{"description": "no name"}', b"\xff"):
        with pytest.raises(ValueError):
            spec_strings(bad)


@pytest.mark.parametrize("kind", KINDS)
def test_a_toolspec_segment_goes_to_the_gateway_after_the_messages(rig, kind):
    r = rig(kind)
    seg = r.spec_segment()
    r.complete([SPEC], extra_segments=[seg])
    (t,) = r.transmissions()
    arts = json.loads(t["artefacts_json"])
    assert t["decision"] == "sent"
    assert [a["id"] for a in arts] == ["hera:sys:test", "hera:user:test", SPEC_ID]
    assert arts[-1]["repo_class"] == "public"
    assert "Pass words in" in json.dumps(r.llm.requests[0])


@pytest.mark.parametrize("kind", KINDS)
def test_a_spec_missing_from_the_body_is_refused_before_anything_is_sent(rig, kind):
    r = rig(kind)
    seg = r.spec_segment()
    with pytest.raises(ProviderError, match=MISSING):
        r.complete([], extra_segments=[seg])                       # the segment, but no such tool
    altered = {**SPEC, "description": SPEC["description"].replace("Echo", "Repeat")}
    with pytest.raises(ProviderError, match=MISSING):
        r.complete([altered], extra_segments=[seg])                # one string of the spec differs
    other = {**SPEC, "parameters": {"type": "object", "properties": {"words": {"type": "string"}}}}
    with pytest.raises(ProviderError, match=MISSING):
        r.complete([other], extra_segments=[seg])                  # a parameter name is missing
    with pytest.raises(ProviderError, match=MISSING):
        r.complete([SPEC], extra_segments=[Segment(SPEC_ID, b"not a spec")])
    assert r.llm.requests == [] and r.transmissions() == []
    assert r.conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0


@pytest.mark.parametrize("kind", KINDS)
def test_a_body_that_drops_a_spec_string_is_refused(rig, kind):
    """An adapter whose body loses part of the tool text after rendering is caught, as for messages."""
    r = rig(kind)
    seg = r.spec_segment()
    real = r.provider._build

    def lossy(messages, max_tokens, tools, options):
        return real(messages, max_tokens, tools, options).replace(b"maxItems", b"maxLength")
    r.provider._build = lossy
    with pytest.raises(ProviderError, match=MISSING):
        r.complete([SPEC], extra_segments=[seg])
    assert r.llm.requests == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_sensitive_toolspec_is_blocked_for_a_remote_destination(rig, kind):
    r = rig(kind)
    seg = r.spec_segment(cls=RepoClass.SENSITIVE)
    from hera.providers.base import ProviderBlocked
    with pytest.raises(ProviderBlocked) as e:
        r.complete([SPEC], extra_segments=[seg])
    assert e.value.reason == "destination not permitted for these labels" and r.llm.requests == []


@pytest.mark.parametrize("kind", KINDS)
def test_no_extra_segments_gives_the_same_body_and_segments(rig, kind):
    a, b = rig(kind, [step("ok")]), rig(kind, [step("ok")])
    a.complete([SPEC])
    b.complete([SPEC], extra_segments=())
    ta, tb = a.transmissions()[0], b.transmissions()[1]
    assert a.llm.requests == b.llm.requests
    assert ta["payload_hash"] == tb["payload_hash"] and ta["artefacts_json"] == tb["artefacts_json"]
