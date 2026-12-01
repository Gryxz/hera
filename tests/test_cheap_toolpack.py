"""Regression tests for bugs found in the tool pack runtime and the inference job spec."""
import pytest

from hera import inference as I
from hera.toolpacks import pack as P
from hera.toolpacks import runtime as R

KEY = "sk-SECRETSECRETSECRET1234567890"


def _http_pack(kb=1):
    return P.ToolPack(name="w", kind="http", description="d", usage="u",
                      http=P.HttpSpec(method="GET", url="https://api.example.com/x", key_env="K",
                                      max_response_kb=kb))


@pytest.mark.parametrize("cut", [4, 12, len(KEY) - 1])
def test_truncated_reply_does_not_leak_a_key_prefix(cut):
    # the gateway cuts the body at max_response_kb; a key echoed across the cut must not leave a prefix
    p = _http_pack()
    body = (b"a" * (1024 - cut) + KEY.encode())[:1024]
    text = R.frame(p, 200, body, True, KEY)
    assert KEY[:cut] not in text
    assert text.endswith(R.REMOVED)


def test_truncated_reply_does_not_leak_a_url_encoded_key_prefix():
    key = "abc/def+ghi=jkl/mnopq"
    q = "abc%2Fdef%2Bghi%3D"
    body = (b"a" * (1024 - len(q)) + q.encode())[:1024]
    text = R.frame(_http_pack(), 200, body, True, key)
    assert "abc%2Fdef" not in text


def test_untruncated_reply_keeps_its_tail():
    # a body that was not cut keeps a tail that merely looks like the start of the key
    text = R.frame(_http_pack(), 200, b"hello sk-SEC", False, KEY)
    assert text.endswith("hello sk-SEC")


def test_whole_key_still_removed_in_truncated_reply():
    body = b"x" + KEY.encode() + b"y" * 2000
    text = R.frame(_http_pack(), 200, body[:1024], True, KEY)
    assert KEY not in text and R.REMOVED in text


def _embed(requires):
    return I.JobSpec(workload="embed", model_ref="provider:x", inputs=("a" * 64,), params={},
                     requires=requires, limits={}, determinism="exact")


@pytest.mark.parametrize("requires", [{"adapter": "\ud800"}, {"adapter": "ok"}])
def test_encode_lone_surrogate_is_bad_spec(requires):
    if requires["adapter"] == "ok":
        I.encode_job_spec(_embed(requires))
        return
    with pytest.raises(I.InferenceRefused) as e:
        I.encode_job_spec(_embed(requires))
    assert e.value.code == "bad_spec"


def test_encode_lone_surrogate_in_key_is_bad_spec():
    spec = I.JobSpec(workload="command", model_ref=None, inputs=("a" * 64,),
                     params={"argv": ["x"], "env": {"\udc80": "v"}}, requires={}, limits={},
                     determinism="exact")
    with pytest.raises(I.InferenceRefused) as e:
        I.encode_job_spec(spec)
    assert e.value.code == "bad_spec"


def test_parse_lone_surrogate_is_bad_spec():
    data = (b'{"determinism":"exact","inputs":["' + b"a" * 64 + b'"],"limits":{},"model_ref":"provider:x",'
            b'"params":{},"requires":{"adapter":"\\ud800"},"v":2,"workload":"embed"}')
    with pytest.raises(I.InferenceRefused) as e:
        I.parse_job_spec(data)
    assert e.value.code == "bad_spec"
