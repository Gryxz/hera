"""Open bugs found in hera.sandbox / hera.workspace (macOS sandbox-exec, limits, cleanup, checkouts)."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from hera import sandbox
from hera.sandbox import Limits, detect_mechanism
from hera.workspace import TaskRepo, _git_env

PY = sys.executable
MECH = detect_mechanism()
needs_seatbelt = pytest.mark.skipif(MECH != "sandbox-exec", reason="needs macOS sandbox-exec")


def _case_insensitive(d: Path) -> bool:
    probe = d / "CaseProbe"
    probe.write_text("x")
    try:
        return (d / "caseprobe").exists()
    finally:
        probe.unlink()


# ---- SANDBOX-1 ----------------------------------------------------------------------------------
@needs_seatbelt
@pytest.mark.xfail(strict=True, reason="OPEN BUG SANDBOX-1: sandbox-exec profile lets candidate code "
                   "read the user's login keychain through securityd (mach-lookup allowed by "
                   "(allow default)), bypassing the ~/Library file-read deny")
def test_sandboxed_code_cannot_enumerate_login_keychain(tmp_path):
    # reads the developer's real login keychain metadata: opt-in only, never in a normal run
    if os.environ.get("HERA_TEST_REAL_KEYCHAIN") != "1":
        pytest.skip("set HERA_TEST_REAL_KEYCHAIN=1 to run (touches the real login keychain)")
    cmd = ["/usr/bin/security", "dump-keychain"]
    try:
        host = subprocess.run(cmd, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("security(1) not usable here")
    if host.returncode != 0 or not host.stdout.strip():
        pytest.skip("no readable login keychain on this machine")
    keychain_db = Path.home() / "Library" / "Keychains"
    # sanity: the file itself is unreadable inside the sandbox
    r_file = sandbox.run([PY, "-c", f"import os; os.listdir({str(keychain_db)!r}); "
                          f"[open(os.path.join({str(keychain_db)!r}, n), 'rb').read(1) "
                          f"for n in os.listdir({str(keychain_db)!r}) if n.endswith('-db')]"],
                         cwd=tmp_path)
    assert r_file.returncode != 0
    r = sandbox.run(cmd, cwd=tmp_path)
    leaked = r.returncode == 0 and len(r.stdout.strip()) > 0
    assert not leaked, "sandboxed process enumerated keychain items"


# ---- SANDBOX-2 ----------------------------------------------------------------------------------
def test_huge_file_limit_does_not_escape_as_subprocess_error(tmp_path):
    from hera.worker.runtime import _check_limits
    lim = _check_limits({"max_file_mb": 2 ** 62})          # a peer-supplied limit the worker accepts
    try:
        sandbox.run([PY, "-c", "pass"], cwd=tmp_path, limits=lim, mechanism=MECH,
                    allow_unsandboxed=True)
    except (ValueError, OSError):
        pass                                                 # the documented caller-mistake errors


# ---- SANDBOX-3 ----------------------------------------------------------------------------------
def test_private_tmp_removed_even_if_child_locks_it(tmp_path):
    code = ("import os\n"
            "t = os.environ['TMPDIR']\n"
            "os.makedirs(os.path.join(t, 'd'))\n"
            "open(os.path.join(t, 'd', 'f'), 'w').write('left behind')\n"
            "os.chmod(os.path.join(t, 'd'), 0)\n"
            "print(t)\n")
    r = sandbox.run([PY, "-c", code], cwd=tmp_path, mechanism=MECH, allow_unsandboxed=True)
    t = r.stdout.decode().strip()
    assert r.returncode == 0 and t, r.stderr
    left = os.path.exists(t)
    if left:                                             # tidy up after demonstrating the leak
        os.chmod(os.path.join(t, "d"), 0o700)
        import shutil
        shutil.rmtree(t, ignore_errors=True)
    assert not left, "sandbox private temp dir was left on disk"


# ---- SANDBOX-4 ----------------------------------------------------------------------------------
def _commit_tree(repo: TaskRepo, entries) -> str:
    """entries: (mode, path, content) -> a commit on top of base, built with plumbing only."""
    bare = str(repo.bare)
    env = {**_git_env(), "GIT_INDEX_FILE": str(repo.root / "probe-index")}

    def g(*a, inp=None):
        return subprocess.run(["git", "--git-dir", bare, *a], env=env, input=inp,
                              capture_output=True, check=True).stdout.decode().strip()
    g("read-tree", repo.base_commit)
    for mode, path, content in entries:
        sha = g("hash-object", "-w", "--stdin", inp=content)
        g("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
    tree = g("write-tree")
    return g("-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", repo.base_commit,
             "-m", "probe")


def test_checkout_never_creates_directories_outside(hera_home, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    if not _case_insensitive(src):
        pytest.skip("needs a case-insensitive filesystem")
    env = _git_env()
    for a in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *a], cwd=src, env=env, check=True)
    (src / "README").write_text("hi\n")
    subprocess.run(["git", "add", "-A"], cwd=src, env=env, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
                   cwd=src, env=env, check=True)
    repo = TaskRepo.create("case-probe", src)
    outside = tmp_path / "outside"
    outside.mkdir()
    commit = _commit_tree(repo, [("120000", "A", str(outside).encode()),
                                 ("100644", "a/b/c/x", b"payload\n")])
    with pytest.raises(ValueError):
        repo.verification_checkout(commit)
    assert list(outside.iterdir()) == [], "directories were created outside the checkout"


# ---- SANDBOX-5 ----------------------------------------------------------------------------------
_READ_PROBE = ("import os, sys\n"
               "for p in sys.argv[1:]:\n"
               "    try:\n"
               "        if os.path.isdir(p):\n"
               "            os.listdir(p)\n"
               "        else:\n"
               "            with open(p, 'rb') as f:\n"
               "                f.read(1)\n"
               "        print('READ', p)\n"                       # never what was read
               "    except OSError as e:\n"
               "        print('DENIED', p, e.errno)\n")


def _unified_log_paths() -> list[str]:
    """Each unified-log folder this user may list outside the sandbox and one file in it this user may
    read (a .tracev3 log where there is one), under both spellings: /var is a link to /private/var."""
    out: list[str] = []
    for root, suffix in (("/private/var/db/diagnostics", ".tracev3"), ("/private/var/db/uuidtext", "")):
        if not os.access(root, os.R_OK | os.X_OK):
            continue
        out.append(root)
        for dirpath, _dirnames, filenames in os.walk(root):
            hits = [os.path.join(dirpath, n) for n in sorted(filenames)
                    if n.endswith(suffix) and os.access(os.path.join(dirpath, n), os.R_OK)]
            if hits:
                out.append(hits[0])
                break
    return out + [p.replace("/private/var/", "/var/", 1) for p in out]


@needs_seatbelt
def test_sandboxed_code_cannot_read_the_unified_log(tmp_path):
    targets = _unified_log_paths()
    if not targets:
        pytest.skip("this user cannot read the unified log outside the sandbox either")
    r = sandbox.run([PY, "-c", _READ_PROBE, *targets], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.decode().splitlines()
    assert len(lines) == len(targets) and all(ln.startswith("DENIED ") for ln in lines), lines


@needs_seatbelt
def test_unified_log_stays_unreadable_under_a_read_only_path_that_holds_it(tmp_path):
    targets = _unified_log_paths()
    if not targets:
        pytest.skip("this user cannot read the unified log outside the sandbox either (not an admin)")
    near = [p for p in ("/etc/localtime",) if os.access(p, os.R_OK)]   # time zone data in /private/var/db
    r = sandbox.run([PY, "-c", _READ_PROBE, *near, *targets], cwd=tmp_path, read_only=["/private/var/db"])
    assert r.returncode == 0, r.stderr
    lines = r.stdout.decode().splitlines()
    assert [ln.split()[0] for ln in lines] == ["READ"] * len(near) + ["DENIED"] * len(targets), lines


def test_unified_log_deny_comes_after_every_read_allow_in_the_profile():
    prof = sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=["/private/var/db"], writable=[], deny_read=[])
    lines = prof.splitlines()
    rule = [i for i, ln in enumerate(lines) if '"/private/var/db/diagnostics"' in ln]
    assert len(rule) == 1 and lines[rule[0]].startswith("(deny file-read-data ")
    assert '(subpath "/private/var/db/uuidtext")' in lines[rule[0]]
    assert not [ln for ln in lines[rule[0] + 1:] if ln.startswith("(allow file-read")]
