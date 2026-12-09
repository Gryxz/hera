"""Local capability probe: parsers on recorded samples, degradation to unknown, determinism, the
protocol, no sockets, and a real probe of this machine. All data below is invented or generic."""
import inspect
import json
import socket
import sys

import pytest

from hera import capability as cap
from hera.capability import CmdResult, LocalCapabilityProvider, RealHost
from hera.interfaces import CapabilityProvider

CPUINFO_X86 = """processor\t: 0
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 183
model name\t: 13th Gen Intel(R) Core(TM) i7-13700K
physical id\t: 0
core id\t\t: 0
flags\t\t: fpu vme sse4_2 avx avx2 avx512f avx512bw fma

processor\t: 1
model name\t: 13th Gen Intel(R) Core(TM) i7-13700K
physical id\t: 0
core id\t\t: 0
flags\t\t: fpu vme sse4_2 avx avx2 avx512f avx512bw fma

processor\t: 2
model name\t: 13th Gen Intel(R) Core(TM) i7-13700K
physical id\t: 0
core id\t\t: 1
flags\t\t: fpu vme sse4_2 avx avx2 avx512f avx512bw fma
"""
CPUINFO_ARM = """processor\t: 0
BogoMIPS\t: 50.00
Features\t: fp asimd evtstrm aes pmull sha1 sha2 crc32
CPU implementer\t: 0x41

processor\t: 1
Features\t: fp asimd evtstrm aes pmull sha1 sha2 crc32
"""
MEMINFO = """MemTotal:       16384000 kB
MemFree:         2000000 kB
MemAvailable:    8192000 kB
Buffers:          100000 kB
"""
OS_RELEASE = 'NAME="Ubuntu"\nPRETTY_NAME="Ubuntu 24.04.1 LTS"\nVERSION_ID="24.04"\n'
NVIDIA = "NVIDIA GeForce RTX 4090, 550.54.14, 24564, 23010\nNVIDIA GeForce RTX 3060, 550.54.14, 12288, [N/A]\n"
ROCM = json.dumps({"card0": {"Card Series": "Radeon RX 7900 XTX", "Card Vendor": "AMD"}})
VULKAN = "Devices:\nGPU0:\n\tdeviceType = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU\n\tdeviceName = X\n"
VULKAN_SOFT = "GPU0:\n\tdeviceType = PHYSICAL_DEVICE_TYPE_CPU\n\tdeviceName = llvmpipe\n"
SP_APPLE = json.dumps({"SPDisplaysDataType": [{
    "_name": "Apple M1 Pro", "spdisplays_mtlgpufamilysupport": "spdisplays_metal3",
    "spdisplays_vendor": "sppci_vendor_Apple", "sppci_cores": "16", "sppci_model": "Apple M1 Pro"}]})
SP_INTEL = json.dumps({"SPDisplaysDataType": [
    {"_name": "Intel UHD Graphics 630", "spdisplays_vendor": "sppci_vendor_Intel",
     "spdisplays_vram_shared": "1536 MB", "sppci_model": "Intel UHD Graphics 630"},
    {"_name": "AMD Radeon Pro 5500M", "spdisplays_vendor": "sppci_vendor_amd", "spdisplays_vram": "8 GB",
     "spdisplays_mtlgpufamilysupport": "spdisplays_metal3", "sppci_model": "AMD Radeon Pro 5500M"}]})
PMSET_BAT = "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t71%; discharging; 3:10 remaining\n"
PMSET_AC = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t100%; charged; 0:00 remaining\n"
VM_STAT = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 100000.\n"
           "Pages inactive: 50000.\nPages speculative: 10000.\n")


