"""Local capability probe: what THIS machine can do, measured and never declared.

Single-machine groundwork for the capability record in the design spec (DHCA.md section 2.1). It
satisfies `interfaces.CapabilityProvider` (`probe() -> dict`). It opens no sockets, makes no network
calls, starts no inference runtime and contains no worker, protocol or scheduling code.

Rules the code follows:
- Every external command runs with a fixed argv (no shell), a short timeout, a scrubbed environment
  and its output size capped. A failure of any kind degrades to "unknown" for the fields it fed.
- A field that could not be determined is None (or absent from a list) and has an entry in `unknown`
  giving the reason. Nothing is guessed. `detectors` says which sources worked and which did not.
- `features` lists features that were seen. Absence of a feature is never asserted.
- Memory is GiB (1024**3 bytes) rounded to two decimals; the DHCA field names `ram_total_gb` etc. are kept.
- Output is deterministic (sorted keys) apart from `probed_at`, `cpu_load_1m`, `ram_available_gb`,
  `vram_free_gb` and `bench`.

Run: python -m hera.capability [--json] [--bench]
"""
from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .modelhost import available_memory_bytes, parse_meminfo as parse_meminfo

SCHEMA_VERSION = 2
GIB = 1024 ** 3
MAX_OUTPUT = 1_000_000
SYSTEM_DIRS = "/usr/sbin:/usr/bin:/sbin:/bin"
SYSTEM_TOOLS = frozenset({"sysctl", "system_profiler", "pmset", "vm_stat"})
BACKEND_ORDER = ("metal", "cuda", "rocm", "vulkan", "cpu")
BENCH_MAX_S = 1.0


# ---- the record ------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Gpu:
    vendor: str | None
    name: str | None
    driver: str | None
    vram_total_gb: float | None
    vram_free_gb: float | None
    api: str | None                      # "metal" | "cuda" | "rocm" | "vulkan" | None
    unknown: tuple[tuple[str, str], ...] = ()   # (field, reason)


@dataclass(frozen=True)
class Backend:
    name: str                            # metal | cuda | rocm | vulkan | cpu
    evidence: str                        # what was seen that makes it plausibly usable


@dataclass(frozen=True)
class Runtime:
    name: str                            # mlx | mlx_lm | vllm | ollama | llama.cpp
    via: str                             # module or executable name that was found
    version: str | None


@dataclass(frozen=True)
class Bench:
    name: str
    iterations: int
    elapsed_s: float
    ops_per_s: float


@dataclass(frozen=True)
class CapabilityRecord:
    schema_version: int
    source: str                          # always "probed" (a benchmark, if run, is in `bench`)
    probed_at: float
    os: str | None
    os_version: str | None
    arch: str | None
    wsl2: bool | None
    container: bool | None
    cpu_model: str | None
    cores_logical: int | None
    cores_physical: int | None
    features: tuple[str, ...] | None
    ram_total_gb: float | None
    ram_available_gb: float | None
    unified_memory: bool | None
    gpus: tuple[Gpu, ...] | None
    backends: tuple[Backend, ...]
    runtimes: tuple[Runtime, ...] | None
    on_battery: bool | None
    cpu_load_1m: float | None
    detectors: tuple[tuple[str, str], ...]       # (source, "ok" | reason it failed)
    bench: Bench | None
    unknown: tuple[tuple[str, str], ...]         # (field, reason)
    thermal_state: str | None = None
    gpu_temp_c: int | None = None

    def to_dict(self) -> dict:
        return _plain(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=2)


PAIR_FIELDS = frozenset({"unknown", "detectors"})


def _plain(obj):
    """Dataclasses to dicts, tuples to lists; the (key, reason) pair fields become dicts."""
    if hasattr(obj, "__dataclass_fields__"):
        out = {}
        for f in obj.__dataclass_fields__:
            val = getattr(obj, f)
            out[f] = {k: v for k, v in val} if f in PAIR_FIELDS else _plain(val)
        return out
    if isinstance(obj, (tuple, list)):
        return [_plain(x) for x in obj]
    return obj


def _gb(n: int | None) -> float | None:
    return None if n is None else round(n / GIB, 2)


def _search_path() -> str:
    """PATH without empty or relative entries: those would find programs in the working directory."""
    return os.pathsep.join(d for d in os.environ.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(d))


def _drain(stream, buf: bytearray, stop: threading.Event) -> None:
    """Read `stream` to the end, keeping only the first MAX_OUTPUT bytes. Owns and closes the stream."""
    with stream:
        try:
            while not stop.is_set():
                chunk = stream.read(65536)
                if not chunk:
                    break
                buf += chunk[:MAX_OUTPUT - len(buf)]
        except OSError:
            pass


# ---- the host: every contact with the machine goes through here (tests replace it) -----------------------
@dataclass(frozen=True)
class CmdResult:
    ok: bool
    stdout: str
    stderr: str
    reason: str = ""


