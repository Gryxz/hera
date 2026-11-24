"""FIX.1: `hera tool draft --argv {python} SCRIPT` probes a local script inside the REAL sandbox.
The script file is readable inside; its directory, siblings and the network stay out. Invented data only."""
import os

import pytest

from hera import cli, sandbox

pytestmark = pytest.mark.skipif(sandbox.detect_mechanism() == "none",
                                reason="no sandbox mechanism (bwrap or sandbox-exec) on this machine")

FAKE = '''import os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
if "--help" in sys.argv:
    print("usage: fakelint [files]")
    try:
        open(os.path.join(here, "secret.txt")).read()
        print("sibling readable: True")
    except OSError:
        print("sibling readable: False")
    try:
        open(sys.argv[0], "a").close()
        print("script writable: True")
    except OSError:
        print("script writable: False")
elif "--version" in sys.argv:
    print("fakelint 1.2.3")
'''


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def draft(capsys, script):
    # no --allow-unsandboxed: the probe must run under the real mechanism
    code = cli.main(["tool", "draft", "fakelint", "--argv", "{python}", str(script)])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_draft_probes_local_script_in_real_sandbox(home, tmp_path, capsys):
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    (tmp_path / "secret.txt").write_text("invented secret")
    code, out, err = draft(capsys, script)
    assert code == 0, err
    assert "# --help: exit code 0" in out and "usage: fakelint" in out
    assert "# --version: exit code 0" in out and "fakelint 1.2.3" in out
    assert "sibling readable: False" in out                # only the file is exposed, not its folder
    assert "invented secret" not in out
    assert "script writable: False" in out                 # exposed read-only
    assert script.read_text() == FAKE
    assert f'argv = ["{{python}}", "{script}"]' in out        # the draft keeps the path as given
    assert draft(capsys, script)[1] == out                  # deterministic


def test_draft_probes_script_through_a_symlinked_folder(home, tmp_path, capsys):
    real = tmp_path / "real"
    real.mkdir()
    (real / "fake.py").write_text(FAKE)
    os.symlink(real, tmp_path / "link")
    code, out, err = draft(capsys, tmp_path / "link" / "fake.py")
    assert code == 0, err
    assert "usage: fakelint" in out and "fakelint 1.2.3" in out


def test_draft_denied_path_stays_denied(home, tmp_path, capsys, monkeypatch):
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    monkeypatch.setattr(sandbox, "_default_deny", lambda extra: [str(tmp_path.resolve())])
    code, out, _ = draft(capsys, script)
    assert code == 0
    assert "usage: fakelint" not in out and "fakelint 1.2.3" not in out


NETRC_LINE = "machine invented.example login fixuser password INVENTED-PW-7f3a"


@pytest.mark.parametrize("via_link", [False, True])
def test_denied_file_is_never_exposed(home, tmp_path, capsys, monkeypatch, via_link):
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    netrc = fake_home / ".netrc"
    netrc.write_text(NETRC_LINE + "\n")
    monkeypatch.setenv("HOME", str(fake_home))
    target = netrc
    if via_link:
        target = tmp_path / "tool.py"
        os.symlink(netrc, target)
    assert cli._tool_probe_files(["prog", str(target)])[1] == []
    code, out, err = draft(capsys, target)
    assert code == 0, err
    assert "INVENTED-PW-7f3a" not in out + err and "fixuser" not in out + err


def test_denied_file_hard_link_is_never_exposed(home, tmp_path, monkeypatch):
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    (fake_home / ".netrc").write_text(NETRC_LINE + "\n")
    monkeypatch.setenv("HOME", str(fake_home))
    os.link(fake_home / ".netrc", tmp_path / "tool.py")
    assert cli._tool_probe_files(["prog", str(tmp_path / "tool.py")])[1] == []


def test_hard_link_into_denied_folder_is_never_exposed(home, tmp_path, capsys, monkeypatch):
    fake_home = tmp_path / "fakehome"
    (fake_home / ".ssh").mkdir(parents=True)
    key = fake_home / ".ssh" / "id_invented"
    key.write_text("INVENTED-KEY-9c1d\n")
    monkeypatch.setenv("HOME", str(fake_home))
    link = tmp_path / "tool.py"
    os.link(key, link)
    assert cli._tool_probe_files(["prog", str(link)])[1] == []
    code, out, err = draft(capsys, link)
    assert code == 0, err
    assert "INVENTED-KEY-9c1d" not in out + err
    assert "argument 1 is a file with more than one hard link" in out
