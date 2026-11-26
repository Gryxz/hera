"""Session A bug 16: the wizard's [local_model] lines now reach a server you start yourself too (HERA sends
enable_thinking and checks max_context_tokens). A server may still ignore the request, so the written file
and the closing text tell an mlx_lm or llama.cpp user how to start the server with thinking off."""
import tomllib

from hera import setup_wizard

BUDGET = (1.0, 5.0, 20.0)


def test_local_model_comment_says_hera_asks_and_how_to_switch_it_off_yourself():
    text = setup_wizard.render_local("fake-9b", 8080, "mlx_lm", BUDGET)
    block = text.split("[recovery]", 1)[1].split("[providers.default]", 1)[0]
    assert "every request" in block and "max_context_tokens" in block
    assert "only apply when HERA starts" not in block            # no longer true
    assert "--chat-template-args" in block                       # how to switch it off yourself
    cfg = tomllib.loads(text)
    assert cfg["local_model"] == {"max_context_tokens": 12000, "enable_thinking": False}  # values unchanged


def test_thinking_hint_names_the_switch_for_each_dialect():
    assert "--chat-template-args" in setup_wizard.thinking_hint("mlx_lm")
    assert "enable_thinking" in setup_wizard.thinking_hint("mlx_lm")
    assert "--reasoning off" in setup_wizard.thinking_hint("llamacpp")
    assert setup_wizard.thinking_hint("openai_generic") == ""
    assert setup_wizard.thinking_hint("ollama") == ""
