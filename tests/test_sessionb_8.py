"""Bug 29: the mlx_lm.server executable on PATH counts as MLX being installed, the same way the
supervisor (which launches argv[0] = "mlx_lm.server" from PATH) and the doctor see it."""
from hera.capability import LocalCapabilityProvider
from hera.runtimes import ModelSpec, select_ports
from test_capability import PMSET_AC, SP_APPLE, FakeHost


def apple(tools=(), modules=None):
    sc = lambda k: ("sysctl", "-n", k)
    return FakeHost(system="Darwin", machine="arm64", tools={"sysctl", "system_profiler", "pmset", *tools},
                    modules=modules, cmds={
                        sc("machdep.cpu.brand_string"): "Apple M1 Pro\n", sc("hw.physicalcpu"): "8\n",
                        sc("hw.ncpu"): "8\n", sc("hw.memsize"): "34359738368\n",
                        ("system_profiler", "-json", "SPDisplaysDataType"): SP_APPLE,
                        ("pmset", "-g", "batt"): PMSET_AC})


def test_mlx_lm_server_on_path_without_module_is_a_runtime_and_is_never_run():
    h = apple(tools={"mlx_lm.server"})
    r = LocalCapabilityProvider(h).probe_record()
    assert [(x.name, x.via, x.version) for x in r.runtimes] == [("mlx_lm", "mlx_lm.server", None)]
    assert dict(r.unknown)["runtimes.mlx_lm.server.version"]
    assert not [argv for argv, _ in h.ran if argv[0] == "mlx_lm.server"]     # finding it must not start it


def test_mlx_lm_server_takes_the_module_version_when_both_are_present():
    r = LocalCapabilityProvider(apple(tools={"mlx_lm.server"}, modules={"mlx_lm": (True, "0.32.2")})).probe_record()
    assert ("mlx_lm", "mlx_lm.server", "0.32.2") in [(x.name, x.via, x.version) for x in r.runtimes]
    assert "runtimes.mlx_lm.server.version" not in dict(r.unknown)


def test_auto_picks_mlx_when_only_the_executable_is_on_path():
    r = LocalCapabilityProvider(apple(tools={"mlx_lm.server"})).probe_record()
    sel = select_ports(r, ModelSpec("m", "auto", True))
    assert sel.pick == "mlx"
    assert sel.verdict("mlx").status != "incompatible"


def test_no_executable_and_no_module_is_still_not_installed():
    r = LocalCapabilityProvider(apple()).probe_record()
    assert r.runtimes == ()
    assert select_ports(r, ModelSpec("m", "auto", True)).pick is None
