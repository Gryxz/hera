import pytest

from hera.agent.loop import _complete
from hera.providers.base import ReplyRejected
from hera.types import Usage


class _Stub:
    tier = "default"

    def __init__(self, kind):
        self.kind, self.calls = kind, 0

    def complete(self, *a, **kw):
        self.calls += 1
        raise ReplyRejected("x", 200, kind=self.kind, usage=Usage(100, 100), usage_reported=True,
                            had_reply=True)


@pytest.mark.xfail(strict=True, reason="OPEN BUG LOOP-1: billed ReplyRejected (refusal/content_filter/truncated) is retried and billed twice (agent/loop.py _complete)")
@pytest.mark.parametrize("kind", ["refusal", "content_filter", "truncated"])
def test_billed_rejected_reply_is_not_resent(kind):
    """A reply that arrived and was billed (refusal / filtered / truncated) is deterministic-ish;
    resending it pays twice for the same outcome."""
    p = _Stub(kind)
    with pytest.raises(ReplyRejected):
        _complete(p, [], [], 100, "t", "implement")
    assert p.calls == 1
