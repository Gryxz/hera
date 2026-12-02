import json

from hera.worker import serve


def _body(**kw):
    d = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    d.update(kw)
    return json.dumps(d).encode()


def _forwarder():
    f = serve.Forwarder.__new__(serve.Forwarder)
    f.settings = serve.ServeSettings(port=9, model="m", model_path="/x")
    f.digests = ()
    f.forwarded = 0
    return f


def test_lone_surrogate_escape_is_refused_not_crash():
    raw = _body().replace(b'"hi"', b'"\\ud800"')
    try:
        serve.chat_subset(raw, model="m", max_tokens=100)
    except serve.Refused:
        pass  # a clean refusal is acceptable; UnicodeEncodeError is the bug


def test_handle_surrogate_returns_400():
    raw = _body().replace(b'"hi"', b'"\\ud800"')
    status, _ = _forwarder().handle(raw)
    assert status == 400



def test_is_number_is_false_for_an_int_too_large_for_a_float():
    assert serve._is_number(10 ** 400) is False
    assert serve._is_number(1) is True
