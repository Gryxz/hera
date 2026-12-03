"""The native GPU probe `hera-gpu` in capability.py (DR-RUST-2 section 5.1, ticket R5).

Three layers:
- the JSON parser and the binary's location, on recorded output;
- whole probes on fake hosts: the native source gives the same record as nvidia-smi for the same
  hardware (only the source's name differs), and any failure falls back to nvidia-smi unchanged;
- the real binary against `hera-nvml-stub`, when built. These skip when the binary is absent, unless
  HERA_REQUIRE_NATIVE=1. Point HERA_GPU_BIN at `rust/target/<profile>/hera-gpu`; the stub is looked for
  beside it (or set HERA_NVML_STUB).

All data below is invented.
"""
import json
import os
import subprocess
import sys

import pytest

from hera import capability as cap
from hera.capability import CmdResult, LocalCapabilityProvider, RealHost
from test_capability import NV_ARGV, NVIDIA, FakeHost, linux_host

MIB = 1024 ** 2
FAKE_BIN = os.path.abspath(os.path.join(os.sep, "opt", "hera", "hera-gpu"))

# What `hera-gpu probe` prints for the hardware the NVIDIA sample of test_capability describes. NVML reports
# bytes: the 4090's total is 123 bytes over a whole MiB, which nvidia-smi prints as 24564.
NATIVE = json.dumps({
    "schema_version": 1, "nvml": "ok", "driver_version": "550.54.14",
    "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 4090", "memory_total_bytes": 24564 * MIB + 123,
              "memory_free_bytes": 23010 * MIB},
             {"index": 1, "name": "NVIDIA GeForce RTX 3060", "memory_total_bytes": 12288 * MIB,
              "memory_free_bytes": None}]})
NOT_INSTALLED = json.dumps({"schema_version": 1, "nvml": "not_installed", "driver_version": None, "gpus": []})
NO_GPU = json.dumps({"schema_version": 1, "nvml": "ok", "driver_version": "550.54.14", "gpus": []})
NVML_ERROR = json.dumps({"schema_version": 1, "nvml": "error", "driver_version": None, "gpus": [],
                         "error": "nvmlInit_v2 failed with NVML status 9"})


class NativeHost(FakeHost):
    """A FakeHost on which `hera-gpu` exists at FAKE_BIN and answers `probe` with `native` (stdout or CmdResult)."""

    def __init__(self, native, **kw):
        super().__init__(**kw)
        self.native = native if isinstance(native, CmdResult) else CmdResult(True, native, "")

    def exists(self, path):
        return path == FAKE_BIN or super().exists(path)

    def run(self, argv, timeout=3.0):
        if argv[0] == FAKE_BIN:
            self.ran.append((tuple(argv), timeout))
            return self.native
        return super().run(argv, timeout)


def native_host(native, **kw):
    """Like test_capability.linux_host, plus `hera-gpu` at FAKE_BIN answering `native`."""
    files = {**linux_host().files, **kw.pop("files", {})}
    return NativeHost(native, files=files, **kw)


@pytest.fixture
def fake_bin(monkeypatch):
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)


def same_apart_from_source(native_rec, smi_rec) -> None:
    """The two records are equal once the source's name is taken out: detector entries of both sources are
    dropped, and "hera-gpu" in the text of reasons and evidence reads "nvidia-smi"."""
    def norm(rec):
        d = rec.to_dict()
        for k in ("hera-gpu", "nvidia-smi"):
            d["detectors"].pop(k, None)
        return json.loads(json.dumps(d).replace("hera-gpu", "nvidia-smi"))
    assert norm(native_rec) == norm(smi_rec)


# ---- the parser and the location ------------------------------------------------------------------------------
def test_parse_two_gpus_matches_the_nvidia_smi_parser():
    status, gpus = cap.parse_hera_gpu_json(NATIVE)
    assert status == "ok"
    assert gpus == cap.parse_nvidia_smi_csv(NVIDIA)


def test_parse_rounds_memory_down_to_whole_mib():
    one = lambda **g: json.loads(json.dumps({"schema_version": 1, "nvml": "ok", "driver_version": "1",
                                             "gpus": [{"name": "X", **g}]}))
    _, gpus = cap.parse_hera_gpu_json(json.dumps(one(memory_total_bytes=2 * MIB - 1, memory_free_bytes=0)))
    assert gpus[0]["vram_total_bytes"] == MIB and gpus[0]["vram_free_bytes"] == 0
    for bad in (-1, "12", True, 1.5, None):
        _, gpus = cap.parse_hera_gpu_json(json.dumps(one(memory_total_bytes=bad)))
        assert gpus[0]["vram_total_bytes"] is None and gpus[0]["vram_free_bytes"] is None