class FakeHost(RealHost):
    """Everything the probe touches, from tables. `cmds` maps argv tuple -> stdout or CmdResult."""

    def __init__(self, system="Linux", machine="x86_64", files=None, dirs=None, cmds=None, tools=(),
                 modules=None, avail=8 * 1024 ** 3, cpus=3, load=0.5, release="6.1.0-test", macver="14.4"):
        self._s, self._m, self.files, self.dirs = system, machine, files or {}, dirs or {}
        self.cmds, self.tools, self.modules, self.avail = cmds or {}, set(tools), modules or {}, avail
        self.cpus, self.load, self.rel, self.macver = cpus, load, release, macver
        self.ran: list[tuple] = []

    def system(self): return self._s
    def machine(self): return self._m
    def release(self): return self.rel
    def mac_version(self): return self.macver
    def win_version(self): return "10.0.22631"
    def processor(self): return "Intel64 Family 6 Model 183" if self._s == "Windows" else ""
    def cpu_count(self): return self.cpus
    def loadavg(self): return self.load
    def now(self): return 1000.0
    def read_text(self, path): return self.files.get(path)
    def listdir(self, path): return self.dirs.get(path)
    def exists(self, path): return path in self.files or path in self.dirs
    def which(self, name, system_only=False): return "/x/" + name if (name in self.tools) else None
    def module_version(self, module, dist): return self.modules.get(module, (False, None))
    def available_memory(self): return self.avail

    def run(self, argv, timeout=3.0):
        self.ran.append((tuple(argv), timeout))
        if argv[0] not in self.tools:
            return CmdResult(False, "", "", "not found")
        r = self.cmds.get(tuple(argv))
        if r is None:
            return CmdResult(False, "", "", "exit status 1")
        return r if isinstance(r, CmdResult) else CmdResult(True, r, "")


NV_ARGV = ("nvidia-smi", "--query-gpu=name,driver_version,memory.total,memory.free",
           "--format=csv,noheader,nounits")


def linux_host(**kw):
    files = {"/proc/cpuinfo": CPUINFO_X86, "/proc/meminfo": MEMINFO, "/etc/os-release": OS_RELEASE,
             "/proc/sys/kernel/osrelease": "6.1.0-microsoft-standard-WSL2", "/proc/1/cgroup": "0::/\n"}
    files.update(kw.pop("files", {}))
    return FakeHost(files=files, **kw)


# ---- parsers on recorded output ---------------------------------------------------------------------------
def test_parse_cpuinfo_x86():
    ci = cap.parse_cpuinfo(CPUINFO_X86)
    assert ci["model"] == "13th Gen Intel(R) Core(TM) i7-13700K"
    assert (ci["logical"], ci["physical"]) == (3, 2)
    assert ci["features"] == ("avx2", "avx512")


def test_parse_cpuinfo_arm_has_neon_and_no_model_or_physical():
    ci = cap.parse_cpuinfo(CPUINFO_ARM)
    assert ci["features"] == ("neon",) and ci["model"] is None
    assert ci["logical"] == 2 and ci["physical"] is None


def test_parse_cpuinfo_numeric_model_is_not_a_name():
    assert cap.parse_cpuinfo("processor : 0\nmodel : 183\n")["model"] is None


def test_meminfo_total_and_available_reuse():
    assert cap.parse_meminfo_total(MEMINFO) == 16384000 * 1024
    assert cap.parse_meminfo_total("garbage") is None
    assert cap.parse_meminfo(MEMINFO) == 8192000 * 1024   # the modelhost parser, reused


def test_parse_system_profiler():
    a = cap.parse_system_profiler_displays(SP_APPLE)
    assert a == [{"vendor": "apple", "name": "Apple M1 Pro", "vram_total_bytes": None, "metal": True,
                  "shared": False}]
    i = cap.parse_system_profiler_displays(SP_INTEL)
    assert i[0]["vram_total_bytes"] == 1536 * 1024 ** 2 and i[0]["shared"] and not i[0]["metal"]
    assert i[1]["vendor"] == "amd" and i[1]["vram_total_bytes"] == 8 * 1024 ** 3
    assert cap.parse_system_profiler_displays("not json") is None
    assert cap.parse_system_profiler_displays("{}") is None