class RealHost:
    def system(self) -> str: return platform.system()
    def machine(self) -> str: return platform.machine()
    def release(self) -> str: return platform.release()
    def mac_version(self) -> str: return platform.mac_ver()[0]
    def win_version(self) -> str: return platform.version()
    def processor(self) -> str: return platform.processor()
    def cpu_count(self) -> int | None: return os.cpu_count()
    def now(self) -> float: return time.time()

    def loadavg(self) -> float | None:
        try:
            return os.getloadavg()[0]
        except (OSError, AttributeError):
            return None

    def read_text(self, path: str) -> str | None:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read(MAX_OUTPUT)
        except OSError:
            return None

    def listdir(self, path: str) -> list[str] | None:
        try:
            return sorted(os.listdir(path))
        except OSError:
            return None

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def which(self, name: str, system_only: bool = False) -> str | None:
        path = SYSTEM_DIRS if system_only else _search_path()
        found = shutil.which(name, path=path) if path else None
        # Windows searches the current directory whatever `path` says; such a result is relative
        return found if found and os.path.isabs(found) else None

    def module_version(self, module: str, dist: str) -> tuple[bool, str | None]:
        """(importable, version) without importing the module."""
        try:
            present = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            present = False
        if not present:
            return False, None
        try:
            return True, importlib.metadata.version(dist)
        except importlib.metadata.PackageNotFoundError:
            return True, None

    def available_memory(self) -> int | None:
        return available_memory_bytes()          # reused from modelhost, not duplicated

    def run(self, argv: list[str], timeout: float = 3.0) -> CmdResult:
        """Fixed argv, no shell, stdin closed, scrubbed environment, hard timeout, capped output."""
        exe = self.which(argv[0], system_only=argv[0] in SYSTEM_TOOLS)
        if exe is None:
            return CmdResult(False, "", "", "not found")
        env = {k: os.environ[k] for k in ("HOME", "SYSTEMROOT") if k in os.environ}
        if "PATH" in os.environ:
            env["PATH"] = _search_path()
        env["LC_ALL"] = "C"
        deadline = time.monotonic() + timeout
        out_buf, err_buf = bytearray(), bytearray()
        stop = threading.Event()
        try:
            p = subprocess.Popen([exe, *argv[1:]], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, bufsize=0, env=env, shell=False)
        except (OSError, ValueError) as e:
            return CmdResult(False, "", "", f"could not run ({type(e).__name__})")
        try:
            readers = [threading.Thread(target=_drain, args=(stream, buf, stop), daemon=True)
                       for stream, buf in ((p.stdout, out_buf), (p.stderr, err_buf))]
            for t in readers:
                t.start()
            p.wait(timeout=timeout)
            for t in readers:
                t.join(max(0.0, deadline - time.monotonic()))
            if any(t.is_alive() for t in readers):      # something else still holds a pipe open
                return CmdResult(False, "", "", f"timed out after {timeout:g}s")
        except subprocess.TimeoutExpired:
            return CmdResult(False, "", "", f"timed out after {timeout:g}s")
        except (OSError, RuntimeError) as e:
            return CmdResult(False, "", "", f"could not run ({type(e).__name__})")
        finally:
            stop.set()
            if p.poll() is None:
                p.kill()
                p.wait()
        out = out_buf.decode("utf-8", "replace")
        err = err_buf.decode("utf-8", "replace")
        if p.returncode != 0:
            return CmdResult(False, out, err, f"exit status {p.returncode}")
        return CmdResult(True, out, err)


# ---- pure parsers (tested on recorded sample output) -----------------------------------------------------
def parse_cpuinfo(text: str) -> dict:
    """/proc/cpuinfo -> {model, logical, physical, features}. Missing parts are None / empty."""
    names: dict[str, str] = {}
    flags: set[str] = set()
    logical = 0
    cores: set[tuple[str, str]] = set()
    phys_id = None
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "processor":
            logical += 1
        elif key in ("model name", "hardware", "model") and val and not val.isdigit():
            # x86 has a numeric "model : 173" line, which is not a name; "model name" wins when present
            names[key] = names.get(key) or val
        elif key in ("flags", "features"):
            flags.update(val.lower().split())
        elif key == "physical id":
            phys_id = val
        elif key == "core id" and phys_id is not None:
            cores.add((phys_id, val))
    model = names.get("model name") or names.get("hardware") or names.get("model")
    return {"model": model, "logical": logical or None, "physical": len(cores) or None,
            "features": features_from_flags(flags)}


def features_from_flags(flags) -> tuple[str, ...]:
    out = set()
    for f in flags:
        f = f.lower()
        if f == "avx2":
            out.add("avx2")
        elif f.startswith("avx512"):
            out.add("avx512")
        elif f in ("asimd", "neon"):
            out.add("neon")
    return tuple(sorted(out))


def parse_meminfo_total(text: str) -> int | None:
    m = re.search(r"^MemTotal:\s+(\d+)\s*kB\s*$", text, re.MULTILINE)
    return int(m.group(1)) * 1024 if m else None