def test_parse_nulls_and_blank_text_are_none():
    text = json.dumps({"schema_version": 1, "nvml": "ok", "driver_version": " ",
                       "gpus": [{"name": None, "memory_total_bytes": None, "memory_free_bytes": None}]})
    assert cap.parse_hera_gpu_json(text) == ("ok", [{"name": None, "driver": None, "vram_total_bytes": None,
                                                     "vram_free_bytes": None}])


def test_parse_states_and_garbage():
    assert cap.parse_hera_gpu_json(NOT_INSTALLED) == ("NVML not installed", None)
    assert cap.parse_hera_gpu_json(NO_GPU) == ("ok", [])
    for text in ("", "not json", "[]", NVML_ERROR, json.dumps({"schema_version": 2, "nvml": "ok", "gpus": []}),
                 json.dumps({"schema_version": 1, "nvml": "ok", "gpus": ["x"]}),
                 json.dumps({"schema_version": 1, "nvml": "ok"})):
        assert cap.parse_hera_gpu_json(text) == ("output not understood", None), text


def test_parse_deeply_nested_output_is_not_understood():
    # Deep enough for json to raise RecursionError, and well under the runner's 1 MB output cap.
    for text in ("[" * 200_000, '{"a":' * 200_000):
        assert cap.parse_hera_gpu_json(text) == ("output not understood", None)


def test_binary_location_is_the_env_or_the_package_never_path(monkeypatch):
    monkeypatch.delenv(cap.GPU_PROBE_ENV, raising=False)
    default = cap.gpu_probe_path()
    pkg = os.path.dirname(os.path.abspath(cap.__file__))
    assert default == os.path.join(pkg, "_native", "hera-gpu.exe" if os.name == "nt" else "hera-gpu")
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)
    assert cap.gpu_probe_path() == FAKE_BIN
    monkeypatch.setenv(cap.GPU_PROBE_ENV, "hera-gpu")          # a bare name is a file here, not a PATH lookup
    assert cap.gpu_probe_path() == os.path.abspath("hera-gpu")


# ---- whole probes on fake hosts --------------------------------------------------------------------------------
def test_native_source_gives_the_nvidia_smi_record(fake_bin):
    h = native_host(NATIVE, tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})
    rec = LocalCapabilityProvider(h).probe_record()
    assert not any(argv == NV_ARGV for argv, _ in h.ran)        # nvidia-smi was not needed
    assert dict(rec.detectors)["hera-gpu"] == "ok" and "nvidia-smi" not in dict(rec.detectors)
    assert [b.evidence for b in rec.backends if b.name == "cuda"] == ["hera-gpu lists an NVIDIA GPU"]
    assert ("vram_free_gb", "reported as N/A by hera-gpu") in rec.gpus[1].unknown
    smi = LocalCapabilityProvider(linux_host(tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})).probe_record()
    fields = lambda r: [(g.vendor, g.name, g.driver, g.vram_total_gb, g.vram_free_gb, g.api,
                         [f for f, _ in g.unknown]) for g in r.gpus]
    assert fields(rec) == fields(smi)
    same_apart_from_source(rec, smi)


@pytest.mark.parametrize("native, status", [
    (CmdResult(False, NVML_ERROR, "", "exit status 3"), "exit status 3"),
    (CmdResult(False, "", "", "timed out after 5s"), "timed out after 5s"),
    (NOT_INSTALLED, "NVML not installed"),
    ("garbage", "output not understood"),
])
def test_any_native_failure_falls_back_to_nvidia_smi_unchanged(fake_bin, native, status):
    h = native_host(native, tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})
    rec = LocalCapabilityProvider(h).probe_record().to_dict()
    smi = LocalCapabilityProvider(linux_host(tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})).probe_record().to_dict()
    assert rec["detectors"].pop("hera-gpu") == status
    assert rec == smi