def test_parse_nvidia_smi():
    g = cap.parse_nvidia_smi_csv(NVIDIA)
    assert g[0] == {"name": "NVIDIA GeForce RTX 4090", "driver": "550.54.14",
                    "vram_total_bytes": 24564 * 1024 ** 2, "vram_free_bytes": 23010 * 1024 ** 2}
    assert g[1]["vram_free_bytes"] is None
    assert cap.parse_nvidia_smi_csv("NVIDIA-SMI has failed because it couldn't communicate") is None


def test_parse_rocm_and_vulkan_and_pmset_and_versions():
    assert cap.parse_rocm_smi_names(ROCM) == {"card0": "Radeon RX 7900 XTX"}
    assert cap.parse_rocm_smi_names("nope") == {}
    assert cap.parse_vulkaninfo_has_gpu(VULKAN) and not cap.parse_vulkaninfo_has_gpu(VULKAN_SOFT)
    assert cap.parse_pmset(PMSET_BAT) is True and cap.parse_pmset(PMSET_AC) is False
    assert cap.parse_pmset("") is None
    assert cap.parse_version("version: 4567 (abc123)") == "4567"
    assert cap.parse_version("ollama version is 0.5.1") == "0.5.1"
    assert cap.parse_version("nothing here") is None
    assert cap.parse_os_release(OS_RELEASE) == "Ubuntu 24.04.1 LTS"


def test_battery_from_supplies():
    bat = lambda s, **k: {"type": "Battery", "status": s, **k}
    assert cap.battery_from_supplies([{"type": "Mains"}]) is False          # no battery at all
    assert cap.battery_from_supplies([bat("Discharging")]) is True
    assert cap.battery_from_supplies([bat("Full")]) is False
    assert cap.battery_from_supplies([bat("Unknown")]) is None
    assert cap.battery_from_supplies([bat("Discharging", scope="Device")]) is False  # a mouse, not the laptop


# ---- whole probes on fake hosts -----------------------------------------------------------------------------
def test_linux_nvidia_and_amd_fixture_probe():
    h = linux_host(
        tools={"nvidia-smi", "rocm-smi", "vulkaninfo", "ollama", "llama-server"},
        cmds={NV_ARGV: NVIDIA, ("rocm-smi", "--showproductname", "--json"): ROCM,
              ("vulkaninfo", "--summary"): VULKAN, ("ollama", "--version"): "ollama version is 0.5.1",
              ("llama-server", "--version"): CmdResult(True, "", "version: 4567 (abc)\n")},
        dirs={"/sys/class/drm": ["card0", "card0-DP-1", "card1", "version"],
              "/sys/class/power_supply": ["BAT0", "AC"]},
        files={"/sys/class/drm/card0/device/vendor": "0x1002\n",
               "/sys/class/drm/card0/device/mem_info_vram_total": "25769803776\n",
               "/sys/class/drm/card0/device/mem_info_vram_used": "1073741824\n",
               "/sys/class/drm/card1/device/vendor": "0x8086\n",
               "/sys/class/power_supply/BAT0/type": "Battery\n",
               "/sys/class/power_supply/BAT0/status": "Discharging\n",
               "/sys/class/power_supply/AC/type": "Mains\n"},
        modules={"mlx_lm": (True, None)})
    r = LocalCapabilityProvider(h).probe_record()
    assert (r.os, r.os_version, r.arch, r.wsl2, r.container) == ("linux", "Ubuntu 24.04.1 LTS (kernel 6.1.0-test)",
                                                                  "x86_64", True, False)
    assert (r.cpu_model, r.cores_logical, r.cores_physical) == ("13th Gen Intel(R) Core(TM) i7-13700K", 3, 2)
    assert r.ram_total_gb == 15.62 and r.ram_available_gb == 8.0 and r.unified_memory is None
    nv = [g for g in r.gpus if g.vendor == "nvidia"]
    assert [g.name for g in nv] == ["NVIDIA GeForce RTX 4090", "NVIDIA GeForce RTX 3060"]
    assert nv[0].vram_total_gb == 23.99 and nv[0].api == "cuda" and nv[1].vram_free_gb is None
    assert ("vram_free_gb", "reported as N/A by nvidia-smi") in nv[1].unknown
    amd = [g for g in r.gpus if g.vendor == "amd"]
    assert len(amd) == 1 and amd[0].name == "Radeon RX 7900 XTX" and amd[0].vram_total_gb == 24.0
    assert amd[0].vram_free_gb == 23.0 and amd[0].api == "rocm"
    assert [b.name for b in r.backends] == ["cuda", "rocm", "vulkan", "cpu"]
    assert [(x.name, x.via, x.version) for x in r.runtimes] == [
        ("llama.cpp", "llama-server", "4567"), ("mlx_lm", "mlx_lm", None), ("ollama", "ollama", "0.5.1")]
    assert dict(r.unknown)["runtimes.mlx_lm.version"]
    assert r.on_battery is True and r.features == ("avx2", "avx512") and r.cpu_load_1m == 0.5
    assert "unified_memory" in dict(r.unknown) and dict(r.detectors)["nvidia-smi"] == "ok"


