"""TP.3: `hera tool draft/import/show/approve/reject/list` (docs/TOOLS.md section 5). Invented data only."""
import hashlib
import os
import sqlite3

import pytest

from hera import cli, paths
from hera.toolpacks import pack as P
from hera.toolpacks import store as S

FAKE = '''import sys
if "--help" in sys.argv:
    print("usage: fakelint [files]\\n\\tlint things\\x07")
elif "--version" in sys.argv:
    print("fakelint 1.2.3")
'''
HTTP = '''name = "pkgindex"
kind = "http"
description = "Look up a package."
usage = "Pass a name."

[http]
method = "GET"
url = "https://pkgindex.example/v1/lookup"
params = ["name"]
'''
CMD = '''name = "fakelint"
kind = "command"
description = "Lint files."
usage = "Pass paths."

[command]
argv = ["fakelint"]
max_args = 5
timeout_s = 30
'''


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def run(capsys, *args):
    code = cli.main(["tool", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def snapshot(home):
    files = sorted(os.path.join(d, f) for d, _, fs in os.walk(home) for f in fs
                   if not f.endswith(("-wal", "-shm")))
    digest = hashlib.sha256(b"".join(open(f, "rb").read() for f in files)).hexdigest()
    return [os.path.relpath(f, home) for f in files], digest


def put(tmp_path, text, name="p.toml"):
    f = tmp_path / name
    f.write_text(text)
    return str(f)


def rows(sql):
    c = sqlite3.connect(paths.db_path())
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def test_draft_is_deterministic_and_changes_nothing(home, tmp_path, capsys):
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    before = snapshot(home)
    args = ("draft", "fakelint", "--allow-unsandboxed", "--argv", "{python}", str(script))
    code1, out1, _ = run(capsys, *args)
    code2, out2, _ = run(capsys, *args)
    assert (code1, code2) == (0, 0)
    assert out1 == out2 and "usage: fakelint" in out1 and "fakelint 1.2.3" in out1
    assert "\x07" not in out1 and "\t" not in out1
    assert snapshot(home) == before
    assert rows("SELECT count(*) FROM tool_packs") == [(0,)]
    draft = tmp_path / "draft.toml"
    draft.write_text(out1)
    code, _, err = run(capsys, "import", str(draft))
    assert code == 2 and "description" in err
    draft.write_text(out1.replace('description = ""', 'description = "Lint things."'))
    code, out, _ = run(capsys, "import", str(draft))
    assert code == 0 and "hash: " in out and "NOT APPROVED" in out


def test_draft_refuses_without_sandbox_and_bad_input(home, tmp_path, capsys, monkeypatch):
    from hera import sandbox
    monkeypatch.setattr(sandbox, "detect_mechanism", lambda: "none")
    code, out, err = run(capsys, "draft", "x", "--argv", "{python}", "-c", "pass")
    assert code == 2 and out == "" and "allow-unsandboxed" in err
    assert run(capsys, "draft", "Bad Name", "--allow-unsandboxed", "--argv", "ls")[0] == 2
    assert run(capsys, "draft", "x", "--allow-unsandboxed")[0] == 2
    assert run(capsys, "draft", "x", "--url", "http://a.example/x")[0] == 2
    assert run(capsys, "draft", "x", "--url", "https://a.example/x", "--argv", "ls")[0] == 2


def test_draft_http_skeleton_sends_nothing(home, tmp_path, capsys):
    code, out, _ = run(capsys, "draft", "pkgindex", "--url", "https://pkgindex.example/v1/lookup",
                       "--method", "POST")
    assert code == 0 and 'method = "POST"' in out
    f = put(tmp_path, out)
    assert run(capsys, "import", f)[0] == 2                      # description still empty


def test_import_show_list(home, tmp_path, capsys):
    f = put(tmp_path, HTTP)
    code, out, _ = run(capsys, "import", f)
    assert code == 0 and "DESTINATION HOST: pkgindex.example" in out
    h = out.split("hash: ")[1].split()[0]
    assert len(h) == 64
    code2, out2, _ = run(capsys, "import", f)
    assert code2 == 0 and h in out2 and rows("SELECT count(*) FROM tool_packs") == [(1,)]
    for argv in (("show", h), ("show", h[:12]), ("show", "--name", "pkgindex")):
        code, shown, _ = run(capsys, *argv)
        assert code == 0 and "DESTINATION HOST: pkgindex.example" in shown and "NOT APPROVED" in shown
    assert run(capsys, "show", "--name", "nope")[0] == 2
    assert run(capsys, "show")[0] == 2
    assert run(capsys, "show", h[:4])[0] == 2
    code, out, _ = run(capsys, "list")
    assert out.split() == [h[:12], "pkgindex", "http", "pkgindex.example", "not", "approved", "-"]
    assert run(capsys, "list", "--name", "other")[1] == ""


def test_import_errors_name_the_field(home, tmp_path, capsys):
    code, _, err = run(capsys, "import", put(tmp_path, HTTP.replace("https://", "http://")))
    assert code == 2 and "http.url" in err
    assert run(capsys, "import", str(tmp_path / "missing.toml"))[0] == 2


def test_approve_refusals_record_nothing(home, tmp_path, capsys):
    h = run(capsys, "import", put(tmp_path, HTTP))[1].split("hash: ")[1].split()[0]
    for extra in (["--by", "human:alice"],
                  ["--by", "alice", "--may-leave-machine", "yes"],
                  ["--may-leave-machine", "yes"],
                  ["--by", "human:alice", "--may-leave-machine", "no"],
                  ["--by", "human:alice", "--may-leave-machine", "maybe"],
                  ["--by", "model:x", "--may-leave-machine", "yes"]):
        code, out, err = run(capsys, "approve", h, *extra)
        assert code == 2 and out == "" and err, extra
    assert rows("SELECT count(*) FROM tool_pack_decisions") == [(0,)]


def test_approve_and_reject(home, tmp_path, capsys):
    h = run(capsys, "import", put(tmp_path, HTTP))[1].split("hash: ")[1].split()[0]
    code, out, _ = run(capsys, "approve", h, "--by", "human:alice", "--may-leave-machine", "yes")
    assert code == 0 and "APPROVED | may leave the machine: yes | by human:alice" in out
    assert run(capsys, "show", h)[1].rstrip().endswith("by human:alice")
    assert run(capsys, "list")[1].split()[-2:] == ["approved", "human:alice"]
    c = run(capsys, "reject", h, "--by", "human:bob")
    assert c[0] == 2 and "note" in c[2]
    assert rows("SELECT count(*) FROM tool_pack_decisions") == [(1,)]
    code, out, _ = run(capsys, "reject", h, "--by", "human:bob", "--note", "too broad")
    assert code == 0 and "REJECTED by human:bob: too broad" in out
    assert rows("SELECT count(*) FROM tool_pack_decisions") == [(2,)]
    assert S.usable(__import__("hera.store.db", fromlist=["x"]).connect(paths.db_path()), h) is False


def test_command_pack_may_stay_on_the_machine(home, tmp_path, capsys):
    h = run(capsys, "import", put(tmp_path, CMD))[1].split("hash: ")[1].split()[0]
    code, out, _ = run(capsys, "approve", h, "--by", "human:alice", "--may-leave-machine", "no")
    assert code == 0 and "may leave the machine: no" in out
    assert run(capsys, "approve", "f" * 64, "--by", "human:a", "--may-leave-machine", "no")[0] == 2


def test_not_initialised(hera_home, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "empty"))
    assert run(capsys, "list")[0] == 2


def test_static_authority_allowlist_still_holds():
    import test_toolpack_store as t
    t.test_only_the_store_writes_the_pack_tables()
    t.test_only_the_cli_imports_import_pack_or_decide()
    assert "import_pack" in (t.SRC / "cli.py").read_text(encoding="utf-8")