def test_deeply_nested_native_output_falls_back_to_nvidia_smi_unchanged(fake_bin):
    """Output json cannot follow (RecursionError) is output not understood: nvidia-smi, sysfs and vulkaninfo
    still run, and the record is the nvidia-smi one."""
    mk = lambda cls, *a: cls(*a, tools={"nvidia-smi", "vulkaninfo"}, cmds={NV_ARGV: NVIDIA},
                             dirs={"/sys/class/drm": ["card0"]},
                             files={**linux_host().files, "/sys/class/drm/card0/device/vendor": "0x10de\n"})
    h = mk(NativeHost, "[" * 200_000)
    rec = LocalCapabilityProvider(h).probe_record().to_dict()
    smi = LocalCapabilityProvider(mk(FakeHost)).probe_record().to_dict()
    assert any(argv == NV_ARGV for argv, _ in h.ran)
    assert rec["detectors"].pop("hera-gpu") == "output not understood"
    assert rec == smi and rec["gpus"]


def test_native_name_reported_as_na_is_an_unknown_field(fake_bin):
    native = json.dumps({"schema_version": 1, "nvml": "ok", "driver_version": "550.54.14",
                         "gpus": [{"index": 0, "name": None, "memory_total_bytes": 24564 * MIB,
                                   "memory_free_bytes": 23010 * MIB}]})
    h = native_host(native, tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})
    rec = LocalCapabilityProvider(h).probe_record()
    assert not any(argv == NV_ARGV for argv, _ in h.ran)
    [gpu] = rec.gpus
    assert (gpu.vendor, gpu.name, gpu.driver, gpu.api) == ("nvidia", None, "550.54.14", "cuda")
    assert gpu.unknown == (("name", "reported as N/A by hera-gpu"),)
    assert [b.evidence for b in rec.backends if b.name == "cuda"] == ["hera-gpu lists an NVIDIA GPU"]


def test_absent_binary_leaves_the_record_byte_identical(monkeypatch):
    mk = lambda: linux_host(tools={"nvidia-smi", "vulkaninfo"}, cmds={NV_ARGV: NVIDIA},
                            dirs={"/sys/class/drm": ["card0"]},
                            files={"/sys/class/drm/card0/device/vendor": "0x10de\n"})
    monkeypatch.delenv(cap.GPU_PROBE_ENV, raising=False)
    a = LocalCapabilityProvider(mk()).probe_record().to_json()
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)             # set, but nothing there
    h = mk()
    b = LocalCapabilityProvider(h).probe_record().to_json()
    assert a == b and "hera-gpu" not in b
    assert all(argv[0] != FAKE_BIN for argv, _ in h.ran)


def test_nvml_with_no_gpu_is_final_and_matches_nvidia_smi_finding_none(fake_bin):
    drm = {"dirs": {"/sys/class/drm": ["card0"]}, "files": {"/sys/class/drm/card0/device/vendor": "0x10de\n"}}
    h = native_host(NO_GPU, tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA}, **drm)
    rec = LocalCapabilityProvider(h).probe_record()
    assert not any(argv == NV_ARGV for argv, _ in h.ran)
    smi_none = linux_host(tools={"nvidia-smi"}, cmds={NV_ARGV: CmdResult(False, "", "", "exit status 6")}, **drm)
    smi = LocalCapabilityProvider(smi_none).probe_record()
    assert rec.gpus == smi.gpus is None and [b.name for b in rec.backends] == ["cpu"]
    assert dict(rec.unknown)["gpus"] == "NVIDIA card in sysfs not listed; hera-gpu: ok"
    assert dict(smi.unknown)["gpus"] == "NVIDIA card in sysfs not listed; nvidia-smi: exit status 6"


def test_macos_never_runs_the_native_probe(fake_bin):
    h = native_host(NATIVE, system="Darwin", machine="arm64")
    LocalCapabilityProvider(h).probe_record()
    assert all(argv[0] != FAKE_BIN for argv, _ in h.ran)


# ---- the real binary against hera-nvml-stub --------------------------------------------------------------------
def _require_native(what: str):
    if os.environ.get("HERA_REQUIRE_NATIVE") == "1":
        pytest.fail(f"{what} (HERA_REQUIRE_NATIVE=1)")
    pytest.skip(what)


def _built_binary() -> str:
    exe = cap.gpu_probe_path()
    if not os.path.isfile(exe):
        _require_native(f"hera-gpu not built at {exe}")
    return exe


def _stub_library(exe: str) -> str:
    name = {"win32": "hera_nvml_stub.dll", "darwin": "libhera_nvml_stub.dylib"}.get(sys.platform,
                                                                                     "libhera_nvml_stub.so")
    here = os.path.dirname(exe)
    candidates = [os.environ.get("HERA_NVML_STUB", ""), os.path.join(here, name), os.path.join(here, "deps", name)]
    found = next((p for p in candidates if p and os.path.isfile(p)), None)
    if found is None:
        _require_native(f"hera-nvml-stub not built beside {exe}")
    return found