def test_macos_apple_silicon_fixture_probe():
    sc = lambda k: ("sysctl", "-n", k)
    h = FakeHost(system="Darwin", machine="arm64", tools={"sysctl", "system_profiler", "pmset"}, cmds={
        sc("machdep.cpu.brand_string"): "Apple M1 Pro\n", sc("hw.physicalcpu"): "8\n", sc("hw.ncpu"): "8\n",
        sc("hw.memsize"): "34359738368\n",
        ("system_profiler", "-json", "SPDisplaysDataType"): SP_APPLE,
        ("pmset", "-g", "batt"): PMSET_AC})
    r = LocalCapabilityProvider(h).probe_record()
    assert (r.os, r.os_version, r.arch, r.unified_memory) == ("macos", "14.4", "arm64", True)
    assert (r.cpu_model, r.cores_physical, r.ram_total_gb, r.features) == ("Apple M1 Pro", 8, 32.0, ("neon",))
    g = r.gpus[0]
    assert (g.vendor, g.name, g.api, g.vram_total_gb) == ("apple", "Apple M1 Pro", "metal", None)
    assert ("vram_total_gb", "unified memory shared with RAM") in g.unknown
    assert [b.name for b in r.backends] == ["metal", "cpu"] and r.on_battery is False
    assert r.wsl2 is False and r.container is None


def test_macos_intel_fixture_probe_and_rosetta_detection():
    sc = lambda k: ("sysctl", "-n", k)
    base = {sc("machdep.cpu.brand_string"): "Intel(R) Core(TM) i9", sc("hw.physicalcpu"): "8",
            sc("hw.ncpu"): "16", sc("hw.memsize"): "17179869184", sc("hw.optional.avx2_0"): "1",
            ("system_profiler", "-json", "SPDisplaysDataType"): SP_INTEL, ("pmset", "-g", "batt"): PMSET_BAT}
    tools = {"sysctl", "system_profiler", "pmset"}
    r = LocalCapabilityProvider(FakeHost(system="Darwin", machine="x86_64", tools=tools, cmds=base)).probe_record()
    assert (r.arch, r.unified_memory, r.features, r.on_battery) == ("x86_64", False, ("avx2",), True)
    assert [(g.vendor, g.vram_total_gb) for g in r.gpus] == [("intel", 1.5), ("amd", 8.0)]
    assert [b.name for b in r.backends] == ["metal", "cpu"]
    # an x86_64 Python under Rosetta on Apple Silicon: the hardware is arm64
    ros = {**base, sc("hw.optional.arm64"): "1"}
    r2 = LocalCapabilityProvider(FakeHost(system="Darwin", machine="x86_64", tools=tools, cmds=ros)).probe_record()
    assert r2.arch == "arm64" and r2.unified_memory is True