def parse_os_release(text: str) -> str | None:
    m = re.search(r'^PRETTY_NAME=(?:"([^"]*)"|(\S*))\s*$', text, re.MULTILINE)
    return (m.group(1) or m.group(2) or None) if m else None


def parse_pmset(text: str) -> bool | None:
    """`pmset -g batt` -> True when drawing from the battery, False on AC, None when unclear."""
    if "'Battery Power'" in text:
        return True
    if "'AC Power'" in text:
        return False
    return None


def parse_pmset_therm(text: str) -> str | None:
    for line in text.splitlines():
        match = re.fullmatch(r"\s*CPU_Speed_Limit\s*=\s*([0-9]{1,3})\s*", line)
        if match is None:
            continue
        limit = int(match[1])
        if limit == 100:
            return "nominal"
        if limit > 100:
            return None
        if limit >= 80:
            return "fair"
        if limit >= 50:
            return "serious"
        return "critical"
    return None


def battery_from_supplies(supplies: list[dict]) -> bool | None:
    """Each supply: {type, status, scope} from /sys/class/power_supply. No battery at all -> False."""
    batteries = [s for s in supplies if s.get("type") == "Battery" and s.get("scope") != "Device"]
    if not batteries:
        return False
    states = [s.get("status", "") for s in batteries]
    if any(s == "Discharging" for s in states):
        return True
    if any(s in ("Charging", "Full", "Not charging") for s in states):
        return False
    return None


_UNITS = {"MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def _size_bytes(text: str | None) -> int | None:
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(MB|GB|TB)\b", text or "")
    return int(float(m.group(1)) * _UNITS[m.group(2)]) if m else None


def parse_system_profiler_displays(text: str) -> list[dict] | None:
    """`system_profiler -json SPDisplaysDataType` -> list of {vendor, name, vram_total_bytes, metal}.
    None when the text is not the expected JSON."""
    try:
        items = json.loads(text)["SPDisplaysDataType"]
    except (ValueError, KeyError, TypeError):
        return None
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        vendor = str(it.get("spdisplays_vendor", "")).replace("sppci_vendor_", "").strip().lower() or None
        vram = _size_bytes(it.get("spdisplays_vram")) or _size_bytes(it.get("spdisplays_vram_shared"))
        out.append({"vendor": vendor, "name": it.get("sppci_model") or it.get("_name"),
                    "vram_total_bytes": vram, "metal": "spdisplays_mtlgpufamilysupport" in it,
                    "shared": "spdisplays_vram_shared" in it and "spdisplays_vram" not in it})
    return out


def parse_nvidia_smi_csv(text: str) -> list[dict] | None:
    """`nvidia-smi --query-gpu=name,driver_version,memory.total,memory.free --format=csv,noheader,nounits`
    (memory in MiB). None when no line parses."""
    out = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4 or not parts[0]:
            continue
        name = ", ".join(parts[:-3])

        def mib(s: str) -> int | None:
            return int(s) * 1024 ** 2 if s.isdigit() else None
        out.append({"name": name, "driver": parts[-3] if parts[-3] and "N/A" not in parts[-3] else None,
                    "vram_total_bytes": mib(parts[-2]), "vram_free_bytes": mib(parts[-1])})
    return out or None


# ---- the native GPU probe, `hera-gpu` (DR-RUST-2 sections 3.3 and 5.1) ---------------------------------------
GPU_PROBE_ENV = "HERA_GPU_BIN"
_MIB = 1024 ** 2


def gpu_probe_path() -> str:
    """Where `hera-gpu` is looked for: $HERA_GPU_BIN when set, otherwise `<hera package>/_native/hera-gpu`
    (`.exe` on Windows). PATH is never searched. The file may not exist; the caller checks."""
    configured = os.environ.get(GPU_PROBE_ENV)
    if configured:
        return os.path.abspath(configured)
    name = "hera-gpu.exe" if os.name == "nt" else "hera-gpu"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "_native", name)


def _whole_mib(n) -> int | None:
    """Bytes rounded down to whole MiB, as nvidia-smi's `nounits` output reports memory."""
    return n // _MIB * _MIB if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None


