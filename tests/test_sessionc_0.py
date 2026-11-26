"""examples/pilot/offline_check.sh prints its scratch folder even when a step fails."""
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "pilot" / "offline_check.sh"


def test_scratch_folder_printed_on_failure(tmp_path):
    lines = SCRIPT.read_text().splitlines()
    trap = next(ln for ln in lines if ln.startswith("trap ") and "scratch folder" in ln)
    assert not any(ln.startswith('echo "scratch folder') for ln in lines)  # printed once, by the trap
    work = tmp_path / "w"
    r = subprocess.run(["bash", "-c", f"set -euo pipefail\nWORK={work}\n{trap}\nfalse\necho unreachable"],
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert "unreachable" not in r.stdout
    assert f"scratch folder (safe to delete): {work}" in r.stdout