def test_native_windows_returns_unknowns_not_a_crash():
    r = LocalCapabilityProvider(FakeHost(system="Windows", machine="AMD64", avail=None, load=None)).probe_record()
    assert r.os == "windows" and r.arch == "x86_64" and r.gpus is None and r.on_battery is None
    assert r.ram_total_gb is None and r.ram_available_gb is None and r.cpu_load_1m is None
    u = dict(r.unknown)
    for k in ("gpus", "on_battery", "ram_total_gb", "ram_available_gb", "features", "cpu_load_1m"):
        assert u[k]
    assert [b.name for b in r.backends] == ["cpu"]
    json.dumps(r.to_dict())


def test_unknown_system_and_empty_host_do_not_crash():
    r = LocalCapabilityProvider(FakeHost(system="", machine="", avail=None, load=None, cpus=None)).probe_record()
    assert r.os is None and r.arch is None and dict(r.unknown)["os"] and dict(r.unknown)["arch"]


# ---- failures degrade to unknown ---------------------------------------------------------------------------
def test_command_failures_timeouts_and_garbage_degrade_to_unknown():
    h = linux_host(tools={"nvidia-smi", "ollama", "vulkaninfo"},
                   cmds={NV_ARGV: CmdResult(False, "", "", "timed out after 5s"),
                         ("ollama", "--version"): CmdResult(False, "", "", "timed out after 5s"),
                         ("vulkaninfo", "--summary"): "garbage"},
                   dirs={"/sys/class/drm": [], "/sys/class/power_supply": []})
    r = LocalCapabilityProvider(h).probe_record()
    assert r.gpus == () and [b.name for b in r.backends] == ["cpu"]
    assert dict(r.detectors)["nvidia-smi"] == "timed out after 5s"
    assert [(x.via, x.version) for x in r.runtimes] == [("ollama", None)]
    assert dict(r.unknown)["runtimes.ollama.version"] == "timed out after 5s"


def test_garbage_files_degrade_to_unknown():
    h = linux_host(files={"/proc/cpuinfo": "???", "/proc/meminfo": "???"}, avail=None)
    r = LocalCapabilityProvider(h).probe_record()
    u = dict(r.unknown)
    assert r.cpu_model is None and r.ram_total_gb is None and r.features is None and r.ram_available_gb is None
    assert u["cpu_model"] and u["ram_total_gb"] and u["features"] and u["ram_available_gb"]
    assert r.cores_logical == 3          # falls back to os.cpu_count()


def test_detector_exception_is_contained():
    class Boom(FakeHost):
        def read_text(self, path):
            raise RuntimeError("boom")
    r = LocalCapabilityProvider(Boom(system="Linux")).probe_record()
    assert dict(r.unknown)["cpu_model"] == "detector raised RuntimeError"


def test_real_run_timeout_missing_tool_and_nonzero():
    h = RealHost()
    r = h.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
    assert not r.ok and r.reason.startswith("timed out")
    assert h.run(["hera-definitely-not-a-tool"]).reason == "not found"
    bad = h.run([sys.executable, "-c", "import sys; sys.stdout.write('x'); sys.exit(3)"])
    assert not bad.ok and bad.reason == "exit status 3"
    ok = h.run([sys.executable, "-c", "print('hi')"])
    assert ok.ok and ok.stdout.strip() == "hi"


def test_real_run_uses_scrubbed_env_and_no_shell(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "secret")
    r = RealHost().run([sys.executable, "-c", "import os; print(sorted(os.environ))"])
    assert "SOME_API_KEY" not in r.stdout and "LC_ALL" in r.stdout
    # an argument that looks like shell syntax is passed literally
    r = RealHost().run([sys.executable, "-c", "import sys; print(sys.argv[1])", "a; echo pwned"])
    assert r.stdout.strip() == "a; echo pwned"