def parse_hera_gpu_json(text: str) -> tuple[str, list[dict] | None]:
    """`hera-gpu probe` stdout (schema 1) -> (detector status, GPUs in `parse_nvidia_smi_csv`'s shape).

    The GPU list is None when NVML is not installed or the output is not understood; it may be empty
    when NVML answered and saw no GPU. Fields NVML did not report are None."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):            # RecursionError: nesting deeper than json can follow
        return "output not understood", None
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("gpus"), list):
        return "output not understood", None
    if data.get("nvml") == "not_installed":
        return "NVML not installed", None
    if data.get("nvml") != "ok" or not all(isinstance(g, dict) for g in data["gpus"]):
        return "output not understood", None
    driver = data.get("driver_version")
    out = []
    for g in data["gpus"]:
        name = g.get("name")
        out.append({"name": (name.strip() or None) if isinstance(name, str) else None,
                    "driver": (driver.strip() or None) if isinstance(driver, str) else None,
                    "vram_total_bytes": _whole_mib(g.get("memory_total_bytes")),
                    "vram_free_bytes": _whole_mib(g.get("memory_free_bytes"))})
    return "ok", out


def _nvidia_gpus(h: RealHost, acc: _Acc) -> tuple[str, list[dict] | None]:
    """NVIDIA GPUs from `hera-gpu probe` (NVML) when that binary exists and NVML answers, otherwise from
    nvidia-smi exactly as before. Returns (the source used, its GPUs or None) and records detectors in `acc`.

    An NVML answer with no GPU is final: nvidia-smi reads the same library and would find none either.
    When the binary is absent nothing is recorded for it, so the record is the nvidia-smi one unchanged."""
    exe = gpu_probe_path()
    if h.exists(exe):
        r = h.run([exe, "probe"], 5)
        status, gpus = parse_hera_gpu_json(r.stdout) if r.ok else (r.reason, None)
        acc.det("hera-gpu", status)
        if gpus is not None:
            return "hera-gpu", gpus
    r = h.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total,memory.free",
               "--format=csv,noheader,nounits"], 5)
    acc.det("nvidia-smi", r)
    if not r.ok:
        return "nvidia-smi", None
    parsed = parse_nvidia_smi_csv(r.stdout)
    if parsed is None:
        acc.det("nvidia-smi", "output not understood")
    return "nvidia-smi", parsed


def parse_rocm_smi_names(text: str) -> dict[str, str]:
    """`rocm-smi --showproductname --json` -> {"card0": "Radeon ..."}; {} when unusable."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    names = {}
    for card, info in data.items() if isinstance(data, dict) else []:
        if isinstance(info, dict):
            n = info.get("Card Series") or info.get("Card series") or info.get("Card Model")
            if isinstance(n, str) and n.strip():
                names[card] = n.strip()
    return names


def parse_vulkaninfo_has_gpu(text: str) -> bool:
    """True when `vulkaninfo --summary` lists a device that is not a software (CPU) rasteriser."""
    kinds = re.findall(r"deviceType\s*=\s*(\S+)", text)
    return any("_CPU" not in k and "OTHER" not in k for k in kinds)


_VERSION_RES = (re.compile(r"version:\s*(\S+)"), re.compile(r"version is\s*(\S+)"),
                re.compile(r"(\d+(?:\.\d+)+\S*)"))


def parse_version(text: str) -> str | None:
    for rx in _VERSION_RES:
        m = rx.search(text)
        if m:
            return m.group(1)[:64]
    return None


# ---- the micro-benchmark (off by default) ----------------------------------------------------------------
def run_bench(budget_s: float = 0.5, clock: Callable[[], float] = time.perf_counter) -> Bench:
    """Pure-Python integer loop for about `budget_s` seconds (never more than 1 s)."""
    budget = max(0.01, min(float(budget_s), BENCH_MAX_S))
    chunk, total, x = 20_000, 0, 1
    start = clock()
    while True:
        for _ in range(chunk):
            x = (x * 1103515245 + 12345) & 0xFFFFFFFF
        total += chunk
        elapsed = clock() - start
        if elapsed >= budget:
            break
    return Bench("py-lcg-int", total, round(elapsed, 4), round(total / elapsed, 1) if elapsed > 0 else 0.0)


# ---- the provider -----------------------------------------------------------------------------------------
class _Acc:
    def __init__(self) -> None:
        self.unknown: dict[str, str] = {}
        self.detectors: dict[str, str] = {}

    def miss(self, field_name: str, reason: str) -> None:
        self.unknown.setdefault(field_name, reason)

    def det(self, source: str, res: CmdResult | str) -> None:
        self.detectors[source] = (("ok" if res.ok else res.reason) if isinstance(res, CmdResult) else res)


