"""Bug hunt 7: capability.py. Each test fails on the current code."""
import sys
import tracemalloc

from hera import capability as cap
from hera.capability import CmdResult, LocalCapabilityProvider, RealHost


def test_run_output_cap_bounds_memory():
    """A noisy tool must not be buffered whole before MAX_OUTPUT is applied."""
    size = 100 * cap.MAX_OUTPUT
    code = f"import sys\nfor _ in range({size // 1_000_000}): sys.stdout.buffer.write(b'x' * 1000000)"
    tracemalloc.start()
    try:
        r = RealHost().run([sys.executable, "-c", code], timeout=30)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert r.ok and len(r.stdout) == cap.MAX_OUTPUT
    assert peak < 20 * cap.MAX_OUTPUT, f"peak {peak:,} bytes for a {cap.MAX_OUTPUT:,} byte cap"


def test_run_does_not_execute_tool_from_current_directory(tmp_path, monkeypatch):
    """An empty PATH entry must not let a file in the (untrusted) working directory run as `ollama`."""
    fake = tmp_path / "ollama"
    fake.write_text("#!/bin/sh\n: > planted-ran\necho 'ollama version is 9.9.9'\n")
    fake.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "/nonexistent-hera:")          # trailing colon = current directory
    RealHost().run(["ollama", "--version"])
    assert not (tmp_path / "planted-ran").exists()


class _NvidiaSmiTimesOut(RealHost):
    """Linux box with an NVIDIA card visible in sysfs; nvidia-smi hangs."""
    files = {"/sys/class/drm/card0/device/vendor": "0x10de\n"}

    def system(self): return "Linux"
    def machine(self): return "x86_64"
    def release(self): return "6.1.0"
    def cpu_count(self): return 4
    def loadavg(self): return 0.1
    def available_memory(self): return 8 * cap.GIB
    def read_text(self, path): return self.files.get(path)
    def listdir(self, path): return ["card0"] if path == "/sys/class/drm" else []
    def exists(self, path): return False
    def which(self, name, system_only=False): return "/x/nvidia-smi" if name == "nvidia-smi" else None
    def module_version(self, module, dist): return False, None

    def run(self, argv, timeout=3.0):
        return CmdResult(False, "", "", "timed out after 5s" if argv[0] == "nvidia-smi" else "not found")


def test_failed_nvidia_smi_is_not_reported_as_no_gpu():
    rec = LocalCapabilityProvider(_NvidiaSmiTimesOut()).probe_record()
    assert rec.gpus != () or "gpus" in dict(rec.unknown), (
        f"gpus={rec.gpus!r} with no 'unknown' reason; table says: "
        + next(l for l in cap.render_table(rec).splitlines() if "gpus" in l))
