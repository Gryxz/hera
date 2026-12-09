"""Capability and training yield tests using recorded samples and a controlled clock."""
import ast
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from hera import capability
from hera.dacp.eligibility import State
from hera.worker import server
from test_capability import FakeHost
from test_dacp_worker import spec
from test_worker_server import call, certs, config, offer  # noqa: F401


@pytest.mark.parametrize(("text", "expected"), [
    ("\tCPU_Speed_Limit = 100\n", "nominal"),
    ("CPU_Speed_Limit = 80", "fair"),
    ("CPU_Speed_Limit = 70", "serious"),
    ("CPU_Speed_Limit = 49", "critical"),
    ("CPU_Scheduler_Limit = 100", None),
])
def test_parse_pmset_therm_samples(text, expected):
    assert capability.parse_pmset_therm(text) == expected


def test_capability_json_has_the_new_fields_and_schema_2():
    query = ("nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits")
    host = FakeHost(tools=("nvidia-smi",), cmds={query: "N/A\n42\n65\n"})
    record = capability.LocalCapabilityProvider(host).probe()
    assert record["schema_version"] == 2
    assert record["thermal_state"] is None and record["unknown"]["thermal_state"]
    assert record["gpu_temp_c"] == 65 and query in [argv for argv, _ in host.ran]

    host.cmds[query] = "N/A"
    record = capability.LocalCapabilityProvider(host).probe()
    assert record["gpu_temp_c"] is None and record["unknown"]["gpu_temp_c"]


def test_sample_load_uses_only_load_detectors():
    batt = ("pmset", "-g", "batt")
    therm = ("pmset", "-g", "therm")
    host = FakeHost(system="Darwin", tools=("pmset",),
                    cmds={batt: "Now drawing from 'AC Power'", therm: "CPU_Speed_Limit = 81"})
    provider = capability.LocalCapabilityProvider(host)
    assert provider.sample_load() == {"on_battery": False, "thermal_state": "fair", "cpu_load_1m": 0.5,
                                      "cores_logical": 3, "ram_available_gb": 8}
    assert {argv for argv, _ in host.ran} == {batt, therm}
    assert provider.probe()["thermal_state"] == "fair"


def test_monitor_sets_yield_on_battery_and_clears_after_three_minutes(tmp_path):
    from hera.dacp import yieldmon

    state, control = yieldmon.step(lambda: {"on_battery": True}, State(), 0)
    yieldmon.write_control(tmp_path, control)
    assert control == "yield" and (tmp_path / "yield").is_file()
    assert (tmp_path / "monitor").is_file()
    recovered = lambda: {"on_battery": False}
    state, control = yieldmon.step(recovered, state, 1000)
    assert control == "yield"
    state, control = yieldmon.step(recovered, state, 180999)
    assert control == "yield"
    state, control = yieldmon.step(recovered, state, 181000)
    yieldmon.write_control(tmp_path, control)
    assert state == State() and control == ""
    assert sorted(path.name for path in tmp_path.iterdir()) == ["monitor"]


def test_monitor_exception_never_pauses():
    from hera.dacp import yieldmon

    def unavailable():
        raise OSError("fixture unavailable")

    for sampler in (unavailable, lambda: [], lambda: {"on_battery": 1, "cores_logical": 0,
                    "cpu_load_1m": 100, "ram_available_gb": float("nan"), "thermal_state": []}):
        assert yieldmon.step(sampler, State(), 0) == (State(), "")


@pytest.fixture
def worker(tmp_path, certs):
    control = tmp_path / "control"
    cfg = config(tmp_path, certs, train_enabled=True, train_backends=("fake",),
                 models_root=str(tmp_path / "models"), control_dir=str(control))
    (tmp_path / "models" / ("ab" * 32)).mkdir(parents=True)
    worker = server.WorkerServer(cfg)
    try:
        yield worker.service, control
    finally:
        worker.close(wait_job_s=30)


def test_offer_is_busy_while_paused_and_accepted_after(tmp_path, worker):
    from hera.dacp import yieldmon
    from test_worker_server import wait_finished

    svc, control = worker
    request = offer(spec=spec(svc, tmp_path))
    for flag in ("yield", "throttle"):
        yieldmon.write_control(control, flag)
        assert call(svc, request)[0].status == "busy"
    yieldmon.write_control(control, "")
    assert call(svc, request)[0].status == "accepted"
    wait_finished(svc)


def test_train_worker_without_a_live_monitor_refuses_train_offers(tmp_path, worker):
    svc, control = worker
    request = offer(spec=spec(svc, tmp_path))
    assert call(svc, request)[0].status == "busy"
    heartbeat = control / "monitor"
    heartbeat.touch()
    stale = time.time() - 31
    os.utime(heartbeat, (stale, stale))
    assert call(svc, request)[0].status == "busy"
    # Preflight stays available while training is ineligible.
    assert isinstance(svc._plan(spec(svc, tmp_path, entry="preflight")), tuple)


def test_yieldmon_imports_only_capability_and_eligibility():
    from hera.dacp import yieldmon

    tree = ast.parse(Path(yieldmon.__file__).read_text())
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("hera"):
            imports.update(f"{node.module}.{alias.name}" for alias in node.names)
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names if alias.name.startswith("hera"))
    assert imports == {"hera.capability", "hera.dacp.eligibility"}


@pytest.mark.parametrize(("module", "forbidden"), [
    ("hera.dacp.yieldmon", ("hera.worker", "hera.privacy.gateway", "hera.agent",
                           "hera.dacp.coordinator", "urllib.request")),
    ("hera.worker.server", ("hera.capability", "hera.dacp")),
])
def test_process_import_boundaries(module, forbidden):
    script = f"import {module}; import sys; assert not any(n.startswith({forbidden!r}) for n in sys.modules)"
    subprocess.run([sys.executable, "-c", script], check=True)


def test_train_worker_restart_preserves_the_active_monitor_pause(tmp_path, certs):
    from hera.dacp import yieldmon

    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    yieldmon.write_control(control, "yield")
    cfg = config(tmp_path, certs, train_enabled=True, train_backends=("fake",),
                 models_root=str(tmp_path / "models"), control_dir=str(control))
    listener = server.WorkerServer(cfg)
    try:
        assert (control / "yield").exists()
        assert not listener.service.eligible()
    finally:
        listener.close()


def test_monitor_withdraws_heartbeat_while_changing_control(tmp_path, monkeypatch):
    from hera.dacp import yieldmon

    yieldmon.write_control(tmp_path, "throttle")
    calls = []
    unlink = Path.unlink

    def check_unlink(path, *args, **kwargs):
        if path.name == "throttle":
            calls.append(not (tmp_path / "monitor").exists())
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", check_unlink)
    yieldmon.write_control(tmp_path, "yield")
    assert calls == [True]
    assert (tmp_path / "monitor").is_file()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory modes")
def test_train_worker_requires_a_control_directory_only_its_owner_can_write(tmp_path, certs):
    control = tmp_path / "control"
    control.mkdir()
    control.chmod(0o770)
    cfg = config(tmp_path, certs, train_enabled=True, train_backends=("fake",),
                 models_root=str(tmp_path / "models"), control_dir=str(control))
    with pytest.raises(ValueError, match="control_dir"):
        listener = server.WorkerServer(cfg)
        listener.close()