class LocalCapabilityProvider:
    """Satisfies interfaces.CapabilityProvider: `probe()` returns the record as a plain dict."""

    def __init__(self, host: RealHost | None = None, *, bench: bool = False, bench_seconds: float = 0.5):
        self._host = host or RealHost()
        self._bench = bench
        self._bench_seconds = bench_seconds

    def probe(self) -> dict:
        return self.probe_record().to_dict()

    def _battery(self, system: str, acc: _Acc) -> bool | None:
        h = self._host
        if system == "darwin":
            result = h.run(["pmset", "-g", "batt"], 3)
            acc.det("pmset", result)
            value = parse_pmset(result.stdout) if result.ok else None
            reason = result.reason or "pmset output not understood"
        elif system == "linux":
            names = h.listdir("/sys/class/power_supply")
            acc.det("sysfs-power_supply", "ok" if names is not None else "not readable")
            if names is None:
                acc.miss("on_battery", "/sys/class/power_supply not readable")
                return None
            supplies = []
            for name in names:
                base = f"/sys/class/power_supply/{name}/"
                supplies.append({key: (h.read_text(base + key) or "").strip()
                                 for key in ("type", "status", "scope")})
            value = battery_from_supplies(supplies)
            reason = "battery present but status unclear"
        else:
            value, reason = None, f"no detector for {system or 'this OS'}"
        if value is None:
            acc.miss("on_battery", reason)
        return value

    def _thermal(self, system: str, acc: _Acc) -> str | None:
        if system != "darwin":
            acc.miss("thermal_state", "pmset thermal telemetry is available only on macOS")
            return None
        result = self._host.run(["pmset", "-g", "therm"], 3)
        acc.det("pmset-therm", result)
        value = parse_pmset_therm(result.stdout) if result.ok else None
        if value is None:
            acc.miss("thermal_state", result.reason or "CPU_Speed_Limit not reported")
        return value

    def _gpu_temperature(self, acc: _Acc) -> int | None:
        result = self._host.run(["nvidia-smi", "--query-gpu=temperature.gpu",
                                 "--format=csv,noheader,nounits"], 3)
        acc.det("nvidia-smi-temperature", result)
        temperatures = [int(line) for line in result.stdout.splitlines()
                        if re.fullmatch(r"[0-9]{1,3}", line.strip())] if result.ok else []
        if temperatures:
            return max(temperatures)
        acc.miss("gpu_temp_c", result.reason or "no GPU reported a temperature")
        return None

    def sample_load(self) -> dict:
        """Read only the fields used by the training eligibility policy."""
        h, acc = self._host, _Acc()
        system = (h.system() or "").lower()
        memory = h.available_memory()
        return {"on_battery": self._battery(system, acc), "thermal_state": self._thermal(system, acc),
                "cpu_load_1m": h.loadavg(), "cores_logical": h.cpu_count(),
                "ram_available_gb": None if memory is None else memory / GIB}

    def probe_record(self) -> CapabilityRecord:
        h, acc = self._host, _Acc()
        v: dict = {}

        def section(fields: tuple[str, ...], fn) -> None:
            try:
                fn()
            except Exception as e:                       # a detector bug must not break the probe
                for f in fields:
                    v.pop(f, None)
                    acc.unknown[f] = f"detector raised {type(e).__name__}"
        system = (h.system() or "").lower()
        os_name = {"darwin": "macos", "linux": "linux", "windows": "windows"}.get(system, system or None)
        v["os"] = os_name
        if not os_name:
            acc.miss("os", "platform.system() returned nothing")
        machine = (h.machine() or "").lower()
        mac = os_name == "macos"
        apple_silicon = False

        def sysctl(key: str, optional: bool = False) -> str | None:
            r = h.run(["sysctl", "-n", key], 3)
            if not optional and (r.ok or acc.detectors.get("sysctl") != "ok"):
                acc.det("sysctl", r)
            return r.stdout.strip() if r.ok and r.stdout.strip() else None

        if mac:
            apple_silicon = machine in ("arm64", "aarch64") or sysctl("hw.optional.arm64", True) == "1"
        v["arch"] = ("arm64" if apple_silicon or machine in ("arm64", "aarch64")
                     else "x86_64" if machine in ("x86_64", "amd64") else (machine or None))
        if v["arch"] is None:
            acc.miss("arch", "platform.machine() returned nothing")

        # OS, WSL2, container
        def f_os() -> None:
            if os_name == "macos":
                v["os_version"] = h.mac_version() or None
            elif os_name == "windows":
                v["os_version"] = h.win_version() or None
            elif os_name == "linux":
                pretty = parse_os_release(h.read_text("/etc/os-release") or "")
                rel = h.release()
                v["os_version"] = f"{pretty} (kernel {rel})" if pretty else (rel or None)
            if not v.get("os_version"):
                v["os_version"] = None
                acc.miss("os_version", "not reported by the OS")
            if os_name == "linux":
                osrel = (h.read_text("/proc/sys/kernel/osrelease") or "").lower()
                v["wsl2"] = "microsoft" in osrel if osrel else None
                if osrel == "":
                    acc.miss("wsl2", "/proc/sys/kernel/osrelease not readable")
                cg = h.read_text("/proc/1/cgroup") or ""
                v["container"] = bool(h.exists("/.dockerenv") or h.exists("/run/.containerenv")
                                      or re.search(r"docker|kubepods|containerd|lxc", cg))
            else:
                v["wsl2"] = False if os_name in ("macos", "windows") else None
                v["container"] = None
                acc.miss("container", "container detection only implemented for Linux")
        section(("os_version", "wsl2", "container"), f_os)

        # CPU, RAM
        def f_cpu_ram() -> None:
            v["cpu_model"] = v["cores_logical"] = v["cores_physical"] = v["features"] = None
            v["ram_total_gb"] = None
            if os_name == "linux":
                t = h.read_text("/proc/cpuinfo")
                acc.det("/proc/cpuinfo", "ok" if t else "not readable")
                if t:
                    ci = parse_cpuinfo(t)
                    v["cpu_model"], v["cores_physical"], v["features"] = ci["model"], ci["physical"], ci["features"]
                    v["cores_logical"] = ci["logical"]
                    if not ci["features"] and not re.search(r"^(flags|features)\s*:", t, re.M | re.I):
                        v["features"] = None
                        acc.miss("features", "no flags/Features line in /proc/cpuinfo")
                    if ci["model"] is None:
                        acc.miss("cpu_model", "no model name in /proc/cpuinfo")
                    if ci["physical"] is None:
                        acc.miss("cores_physical", "no physical id/core id in /proc/cpuinfo")
                else:
                    for f in ("cpu_model", "cores_physical", "features"):
                        acc.miss(f, "/proc/cpuinfo not readable")
                mi = h.read_text("/proc/meminfo")
                acc.det("/proc/meminfo", "ok" if mi else "not readable")
                total = parse_meminfo_total(mi) if mi else None
                v["ram_total_gb"] = _gb(total)
                if total is None:
                    acc.miss("ram_total_gb", "MemTotal not found in /proc/meminfo")
            elif os_name == "macos":
                v["cpu_model"] = sysctl("machdep.cpu.brand_string")
                p, lg, mem = sysctl("hw.physicalcpu"), sysctl("hw.ncpu"), sysctl("hw.memsize")
                v["cores_physical"] = int(p) if p and p.isdigit() else None
                v["cores_logical"] = int(lg) if lg and lg.isdigit() else None
                v["ram_total_gb"] = _gb(int(mem)) if mem and mem.isdigit() else None
                feats = set()
                if apple_silicon:
                    feats.add("neon")                     # AdvSIMD is architectural on arm64
                else:
                    if sysctl("hw.optional.avx2_0", True) == "1":
                        feats.add("avx2")
                    if sysctl("hw.optional.avx512f", True) == "1":
                        feats.add("avx512")
                v["features"] = tuple(sorted(feats))
                for f in ("cpu_model", "cores_physical", "cores_logical", "ram_total_gb"):
                    if v[f] is None:
                        acc.miss(f, "sysctl did not report it")
            else:
                proc = h.processor()
                v["cpu_model"] = proc or None
                for f in ("cores_physical", "features", "ram_total_gb"):
                    acc.miss(f, f"no detector for {os_name or 'this OS'}")
                if not proc:
                    acc.miss("cpu_model", f"no detector for {os_name or 'this OS'}")
            if v["cores_logical"] is None:
                n = h.cpu_count()
                v["cores_logical"] = n
                if n is None:
                    acc.miss("cores_logical", "os.cpu_count() returned None")
        section(("cpu_model", "cores_logical", "cores_physical", "features", "ram_total_gb"), f_cpu_ram)

        def f_avail() -> None:
            a = h.available_memory()
            v["ram_available_gb"] = _gb(a)
            if a is None:
                acc.miss("ram_available_gb", f"not available on {os_name or 'this OS'} or probe failed")
        section(("ram_available_gb",), f_avail)

        v["unified_memory"] = None
        if mac:
            v["unified_memory"] = bool(apple_silicon)
        else:
            acc.miss("unified_memory", "only determined on macOS (Apple Silicon = true, Intel = false)")

        # GPUs and backends
        gpus: list[Gpu] | None = None
        evidence: dict[str, str] = {}

        def f_gpu() -> None:
            nonlocal gpus
            found: list[Gpu] = []
            ran = False
            if mac:
                r = h.run(["system_profiler", "-json", "SPDisplaysDataType"], 15)
                acc.det("system_profiler", r)
                if r.ok:
                    parsed = parse_system_profiler_displays(r.stdout)
                    if parsed is None:
                        acc.det("system_profiler", "output not understood")
                    else:
                        ran = True
                        for d in parsed:
                            unk = []
                            unified = apple_silicon and d["vendor"] == "apple"
                            total = None if unified else d["vram_total_bytes"]
                            if total is None:
                                unk.append(("vram_total_gb", "unified memory shared with RAM" if unified
                                            else "not reported by system_profiler"))
                            unk.append(("vram_free_gb", "not reported by system_profiler"))
                            unk.append(("driver", "not reported by system_profiler"))
                            found.append(Gpu(d["vendor"], d["name"], None, _gb(total), None,
                                             "metal" if d["metal"] else None, tuple(sorted(unk))))
                            if d["metal"]:
                                evidence.setdefault("metal", "system_profiler reports Metal support")
            else:
                source, parsed = _nvidia_gpus(h, acc)
                if parsed:
                    ran = True
                    for d in parsed:
                        unk = tuple(sorted((f, f"reported as N/A by {source}") for f, k in
                                           (("name", "name"), ("vram_total_gb", "vram_total_bytes"),
                                            ("vram_free_gb", "vram_free_bytes"), ("driver", "driver"))
                                           if d[k] is None))
                        found.append(Gpu("nvidia", d["name"], d["driver"], _gb(d["vram_total_bytes"]),
                                         _gb(d["vram_free_bytes"]), "cuda", unk))
                    evidence["cuda"] = f"{source} lists an NVIDIA GPU"
                # AMD through sysfs (no command needed); names from rocm-smi when present
                cards = h.listdir("/sys/class/drm")
                acc.det("sysfs-drm", "ok" if cards is not None else "/sys/class/drm not readable")
                if cards is not None:
                    ran = True
                    rocm_tool = h.which("rocm-smi") is not None
                    rocm_dir = h.exists("/opt/rocm")
                    names: dict[str, str] = {}
                    vendors = {c: (h.read_text(f"/sys/class/drm/{c}/device/vendor") or "").strip()
                               for c in cards if re.fullmatch(r"card\d+", c)}
                    amd = [c for c, vendor in vendors.items() if vendor == "0x1002"]
                    if amd and rocm_tool:
                        rr = h.run(["rocm-smi", "--showproductname", "--json"], 5)
                        acc.det("rocm-smi", rr)
                        names = parse_rocm_smi_names(rr.stdout) if rr.ok else {}
                    for c in amd:
                        def num(fname: str) -> int | None:
                            t = (h.read_text(f"/sys/class/drm/{c}/device/{fname}") or "").strip()
                            return int(t) if t.isdigit() else None
                        total, used = num("mem_info_vram_total"), num("mem_info_vram_used")
                        free = total - used if total is not None and used is not None else None
                        pn = (h.read_text(f"/sys/class/drm/{c}/device/product_name") or "").strip()
                        name = names.get(c) or pn or None
                        api = "rocm" if (rocm_tool or rocm_dir) else None
                        unk = [("driver", "not probed for AMD")]
                        for f, val in (("name", name), ("vram_total_gb", total), ("vram_free_gb", free),
                                       ("api", api)):
                            if val is None:
                                unk.append((f, "not found in sysfs/rocm-smi" if f != "api"
                                            else "no ROCm tooling found"))
                        found.append(Gpu("amd", name, None, _gb(total), _gb(free), api, tuple(sorted(unk))))
                        if api:
                            evidence["rocm"] = "AMD GPU in sysfs and ROCm tooling present"
                    # only AMD is read from sysfs: other cards nobody identified are not "no GPU"
                    smi = f"{source}: {acc.detectors[source]}"
                    if "cuda" not in evidence and "0x10de" in vendors.values():
                        acc.miss("gpus", f"NVIDIA card in sysfs not listed; {smi}")
                    if not found and len(vendors) > len(amd):
                        ran = False
                        acc.miss("gpus", f"non-AMD card in sysfs not identified; {smi}")
                vk = h.run(["vulkaninfo", "--summary"], 5)
                acc.det("vulkaninfo", vk)
                if vk.ok and parse_vulkaninfo_has_gpu(vk.stdout):
                    evidence["vulkan"] = "vulkaninfo lists a non-software device"
            gpus = found if ran else None
        section(("gpus",), f_gpu)
        v["gpus"] = tuple(gpus) if gpus is not None else None
        if gpus is None:
            acc.miss("gpus", f"no GPU detector could run on {os_name or 'this OS'}")
        backends = [Backend(n, evidence[n]) for n in BACKEND_ORDER if n in evidence]
        backends.append(Backend("cpu", "always available"))
        v["backends"] = tuple(backends)

        # inference runtimes (presence and version only; nothing is started)
        def f_runtimes() -> None:
            found: list[Runtime] = []
            for name, module, dist in (("mlx", "mlx", "mlx"), ("mlx_lm", "mlx_lm", "mlx-lm"),
                                       ("vllm", "vllm", "vllm")):
                present, ver = h.module_version(module, dist)
                if present:
                    found.append(Runtime(name, module, ver))
                    if ver is None:
                        acc.miss(f"runtimes.{module}.version", "package metadata not found")
            # mlx_lm.server is what the supervisor launches from PATH, so PATH presence counts even when
            # mlx_lm is not importable here. Found with which only: running it could start a server.
            if h.which("mlx_lm.server") is None:
                acc.det("mlx_lm.server", "not on PATH")
            else:
                acc.det("mlx_lm.server", "on PATH (not run)")
                ver = next((x.version for x in found if x.via == "mlx_lm"), None)
                found.append(Runtime("mlx_lm", "mlx_lm.server", ver))
                if ver is None:
                    acc.miss("runtimes.mlx_lm.server.version", "not run; finding it on PATH does not start it")
            for name, exe in (("llama.cpp", "llama-server"), ("llama.cpp", "llama-cli"),
                              ("ollama", "ollama")):
                if h.which(exe) is None:
                    acc.det(exe, "not on PATH")
                    continue
                r = h.run([exe, "--version"], 5)
                acc.det(exe, r)
                ver = parse_version(r.stdout + "\n" + r.stderr) if r.ok else None
                found.append(Runtime(name, exe, ver))
                if ver is None:
                    acc.miss(f"runtimes.{exe}.version", r.reason or "version not parseable")
            v["runtimes"] = tuple(sorted(found, key=lambda x: (x.name, x.via)))
        section(("runtimes",), f_runtimes)
        v.setdefault("runtimes", None)

        section(("on_battery",), lambda: v.update(on_battery=self._battery(system, acc)))
        section(("thermal_state",), lambda: v.update(thermal_state=self._thermal(system, acc)))
        section(("gpu_temp_c",), lambda: v.update(gpu_temp_c=self._gpu_temperature(acc)))

        load = h.loadavg()
        v["cpu_load_1m"] = None if load is None else round(load, 2)
        if load is None:
            acc.miss("cpu_load_1m", "load average not available on this OS")

        bench = None
        if self._bench:
            try:
                bench = run_bench(self._bench_seconds)
            except Exception as e:
                acc.miss("bench", f"benchmark raised {type(e).__name__}")
        else:
            acc.miss("bench", "not requested (off by default; use --bench)")

        for f in ("os_version", "wsl2", "container", "cpu_model", "cores_logical", "cores_physical",
                  "features", "ram_total_gb", "ram_available_gb", "on_battery", "thermal_state", "gpu_temp_c"):
            v.setdefault(f, None)
            if v[f] is None:
                acc.miss(f, "not determined")
        return CapabilityRecord(
            schema_version=SCHEMA_VERSION, source="probed", probed_at=h.now(),
            os=v["os"], os_version=v["os_version"], arch=v["arch"], wsl2=v["wsl2"], container=v["container"],
            cpu_model=v["cpu_model"], cores_logical=v["cores_logical"], cores_physical=v["cores_physical"],
            features=v["features"], ram_total_gb=v["ram_total_gb"], ram_available_gb=v["ram_available_gb"],
            unified_memory=v["unified_memory"], gpus=v["gpus"], backends=v["backends"],
            runtimes=v["runtimes"], on_battery=v["on_battery"], cpu_load_1m=v["cpu_load_1m"],
            thermal_state=v["thermal_state"], gpu_temp_c=v["gpu_temp_c"],
            detectors=tuple(sorted(acc.detectors.items())), bench=bench,
            unknown=tuple(sorted(acc.unknown.items())))


