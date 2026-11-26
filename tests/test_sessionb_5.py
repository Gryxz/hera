"""Session B regressions 10 and 27: an external endpoint already holds its model, so a lease must not
count the model's weights against free memory a second time (HERA loads nothing for it)."""
import pytest

from hera.modelhost import HostSettings, HostUnavailable, ModelHost

from test_modelhost import Spawner
from test_runtimes import endpoint, fake_exe, prig  # noqa: F401  (fixtures)

FREE_16GB_MAC = 5_970_083_840          # what a 16 GB Mac reports with mlx_lm.server holding a 9B model


def test_external_lease_with_the_servers_weights_already_resident_is_not_no_room(prig, endpoint):
    port = endpoint()
    r = prig("external", port=port)
    r.host._memory = lambda: FREE_16GB_MAC
    with r.host.lease() as lease:
        assert lease.context_cap == 12000
    assert r.spawner.procs == [] and r.host.status()["state"] == "ready"


def test_external_lease_with_little_free_memory_still_gets_a_bounded_cap(prig, endpoint):
    port = endpoint()
    r = prig("external", port=port)
    r.host._memory = lambda: 1_000_000_000
    with r.host.lease() as lease:
        assert 0 < lease.context_cap < 12000         # the KV cache must still fit in real free memory
    assert r.spawner.procs == []


def test_external_lease_refused_when_even_the_kv_cache_does_not_fit(prig, endpoint):
    port = endpoint()
    r = prig("external", port=port)
    r.host._memory = lambda: 300_000_000
    with pytest.raises(HostUnavailable, match="external server"):
        with r.host.lease():
            pass
    assert r.spawner.procs == [] and r.host.status()["state"] == "no_room"


def test_a_child_hera_starts_still_counts_the_model_against_free_memory(tmp_path):
    s = HostSettings.from_table({"command": ["/bin/false"], "port": 18999})
    h = ModelHost(s, home=tmp_path, memory=lambda: FREE_16GB_MAC, spawn=Spawner())
    assert h._compute_cap() == 0
    with pytest.raises(HostUnavailable, match="not enough free memory to load the model"):
        with h.lease():
            pass
