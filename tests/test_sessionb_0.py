"""examples/pilot/offline_check.sh: the preflight finds HERA's real Python, and the
throwaway candidate commits work for people whose git config signs every commit."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "pilot" / "offline_check.sh"
LINES = SCRIPT.read_text().splitlines()

pytest.importorskip("pytest")  # the preflight checks that pytest imports in hera's python


def _preflight_only(dest: Path) -> Path:
    """Copy the script up to (not including) the scratch-folder step, then report HPY."""
    cut = next(i for i, ln in enumerate(LINES) if ln.startswith("WORK="))
    body = "\n".join(LINES[:cut]) + '\necho "PREFLIGHT OK HPY=$HPY"\n'
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(body)
    return dest


def test_preflight_finds_python_when_checkout_path_has_a_space(tmp_path):
    root = tmp_path / "my proj"
    vbin = root / ".venv" / "bin"
    vbin.mkdir(parents=True)
    venv = Path(sys.prefix)
    if not (venv / "pyvenv.cfg").exists():
        pytest.skip("needs to run from a virtual environment")
    os.symlink(sys.executable, vbin / "python")
    os.symlink(venv / "lib", root / ".venv" / "lib")
    shutil.copy(venv / "pyvenv.cfg", root / ".venv" / "pyvenv.cfg")
    # The launcher pip writes when the python path contains a space.
    hera = vbin / "hera"
    hera.write_text(f"#!/bin/sh\n'''exec' \"{vbin / 'python'}\" \"$0\" \"$@\"\n' '''\nimport sys\nsys.exit(0)\n")
    hera.chmod(0o755)
    script = _preflight_only(root / "examples" / "pilot" / "offline_check.sh")
    r = subprocess.run(["bash", str(script)], cwd="/", capture_output=True, text=True,
                       env={"HOME": os.environ.get("HOME", "/"), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "/bin/sh -m pip" not in r.stderr
    assert f"HPY={vbin / 'python'}" in r.stdout


def test_candidate_commit_ignores_signing_and_hooks(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    line = next(ln for ln in LINES if re.search(r'git -C "\$WORK/cand-\$name".* commit ', ln)).strip()
    work = tmp_path / "work"
    cand = work / "cand-correct"
    cand.mkdir(parents=True)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    gitcfg = tmp_path / "gitcfg"
    gitcfg.write_text(f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /usr/bin/false\n"
                      f"[core]\n\thooksPath = {hooks}\n")
    env = dict(os.environ, GIT_CONFIG_GLOBAL=str(gitcfg), GIT_CONFIG_NOSYSTEM="1")
    g = ["git", "-C", str(cand), "-c", "user.name=E", "-c", "user.email=e@example.invalid"]
    subprocess.run(["git", "init", "-q", str(cand)], check=True, env=env)
    (cand / "textkit.py").write_text("a = 1\n")
    subprocess.run(g + ["add", "."], check=True, env=env)
    subprocess.run(g + ["-c", "commit.gpgsign=false", "commit", "-qm", "base", "--no-verify"], check=True, env=env)
    (cand / "textkit.py").write_text("a = 2\n")
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + line], capture_output=True, text=True,
                       env=dict(env, WORK=str(work), name="correct"))
    assert r.returncode == 0, r.stderr
