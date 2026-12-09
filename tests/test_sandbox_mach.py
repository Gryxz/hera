"""SANDBOX-1: the macOS Seatbelt profile denies mach-lookup except a short allow-list.

``(allow default)`` used to leave every mach service reachable, so sandboxed code could ask securityd to
read the login keychain for it. The profile now denies mach-lookup and allows only ``_MACH_ALLOW``; no
name from ``_MACH_NEVER`` (securityd, trustd, the pasteboard, tccd, cfprefsd, ...) can be put in it.

The profile checks are pure and run on every platform. The live checks need macOS sandbox-exec and never
touch the keychain: they ask the sandbox policy (``sandbox_check``, with reporting off) and launchd
(``bootstrap_look_up``, which only hands back a port; no message is sent to the service). The opt-in
real-keychain test is ``tests/test_open_sandbox.py::test_sandboxed_code_cannot_enumerate_login_keychain``.
"""
import json
import re
import sys

import pytest

from hera import sandbox
from hera.sandbox import detect_mechanism, run

PY = sys.executable
needs_seatbelt = pytest.mark.skipif(detect_mechanism() != "sandbox-exec", reason="needs macOS sandbox-exec")

# The only names the SANDBOX-1 recipe lets into _MACH_ALLOW: its starting list, plus those its step 4
# allows when the system log shows a sandbox test needs one (docs/dev-notes/CODEX-FIX-RECIPES.md).
VETTED = {
    "com.apple.logd", "com.apple.system.logger", "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.notification_center", "com.apple.bsd.dirhelper", "com.apple.diagnosticd",
    "com.apple.CoreServices.coreservicesd", "com.apple.coreservices.launchservicesd", "com.apple.lsd.mapdb",
    "com.apple.FSEvents", "com.apple.SystemConfiguration.configd", "com.apple.distributed_notifications@Uv3",
}
# securityd and the keychain, trust, the pasteboard, privacy consent and preferences
NEVER = (
    "com.apple.SecurityServer", "com.apple.securityd", "com.apple.secd", "com.apple.security.agent",
    "com.apple.security.authhost", "com.apple.trustd", "com.apple.trustd.agent", "com.apple.ocspd",
    "com.apple.pasteboard.1", "com.apple.tccd", "com.apple.tccd.system", "com.apple.cfprefsd.daemon",
    "com.apple.cfprefsd.agent",
)
METAL_COMPILER = "com.apple.MTLCompilerService"      # left to the opt-in GPU profile (T14b)


def _profile(**kw):
    return sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=[], writable=[], deny_read=[], **kw)


def _mach_lines(prof: str) -> list[str]:
    return [ln for ln in prof.splitlines() if "mach-lookup" in ln]


def _allowed_names(rule: str) -> list[str]:
    m = re.fullmatch(r'\(allow mach-lookup((?: \(global-name "[^"\\]+"\))+)\)', rule)
    assert m, rule                                    # exact global names only: no prefix, regex or bare allow
    return re.findall(r'"([^"\\]+)"', m.group(1))


# ---- generated profile (pure, every platform) ----------------------------------------------------
def test_mach_lookup_is_denied_by_default():
    lines = _profile().splitlines()
    # the other IPC denies stay where they were; the last matching rule wins, so the allow follows the deny
    assert lines[:7] == ["(version 1)", "(allow default)", "(deny network*)", "(deny ipc-posix-shm*)",
                         "(deny mach-register)", "(deny user-preference-write)", "(deny mach-lookup)"]
    assert lines[7].startswith("(allow mach-lookup ")
    assert _mach_lines(_profile()) == lines[6:8]        # no other mach-lookup rule anywhere


def test_mach_lookup_allows_exactly_the_allow_list():
    for prof in (_profile(), _profile(marks=("/m/ok", "/m/no")),
                 sandbox._sbpl_profile(cwd="/w/c", tmp="/w/t", read_only=["/w/r"], writable=["/w/w"],
                                       deny_read=["/w/s"])):
        deny, allow = _mach_lines(prof)
        assert deny == "(deny mach-lookup)"
        assert _allowed_names(allow) == list(sandbox._MACH_ALLOW)
    assert sandbox._MACH_ALLOW and set(sandbox._MACH_ALLOW) <= VETTED


def test_no_never_name_is_ever_in_a_profile():
    assert set(NEVER) <= set(sandbox._MACH_NEVER)
    assert not set(sandbox._MACH_ALLOW) & set(sandbox._MACH_NEVER)
    for prof in (_profile(), _profile(marks=("/m/ok", "/m/no")), _profile(mach_extra=[METAL_COMPILER])):
        assert [n for n in sandbox._MACH_NEVER if n in prof] == []


