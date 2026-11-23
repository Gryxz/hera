"""Request bodies the three default adapters build for a fixed set of conversations and options.
Used twice: once against the code from before dialects existed (to write
tests/fixtures/provider_shapes/request_golden.json) and by tests/test_dialects.py (to prove the
default dialects still put exactly those bytes on the wire). Uses only the adapters' long-standing
interface, so it runs unchanged against both."""
from hera.providers import AnthropicProvider, GrokProvider, Message, OpenAICompatProvider
from hera.types import ToolCall

SPECS = [{"name": "read_file", "description": "Read a file.",
          "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
         {"name": "list_files", "parameters": {"type": "object", "properties": {}}}]


def conversation() -> list:
    calls = (ToolCall("call_1", "read_file", {"path": "calc.py"}), ToolCall("call_2", "list_files", {}))
    return [Message("system", "s", "Rules: be careful. é".encode()), Message("user", "u", b"go"),
            Message("assistant", "a", b"Looking.", tool_calls=calls),
            Message("tool", "t1", b"def add(): ...", tool_call_id="call_1"),
            Message("tool", "t2", b"calc.py", tool_call_id="call_2")]


OPTION_SETS = {
    "none": {},
    "sampling": {"temperature": 0.2, "top_p": 0.9, "stop": ["END"]},
    "tool_choice": {"tool_choice": "auto"},
    "completion_tokens": {"max_completion_tokens": 77},
    "local_template": {"chat_template_kwargs": {"enable_thinking": False}, "reasoning_effort": "low"},
    "unknown_ignored": {"frobnicate": 1},
}


def build_all(env) -> dict:
    """name -> request body text, for every adapter x option set x (tools or not)."""
    from hera.providers.base import BaseProvider
    out = {}
    makers = {"openai": lambda: env.openai(),
              "openai_store_false": lambda: env.openai(send_store_false=True),
              "anthropic": lambda: env.anthropic(),
              "grok": lambda: GrokProvider("prov", "cheap", "model-g", env.gw, env.ledger)}
    for pname, make in makers.items():
        p = make()
        tools = p.render_tools(SPECS)
        for oname, opts in OPTION_SETS.items():
            for with_tools in (False, True):
                msgs = conversation()
                body = p._build(msgs, 321, tools if with_tools else (), dict(opts))
                out[f"{pname}|{oname}|{'tools' if with_tools else 'plain'}"] = body.decode("utf-8")
    return out