# ---- command line: python -m hera.capability [--json] [--bench] ----------------------------------------------
def render_table(rec: CapabilityRecord) -> str:
    d, unk = rec.to_dict(), dict(rec.unknown)

    def show(key: str, text: str | None = None) -> str:
        val = d[key]
        return f"unknown ({unk.get(key, 'not determined')})" if val is None else (text if text is not None else str(val))
    gpus = "unknown (%s)" % unk.get("gpus") if rec.gpus is None else (
        "none detected" if not rec.gpus else "; ".join(
            f"{g.vendor or '?'} {g.name or '?'}" + (f" {g.vram_total_gb} GiB" if g.vram_total_gb else "")
            for g in rec.gpus))
    rows = [
        ("os", f"{show('os')} {rec.os_version or ''}".strip() + (" (WSL2)" if rec.wsl2 else "")),
        ("arch", show("arch")),
        ("cpu", f"{show('cpu_model')}, {show('cores_physical')}p/{show('cores_logical')}l cores"),
        ("features", show("features", ", ".join(rec.features or ()) or "none seen")),
        ("ram", f"{show('ram_total_gb')} GiB total, {show('ram_available_gb')} available"),
        ("unified mem", show("unified_memory")),
        ("gpus", gpus),
        ("backends", ", ".join(b.name for b in rec.backends)),
        ("runtimes", "unknown" if rec.runtimes is None else (", ".join(
            f"{r.via} {r.version or '?'}" for r in rec.runtimes) or "none found")),
        ("on battery", show("on_battery")),
    ]
    if rec.bench:
        rows.append(("bench", f"{rec.bench.ops_per_s:,.0f} ops/s ({rec.bench.elapsed_s}s)"))
    width = max(len(k) for k, _ in rows)
    head = f"capability probe (schema {rec.schema_version}, local, probed)"
    return "\n".join([head] + [f"  {k:<{width}}  {val}" for k, val in rows]
                     + [f"  {len(rec.unknown)} unknown field(s); use --json for reasons"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hera.capability",
                                 description="Probe this machine (local only, no network).")
    ap.add_argument("--json", action="store_true", help="print the full record as JSON")
    ap.add_argument("--bench", action="store_true", help="also run the ~0.5 s pure-Python CPU benchmark")
    args = ap.parse_args(argv)
    rec = LocalCapabilityProvider(bench=args.bench).probe_record()
    print(rec.to_json() if args.json else render_table(rec))
    return 0


if __name__ == "__main__":
    sys.exit(main())