def _run_stub(script: str) -> CmdResult:
    """`hera-gpu probe --nvml-lib <stub>` with the stub's script chosen through its environment. The real
    command runner scrubs the environment, so the binary is started here and its output replayed."""
    exe = _built_binary()
    env = {**os.environ, "HERA_NVML_STUB_SCRIPT": script}
    p = subprocess.run([exe, "probe", "--nvml-lib", _stub_library(exe)], capture_output=True, text=True,
                       env=env, timeout=30)
    return CmdResult(p.returncode == 0, p.stdout, p.stderr, "" if p.returncode == 0 else f"exit status {p.returncode}")


@pytest.mark.parametrize("script, csv", [
    ("two-gpus", "NVIDIA GeForce RTX 4090, 550.54.14, 24564, 23010\n"
                 "NVIDIA GeForce RTX 3060, 550.54.14, 12288, 11000\n"),
    ("field-not-available", "NVIDIA GeForce RTX 4090, [N/A], 24564, 23010\n"
                            "NVIDIA GeForce RTX 3060, [N/A], [N/A], [N/A]\n"),
])
def test_real_binary_on_the_stub_gives_the_nvidia_smi_record(monkeypatch, script, csv):
    out = _run_stub(script)
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)             # replay its output through a fake host
    h = native_host(out, tools={"nvidia-smi"})
    rec = LocalCapabilityProvider(h).probe_record()
    assert dict(rec.detectors)["hera-gpu"] == "ok"
    smi = LocalCapabilityProvider(linux_host(tools={"nvidia-smi"}, cmds={NV_ARGV: csv})).probe_record()
    same_apart_from_source(rec, smi)


def test_real_binary_on_the_stub_with_zero_gpus(monkeypatch):
    out = _run_stub("zero-gpus")
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)
    rec = LocalCapabilityProvider(native_host(out)).probe_record()
    assert dict(rec.detectors)["hera-gpu"] == "ok" and "nvidia-smi" not in dict(rec.detectors)
    assert "cuda" not in [b.name for b in rec.backends]


def test_real_binary_on_the_stub_with_name_not_available(monkeypatch):
    out = _run_stub("name-not-available")
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)
    rec = LocalCapabilityProvider(native_host(out, tools={"nvidia-smi"})).probe_record()
    assert dict(rec.detectors)["hera-gpu"] == "ok"
    [gpu] = rec.gpus
    assert gpu.name is None and gpu.driver == "550.54.14"
    assert gpu.unknown == (("name", "reported as N/A by hera-gpu"),)


def test_real_binary_init_error_falls_back_to_nvidia_smi(monkeypatch):
    r = _run_stub("init-error")
    monkeypatch.setenv(cap.GPU_PROBE_ENV, FAKE_BIN)
    assert not r.ok and r.reason == "exit status 3"
    assert json.loads(r.stdout)["error"] == "nvmlInit_v2 failed with NVML status 9"
    h = native_host(r, tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})
    rec = LocalCapabilityProvider(h).probe_record().to_dict()
    smi = LocalCapabilityProvider(linux_host(tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})).probe_record().to_dict()
    assert rec["detectors"].pop("hera-gpu") == "exit status 3"
    assert rec == smi


def test_real_binary_through_the_real_host(monkeypatch):
    """The probe as `python -m hera.capability` runs it: the real binary, the real command runner and this
    machine's NVML (or none). Without NVML the record is the one taken without the binary."""
    if RealHost().system() == "Darwin":
        pytest.skip("macOS reads GPUs from system_profiler; the native probe is not used there")
    exe = _built_binary()
    r = RealHost().run([exe, "probe"], 5)
    status, _ = cap.parse_hera_gpu_json(r.stdout) if r.ok else (r.reason, None)
    volatile = ("probed_at", "cpu_load_1m", "ram_available_gb")
    rec = LocalCapabilityProvider().probe()
    assert rec["detectors"].pop("hera-gpu") == status
    if status != "NVML not installed":
        return                                     # a machine with NVML: nothing to compare against here
    monkeypatch.setenv(cap.GPU_PROBE_ENV, os.path.join(os.path.dirname(exe), "no-such-hera-gpu"))
    without = LocalCapabilityProvider().probe()
    for d in (rec, without):
        for k in volatile:
            d.pop(k)
    assert rec == without