@pytest.mark.parametrize("name", [*NEVER, 'x") (allow mach-lookup) ("', "a\\b", "a b", "a\nb", "a\tb", "a\x00"])
def test_mach_extra_refuses_never_names_and_unsafe_text(name):
    with pytest.raises(ValueError):
        _profile(mach_extra=[name])
    with pytest.raises(ValueError):
        _profile(mach_extra=[METAL_COMPILER, name])


def test_mach_extra_only_adds_names_to_the_allow_rule():
    # the hook for a later opt-in GPU profile; run() passes nothing, so candidate code gets no Metal compiler
    assert METAL_COMPILER not in (*sandbox._MACH_ALLOW, *sandbox._MACH_NEVER)
    plain, extra = _profile(), _profile(mach_extra=[METAL_COMPILER])
    assert _allowed_names(_mach_lines(extra)[1]) == [*sandbox._MACH_ALLOW, METAL_COMPILER]
    assert extra.replace(f' (global-name "{METAL_COMPILER}")', "") == plain
    assert METAL_COMPILER not in plain and "iokit" not in plain


# ---- the real sandbox (macOS); nothing here reads the keychain -----------------------------------
_PROBE = r'''
import ctypes, json, os, sys
lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
lib.sandbox_check.restype = ctypes.c_int
lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]     # variadic: fixed args only
lib.bootstrap_look_up.restype = ctypes.c_int
lib.bootstrap_look_up.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32)]
bootstrap = ctypes.c_uint32.in_dll(lib, "bootstrap_port").value
GLOBAL_NAME, NO_REPORT = 2, 0x40000000
out = {}
for name in json.loads(sys.argv[1]):
    denied = lib.sandbox_check(os.getpid(), b"mach-lookup", GLOBAL_NAME | NO_REPORT, ctypes.c_char_p(name.encode()))
    port = ctypes.c_uint32(0)
    out[name] = [denied, lib.bootstrap_look_up(bootstrap, name.encode(), ctypes.byref(port))]
print(json.dumps(out))
'''


def _probe(cwd, names) -> dict:
    """{name: [sandbox_check result (1 = denied, 0 = allowed), bootstrap_look_up kern_return]}"""
    r = run([PY, "-c", _PROBE, json.dumps(list(names))], cwd=cwd)
    assert r.mechanism == "sandbox-exec" and r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_seatbelt
def test_the_sandbox_denies_every_mach_service_but_the_allow_list(tmp_path):
    unlisted = "org.hera.test.unlisted-service"
    got = _probe(tmp_path, [*sandbox._MACH_NEVER, *sandbox._MACH_ALLOW, unlisted])
    assert {n: d for n, (d, _kr) in got.items()} == {
        **{n: 1 for n in (*sandbox._MACH_NEVER, unlisted)}, **{n: 0 for n in sandbox._MACH_ALLOW}}
    assert [n for n in sandbox._MACH_NEVER if got[n][1] == 0] == []      # and launchd hands out no port


@needs_seatbelt
def test_a_sandboxed_child_gets_no_port_to_securityd(tmp_path):
    got = _probe(tmp_path, ["com.apple.SecurityServer", *sandbox._MACH_ALLOW])
    assert got["com.apple.SecurityServer"][1] != 0, got          # was KERN_SUCCESS before SANDBOX-1
    assert any(got[n][1] == 0 for n in sandbox._MACH_ALLOW), got  # the lookup itself works in the child


_WORKLOAD = r'''
import json, multiprocessing, os, pwd, sqlite3, subprocess, sys, tempfile, time
open("written.txt", "w").write("workspace ok")
with tempfile.NamedTemporaryFile("w", delete=False) as f:                  # the private TMPDIR
    f.write("tmp ok")
child = subprocess.run([sys.executable, "-c", "print(6 * 7)"], capture_output=True, text=True, check=True)
with multiprocessing.get_context("spawn").Pool(2) as pool:
    pooled = pool.map(abs, [-1, -2, -3])
print(json.dumps({"tmp": open(f.name).read(), "child": child.stdout.strip(), "pool": pooled,
                  "user": bool(pwd.getpwuid(os.getuid()).pw_name), "year": time.localtime().tm_year > 2000,
                  "sql": sqlite3.connect(":memory:").execute("select 1 + 1").fetchone()[0],
                  "tmpdir": f.name.startswith(os.environ["TMPDIR"])}))
'''


@needs_seatbelt
def test_sandboxed_python_still_starts_and_writes_its_workspace(tmp_path):
    r = run([PY, "-c", _WORKLOAD], cwd=tmp_path)
    assert (r.mechanism, r.returncode, r.timed_out) == ("sandbox-exec", 0, False), r.stderr
    assert json.loads(r.stdout) == {"tmp": "tmp ok", "child": "42", "pool": [1, 2, 3], "user": True,
                                    "year": True, "sql": 2, "tmpdir": True}
    assert (tmp_path / "written.txt").read_text() == "workspace ok"