def test_commands_run_with_short_timeouts():
    h = linux_host(tools={"nvidia-smi", "vulkaninfo", "ollama"}, cmds={NV_ARGV: NVIDIA})
    LocalCapabilityProvider(h).probe_record()
    assert h.ran and all(t <= 15 for _, t in h.ran)


# ---- determinism, benchmark, protocol, sockets, real machine ------------------------------------------------
def test_json_is_deterministic_and_sorted():
    mk = lambda: linux_host(tools={"nvidia-smi"}, cmds={NV_ARGV: NVIDIA})
    a = LocalCapabilityProvider(mk()).probe_record().to_json()
    b = LocalCapabilityProvider(mk()).probe_record().to_json()
    assert a == b
    assert json.dumps(json.loads(a), sort_keys=True, indent=2) == a
    assert json.loads(a)["schema_version"] == cap.SCHEMA_VERSION


def test_volatile_fields_are_the_only_differences_between_real_probes():
    p = LocalCapabilityProvider()
    a, b = p.probe(), p.probe()
    for k in ("probed_at", "cpu_load_1m", "ram_available_gb"):
        a.pop(k), b.pop(k)
    for g in (a["gpus"] or []) + (b["gpus"] or []):
        g.pop("vram_free_gb")
    assert a == b


def test_bench_off_by_default_and_bounded():
    r = LocalCapabilityProvider(linux_host()).probe_record()
    assert r.bench is None and "bench" in dict(r.unknown)
    t = [0.0]

    def clock():
        t[0] += 0.4
        return t[0]
    b = cap.run_bench(10, clock)           # a request for 10 s is capped at 1 s
    assert 1.0 <= b.elapsed_s <= 1.6 and b.iterations > 0
    on = LocalCapabilityProvider(linux_host(), bench=True, bench_seconds=0.02).probe_record()
    assert on.bench and on.bench.iterations > 0 and "bench" not in dict(on.unknown)


def test_provider_satisfies_the_protocol():
    p: CapabilityProvider = LocalCapabilityProvider(linux_host())
    sig = inspect.signature(p.probe)
    assert len(sig.parameters) == 0
    out = p.probe()
    assert isinstance(out, dict) and out["os"] == "linux"
    json.dumps(out, sort_keys=True)


def test_no_socket_is_opened_during_a_full_real_probe(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("socket used")
    monkeypatch.setattr(socket, "socket", boom)
    for name in ("create_connection", "getaddrinfo", "gethostbyname", "socketpair"):
        monkeypatch.setattr(socket, name, boom)
    cap.LocalCapabilityProvider(bench=True, bench_seconds=0.02).probe()


def test_cli_table_and_json(capsys):
    assert cap.main([]) == 0
    table = capsys.readouterr().out
    assert "capability probe" in table and "ram" in table and len(table.splitlines()) < 20
    assert cap.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["source"] == "probed"
    assert cap.main(["--json", "--bench"]) == 0
    assert json.loads(capsys.readouterr().out)["bench"]["iterations"] > 0


def test_real_probe_on_this_machine_is_valid():
    r = LocalCapabilityProvider().probe_record()
    d = r.to_dict()
    json.dumps(d, sort_keys=True)
    assert d["schema_version"] == 2 and d["probed_at"] > 1.7e9
    assert d["os"] in ("linux", "macos", "windows") and d["arch"]
    assert d["backends"][-1]["name"] == "cpu"
    assert isinstance(d["unknown"], dict) and isinstance(d["detectors"], dict)
    for k, v in d.items():                 # None only where a reason is recorded
        if v is None and k not in ("bench",):
            assert k in d["unknown"], k
    if d["os"] in ("linux", "macos"):
        assert d["cores_logical"] and d["ram_total_gb"] and d["ram_available_gb"]
