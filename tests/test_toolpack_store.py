"""TP.2: tool pack schema v10 and store (docs/TOOLS.md sections 4, 6, 10). Invented data only."""
from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import pytest

from hera import cli
from hera.artifacts import gc, index
from hera.artifacts.store import LocalArtifactStore
from hera.privacy.labels import LabelStore
from hera.store import db
from hera.toolpacks import pack as P
from hera.toolpacks import store as S

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
DAY = 24 * 3600

CMD = b'''name = "ruff"
kind = "command"
description = "Lint Python files with ruff; prints one line per problem."
usage = "Pass file paths, e.g. [\\"src/app.py\\"]."

[command]
argv = ["ruff", "check", "--no-cache"]
max_args = 20
timeout_s = 60
languages = ["python"]
'''
# the same content with the keys in another order
CMD_REORDERED = b'''kind = "command"
usage = "Pass file paths, e.g. [\\"src/app.py\\"]."
description = "Lint Python files with ruff; prints one line per problem."
name = "ruff"

[command]
timeout_s = 60
languages = ["python"]
max_args = 20
argv = ["ruff", "check", "--no-cache"]
'''
HTTP = b'''name = "pkgdocs"
kind = "http"
description = "Look up a package's published metadata on a public index."
usage = "Give the package name as 'package'. Returns JSON."

[http]
method = "GET"
url = "https://pkgindex.example/api/v1/lookup"
params = ["package"]
max_param_chars = 200
timeout_s = 20
max_response_kb = 64
'''


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def objs(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


def imp(c, objs, data=CMD):
    return S.import_pack(c, data, store=objs)


def approve(c, objs, h, leave=True, by="human:alex"):
    return S.decide(c, h, "approved", by, may_leave_machine=leave, store=objs)


def object_files(objs):
    return sorted(p for p in objs.objects_dir.rglob("*") if p.is_file())


def flip_byte(objs, h, offset=10):
    p = objs.object_path(h)
    os.chmod(p, 0o644)
    data = bytearray(p.read_bytes())
    data[offset] ^= 0x01
    p.write_bytes(bytes(data))
    os.chmod(p, 0o444)


# ---- schema ---------------------------------------------------------------------------------------------
V10_TABLES = ("tool_packs", "tool_pack_decisions", "attempt_tools", "tool_uses")


def test_fresh_store_is_v10_with_the_four_tables_and_their_guards(c):
    assert c.execute("PRAGMA user_version").fetchone()[0] == 15 == db.SCHEMA_VERSION
    assert [r[1] for r in c.execute("PRAGMA table_info(tool_packs)")] == [
        "hash", "name", "kind", "host", "imported_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(tool_pack_decisions)")] == [
        "id", "pack_hash", "decision", "decider", "note", "may_leave_machine", "decided_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(attempt_tools)")] == [
        "attempt_id", "pack_hash", "tool_name", "offered", "reason", "decision_id", "recorded_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(tool_uses)")] == [
        "id", "task_id", "attempt_id", "turn_seq", "call_index", "execution", "pack_hash", "decision_id", "kind",
        "outcome", "exit_code", "duration_ms", "n_args", "result_bytes", "truncated", "transmission_seq",
        "result_artefact_id", "created_at"]
    triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {f"{t}_{g}" for t in V10_TABLES for g in ("no_update", "no_delete", "no_replace")} <= triggers
    assert "tool_pack_decisions_http_needs_yes" in triggers
    fk = [f for f in c.execute("PRAGMA foreign_key_list(tool_packs)")]
    assert [(f[2], f[3], f[4], f[6]) for f in fk] == [("artifacts", "hash", "hash", "RESTRICT")]
    assert ("tool_packs", "hash") in index.REFERENCING_TABLES


def _world(c, objs):
    """One row in each v10 table; returns (cmd hash, http hash, decision id)."""
    hc, hh = imp(c, objs, CMD), imp(c, objs, HTTP)
    d = approve(c, objs, hc, leave=False)
    approve(c, objs, hh, leave=True)
    c.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at) VALUES('t','r','o','new',1,1)")
    c.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('t-a1','t',1,'running')")
    c.execute("INSERT INTO attempt_tools(attempt_id,pack_hash,tool_name,offered,reason,decision_id,recorded_at)"
              " VALUES('t-a1',?,'x_ruff',1,NULL,?,1)", (hc, d.id))
    c.execute("INSERT INTO tool_uses(task_id,attempt_id,turn_seq,call_index,execution,pack_hash,decision_id,kind,"
              "outcome,exit_code,duration_ms,n_args,result_bytes,truncated,transmission_seq,result_artefact_id,"
              "created_at) VALUES('t','t-a1',1,0,1,?,?,'command','ok',0,12,2,40,0,NULL,'toolresult:x',1)",
              (hc, d.id))
    return hc, hh, d.id


def _row(c, table, where, params):
    return [tuple(r) for r in c.execute(f"SELECT * FROM {table} WHERE {where}", params)]


def _assert_frozen(c, table, where, params, replace_sqls):
    before = _row(c, table, where, params)
    everything = sorted(tuple(r) for r in c.execute(f"SELECT * FROM {table}"))
    assert len(before) == 1
    col = [r[1] for r in c.execute(f"PRAGMA table_info({table})")][-1]
    with pytest.raises(sqlite3.IntegrityError, match="append-only|immutable"):
        c.execute(f"UPDATE {table} SET {col} = {col} WHERE {where}", params)
    with pytest.raises(sqlite3.IntegrityError, match="append-only|immutable"):
        c.execute(f"DELETE FROM {table} WHERE {where}", params)
    for sql, args in replace_sqls:
        with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
            c.execute(sql, args)
    assert _row(c, table, where, params) == before
    assert sorted(tuple(r) for r in c.execute(f"SELECT * FROM {table}")) == everything


def test_tool_packs_refuse_update_delete_and_replace(c, objs):
    hc, _, _ = _world(c, objs)
    _assert_frozen(c, "tool_packs", "hash=?", (hc,), [
        ("INSERT OR REPLACE INTO tool_packs(hash,name,kind,host,imported_at) VALUES(?,'evil','command',NULL,9)",
         (hc,)),
        ("INSERT OR IGNORE INTO tool_packs(hash,name,kind,host,imported_at) VALUES(?,'evil','command',NULL,9)",
         (hc,))])


def test_tool_pack_decisions_refuse_update_delete_and_replace(c, objs):
    hc, _, did = _world(c, objs)
    _assert_frozen(c, "tool_pack_decisions", "id=?", (did,), [
        ("INSERT OR REPLACE INTO tool_pack_decisions(id,pack_hash,decision,decider,note,may_leave_machine,"
         "decided_at) VALUES(?,?,'rejected','human:mallory','gone',NULL,9)", (did, hc))])


def test_attempt_tools_refuse_update_delete_and_replace(c, objs):
    hc, _, did = _world(c, objs)
    _assert_frozen(c, "attempt_tools", "attempt_id='t-a1' AND pack_hash=?", (hc,), [
        ("INSERT OR REPLACE INTO attempt_tools(attempt_id,pack_hash,tool_name,offered,reason,decision_id,"
         "recorded_at) VALUES('t-a1',?,'x_ruff',0,'not approved',?,9)", (hc, did))])


def test_tool_uses_refuse_update_delete_and_replace_by_id_and_by_unique_tuple(c, objs):
    hc, _, did = _world(c, objs)
    uid = c.execute("SELECT id FROM tool_uses").fetchone()[0]
    cols = ("task_id,attempt_id,turn_seq,call_index,execution,pack_hash,decision_id,kind,outcome,exit_code,"
            "duration_ms,n_args,result_bytes,truncated,transmission_seq,result_artefact_id,created_at")
    _assert_frozen(c, "tool_uses", "id=?", (uid,), [
        # an existing id with a new UNIQUE tuple
        (f"INSERT OR REPLACE INTO tool_uses(id,{cols}) VALUES(?,'t','t-a1',7,7,7,?,?,'command','nonzero',1,"
         "5,0,0,0,NULL,'toolresult:y',9)", (uid, hc, did)),
        # a new id with the existing UNIQUE tuple (attempt_id, turn_seq, call_index, execution)
        (f"INSERT OR REPLACE INTO tool_uses({cols}) VALUES('t','t-a1',1,0,1,?,?,'command','nonzero',1,"
         "5,0,0,0,NULL,'toolresult:y',9)", (hc, did)),
        (f"INSERT OR REPLACE INTO tool_uses(id,{cols}) VALUES(?,'t','t-a1',1,0,1,?,?,'command','nonzero',1,"
         "5,0,0,0,NULL,'toolresult:y',9)", (uid + 100, hc, did)),
    ])
    # a second execution of the same call is a new row
    c.execute(f"INSERT INTO tool_uses({cols}) VALUES('t','t-a1',1,0,2,?,?,'command','ok',0,5,0,0,0,NULL,"
              "'toolresult:z',9)", (hc, did))
    assert c.execute("SELECT count(*) FROM tool_uses").fetchone()[0] == 2


def _decisions_count(c):
    return c.execute("SELECT count(*) FROM tool_pack_decisions").fetchone()[0]


@pytest.mark.parametrize("decision,decider,note,leave", [
    ("approved", "model:x", None, 1),          # only a person decides
    ("approved", "human:", None, 1),           # a person with a name
    ("approved", "human:alex", None, None),    # an approval says yes or no
    ("rejected", "human:alex", None, None),    # a rejection needs a note
    ("rejected", "human:alex", "no", 1),       # a rejection carries no flag
    ("maybe", "human:alex", "x", None),
])
def test_schema_refuses_bad_decisions(c, objs, decision, decider, note, leave):
    h = imp(c, objs)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO tool_pack_decisions(pack_hash,decision,decider,note,may_leave_machine,decided_at)"
                  " VALUES(?,?,?,?,?,1)", (h, decision, decider, note, leave))
    assert _decisions_count(c) == 0


def test_schema_refuses_an_http_approval_that_may_not_leave_the_machine(c, objs):
    h = imp(c, objs, HTTP)
    with pytest.raises(sqlite3.IntegrityError, match="http tool pack needs may_leave_machine = 1"):
        c.execute("INSERT INTO tool_pack_decisions(pack_hash,decision,decider,may_leave_machine,decided_at)"
                  " VALUES(?,'approved','human:alex',0,1)", (h,))
    assert _decisions_count(c) == 0
    c.execute("INSERT INTO tool_pack_decisions(pack_hash,decision,decider,may_leave_machine,decided_at)"
              " VALUES(?,'approved','human:alex',1,1)", (h,))
    hc = imp(c, objs, CMD)                              # a command pack may be approved with 0
    c.execute("INSERT INTO tool_pack_decisions(pack_hash,decision,decider,may_leave_machine,decided_at)"
              " VALUES(?,'approved','human:alex',0,1)", (hc,))
    assert _decisions_count(c) == 2


def test_schema_refuses_a_pack_row_without_an_artifact_or_with_a_bad_host(c, objs):
    with pytest.raises(sqlite3.IntegrityError):         # the bytes must be an indexed artifact
        c.execute("INSERT INTO tool_packs(hash,name,kind,host,imported_at) VALUES(?,'a','command',NULL,1)",
                  ("e" * 64,))
    h = objs.put(b"invented bytes")
    index.record(c, objs, h, kind="config", label=None, origin="local:test")
    for kind, host in (("http", None), ("command", "pkgindex.example"), ("mcp", None)):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO tool_packs(hash,name,kind,host,imported_at) VALUES(?,'a',?,?,1)", (h, kind, host))
    with pytest.raises(sqlite3.IntegrityError):         # attempt_tools: offered <=> no reason
        c.execute("INSERT INTO attempt_tools(attempt_id,pack_hash,tool_name,offered,reason,recorded_at)"
                  " VALUES('a',?,'x',1,'not approved',1)", (imp(c, objs),))


def test_an_imported_pack_cannot_leave_the_index(c, objs):
    h = imp(c, objs)
    with pytest.raises(sqlite3.IntegrityError):         # ON DELETE RESTRICT
        c.execute("DELETE FROM artifacts WHERE hash=?", (h,))
    assert index.get(c, h) is not None


# ---- import and load ------------------------------------------------------------------------------------
def test_importing_twice_gives_one_row_one_object_config_local_toolpack_sensitive(c, objs):
    h = imp(c, objs, CMD)
    assert imp(c, objs, CMD) == h
    assert imp(c, objs, CMD_REORDERED) == h                             # key order does not matter
    assert S.import_pack(c, P.parse_pack(CMD), store=objs) == h
    assert h == P.pack_hash(P.parse_pack(CMD))
    assert c.execute("SELECT count(*) FROM tool_packs").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 1
    assert len(object_files(objs)) == 1
    assert objs.get(h) == P.canonical_bytes(P.parse_pack(CMD))
    row = index.get(c, h)
    assert (row["kind"], row["origin"], row["label"]) == ("config", "local:toolpack", "sensitive")
    assert LabelStore(c).get("artifact:" + h).repo_class.value == "sensitive"
    sp = S.stored(c, h)
    assert (sp.name, sp.kind, sp.host) == ("ruff", "command", None)
    assert oct(os.stat(objs.object_path(h)).st_mode & 0o777) == oct(0o444)
    hh = imp(c, objs, HTTP)
    assert S.stored(c, hh).host == "pkgindex.example"


def test_import_refuses_a_bad_pack_and_records_nothing(c, objs):
    with pytest.raises(ValueError):
        imp(c, objs, CMD.replace(b'kind = "command"', b'kind = "mcp"'))
    assert c.execute("SELECT count(*) FROM tool_packs").fetchone()[0] == 0
    assert object_files(objs) == []


def test_get_pack_roundtrips_and_refuses_unknown(c, objs):
    h = imp(c, objs, HTTP)
    assert S.get_pack(c, h, store=objs) == P.parse_pack(HTTP)
    with pytest.raises(S.PackNotFound):
        S.get_pack(c, "f" * 64, store=objs)
    with pytest.raises(ValueError):
        S.get_pack(c, "not-a-hash", store=objs)
    assert S.usable(c, "f" * 64, store=objs) is False


def test_flipping_a_byte_makes_get_pack_raise_and_usable_false(c, objs):
    h = imp(c, objs)
    approve(c, objs, h)
    assert S.usable(c, h, store=objs) is True
    flip_byte(objs, h)
    with pytest.raises(S.PackCorrupt):
        S.get_pack(c, h, store=objs)
    assert S.usable(c, h, store=objs) is False
    with pytest.raises(S.PackCorrupt):                  # and it can never be approved again
        approve(c, objs, h)
    assert _decisions_count(c) == 1


def test_a_missing_object_is_corrupt(c, objs):
    h = imp(c, objs)
    approve(c, objs, h)
    os.chmod(objs.object_path(h), 0o644)
    os.unlink(objs.object_path(h))
    with pytest.raises(S.PackCorrupt):
        S.get_pack(c, h, store=objs)
    assert S.usable(c, h, store=objs) is False


def test_a_non_canonical_object_under_a_pack_row_is_corrupt(c, objs):
    p = P.parse_pack(CMD)
    loose = json.dumps(P.to_dict(p), indent=1).encode()   # same pack, not the canonical bytes
    assert P.parse_canonical(loose) == p
    h = objs.put(loose)
    index.record(c, objs, h, kind="config", label=None, origin="local:toolpack")
    c.execute("INSERT INTO tool_packs(hash,name,kind,host,imported_at) VALUES(?,'ruff','command',NULL,1)", (h,))
    with pytest.raises(S.PackCorrupt):
        S.get_pack(c, h, store=objs)


# ---- decisions and usable --------------------------------------------------------------------------------
def test_usable_follows_max_id_not_decided_at(c, objs, monkeypatch):
    h = imp(c, objs)
    assert S.usable(c, h, store=objs) is False and S.state(c, h) == ("none", None)
    clock = iter([2000.0, 1000.0, 500.0])
    monkeypatch.setattr(S.time, "time", lambda: next(clock))
    a = approve(c, objs, h)
    assert S.usable(c, h, store=objs) is True
    r = S.decide(c, h, "rejected", "human:sam", note="changed my mind", store=objs)
    assert r.id > a.id and r.decided_at < a.decided_at          # later row, earlier clock
    assert S.usable(c, h, store=objs) is False
    assert S.state(c, h)[0] == "rejected" and S.latest_decision(c, h) == r
    a2 = approve(c, objs, h, leave=False)
    assert a2.decided_at < r.decided_at < a.decided_at
    assert S.usable(c, h, store=objs) is True
    assert S.latest_decision(c, h).may_leave_machine is False
    assert [d.decision for d in S.decisions(c, h)] == ["approved", "rejected", "approved"]


def test_usable_follows_max_id_for_rows_written_directly(c, objs):
    h = imp(c, objs)
    c.execute("INSERT INTO tool_pack_decisions(id,pack_hash,decision,decider,may_leave_machine,decided_at)"
              " VALUES(5,?,'approved','human:a',1,9000)", (h,))
    c.execute("INSERT INTO tool_pack_decisions(id,pack_hash,decision,decider,note,decided_at)"
              " VALUES(9,?,'rejected','human:a','stop',1)", (h,))
    assert S.usable(c, h, store=objs) is False
    c.execute("INSERT INTO tool_pack_decisions(id,pack_hash,decision,decider,may_leave_machine,decided_at)"
              " VALUES(12,?,'approved','human:a',0,0)", (h,))
    assert S.usable(c, h, store=objs) is True


@pytest.mark.parametrize("kw,match", [
    ({"decision": "approved", "decider": "model:x", "may_leave_machine": True}, "decider"),
    ({"decision": "approved", "decider": "alice", "may_leave_machine": True}, "decider"),
    ({"decision": "approved", "decider": "human: ", "may_leave_machine": True}, "decider"),
    ({"decision": "approved", "decider": "human:alex"}, "may_leave_machine"),
    ({"decision": "approved", "decider": "human:alex", "may_leave_machine": 1}, "may_leave_machine"),
    ({"decision": "rejected", "decider": "human:alex"}, "note"),
    ({"decision": "rejected", "decider": "human:alex", "note": "x", "may_leave_machine": False}, "may_leave"),
    ({"decision": "rejected", "decider": "human:alex", "note": "two\nlines"}, "note"),
    ({"decision": "later", "decider": "human:alex"}, "decision"),
])
def test_decide_refuses_bad_input_and_records_nothing(c, objs, kw, match):
    h = imp(c, objs)
    kw = dict(kw)
    with pytest.raises(ValueError, match=match):
        S.decide(c, h, kw.pop("decision"), kw.pop("decider"), store=objs, **kw)
    assert _decisions_count(c) == 0


def test_decide_refuses_no_on_an_http_pack_and_an_unknown_hash(c, objs):
    h = imp(c, objs, HTTP)
    with pytest.raises(ValueError, match="pkgindex.example"):
        approve(c, objs, h, leave=False)
    with pytest.raises(S.PackNotFound):
        approve(c, objs, "d" * 64)
    assert _decisions_count(c) == 0
    assert approve(c, objs, h, leave=True).may_leave_machine is True


def test_lookups_by_name_and_the_screen_footer(c, objs, monkeypatch):
    clock = iter(float(t) for t in range(100, 200))
    monkeypatch.setattr(S.time, "time", lambda: next(clock))
    old = imp(c, objs, CMD)
    new = imp(c, objs, CMD.replace(b"max_args = 20", b"max_args = 10"))
    imp(c, objs, HTTP)
    assert [p.hash for p in S.list_packs(c, "ruff")] == [old, new]
    assert len(S.list_packs(c)) == 3
    assert S.latest_imported(c, "ruff") == new
    assert imp(c, objs, CMD) == old and S.latest_imported(c, "ruff") == new     # re-import does not move it
    assert S.approved_by_name(c, "ruff") is None
    approve(c, objs, new)
    approve(c, objs, old)
    assert S.approved_by_name(c, "ruff") == old                                  # most recently approved
    S.decide(c, old, "rejected", "human:alex", note="too broad", store=objs)
    assert S.approved_by_name(c, "ruff") == new
    assert S.approved_by_name(c, "nothing") is None
    screen = P.render(S.get_pack(c, old, store=objs), S.latest_decision(c, old).to_pack_decision())
    assert screen.endswith("REJECTED by human:alex: too broad")


# ---- gc ----------------------------------------------------------------------------------------------------
def test_gc_apply_keeps_an_unapproved_pack(hera_home, capsys):
    assert cli.main(["init"]) == 0
    from hera import paths
    conn = db.connect(paths.db_path())
    objs = LocalArtifactStore()
    h = S.import_pack(conn, CMD)                        # default store: HERA_HOME/artifacts
    spare = objs.put(b"invented spare config")
    index.record(conn, objs, spare, kind="config", label=None, origin="local:test")
    assert S.state(conn, h) == ("none", None)
    for x in (h, spare):
        t = time.time() - 3 * DAY
        os.utime(objs.object_path(x), (t, t))
    assert h not in {cand.ident for cand in gc.plan(conn, objs).candidates}
    conn.close()
    assert cli.main(["artifact", "gc", "--apply"]) == 0
    capsys.readouterr()
    conn = db.connect(paths.db_path())
    assert objs.has(h) and index.get(conn, h) is not None
    assert S.get_pack(conn, h) == P.parse_pack(CMD)
    assert not objs.has(spare) and index.get(conn, spare) is None      # gc did run
    conn.close()


# ---- authority allowlist (section 6): AST scan plus text scan over all of src/hera ----------------------
WRITE_SQL = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+"
    r"[\"'`\[]?(?:main\.)?(?:tool_packs|tool_pack_decisions)\b", re.IGNORECASE)
AUTHORITY = {"import_pack", "decide"}
STORE_MODULE = "hera.toolpacks.store"
SQL_ALLOWED = {"toolpacks/store.py"}
IMPORT_ALLOWED = {"cli.py", "toolpacks/store.py"}


def _module_of(rel: str) -> str:
    parts = ["hera", *Path(rel).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _absolute(rel: str, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    pkg = _module_of(rel).split(".")
    if not rel.endswith("__init__.py"):
        pkg = pkg[:-1]
    base = pkg[:len(pkg) - (node.level - 1)]
    return ".".join(base + ([node.module] if node.module else []))


def _strings(tree: ast.AST) -> list[str]:
    """Every string literal, f-strings with their holes as {}, and + chains of them folded together."""
    def fold(n) -> str:
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            return n.value
        if isinstance(n, ast.JoinedStr):
            return "".join(fold(v) if not isinstance(v, ast.FormattedValue) else "{}" for v in n.values)
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            return fold(n.left) + fold(n.right)
        return "{}"
    return [fold(n) for n in ast.walk(tree) if isinstance(n, (ast.Constant, ast.JoinedStr, ast.BinOp))]


def sql_writes(source: str) -> list[str]:
    hits = [m.group(0) for s in _strings(ast.parse(source)) for m in WRITE_SQL.finditer(s)]
    flat = re.sub(r"[\"']\s*\+?\s*[\"']", "", " ".join(source.split()))       # text scan, literals joined
    return hits + [m.group(0) for m in WRITE_SQL.finditer(flat)]


def authority_uses(rel: str, source: str) -> list[str]:
    tree = ast.parse(source)
    hits, aliases = [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = _absolute(rel, node)
            for a in node.names:
                if mod == STORE_MODULE and a.name in AUTHORITY | {"*"}:
                    hits.append(f"from {mod} import {a.name}")
                if mod == "hera.toolpacks" and a.name in AUTHORITY | {"*"}:
                    hits.append(f"from {mod} import {a.name}")
                if f"{mod}.{a.name}" == STORE_MODULE:
                    aliases.add(a.asname or a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == STORE_MODULE:
                    aliases.add(a.asname or a.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in AUTHORITY:
            target = ast.unparse(node.value)
            if target in aliases or target.endswith("toolpacks.store"):
                hits.append(f"{target}.{node.attr}")
    if re.search(r"\bimport_pack\b", source):                                 # text scan: the name itself
        hits.append("import_pack")
    return hits


def _sources():
    for p in sorted(SRC.rglob("*.py")):
        yield p.relative_to(SRC).as_posix(), p.read_text(encoding="utf-8")


def test_only_the_store_writes_the_pack_tables():
    offenders = {rel: sql_writes(src) for rel, src in _sources() if rel not in SQL_ALLOWED and sql_writes(src)}
    assert offenders == {}
    assert sql_writes((SRC / "toolpacks" / "store.py").read_text(encoding="utf-8"))   # the scan sees the store


def test_only_the_cli_imports_import_pack_or_decide():
    offenders = {rel: authority_uses(rel, src) for rel, src in _sources()
                 if rel not in IMPORT_ALLOWED and authority_uses(rel, src)}
    assert offenders == {}


def test_the_allowlist_detectors_catch_every_form():
    for code in ('c.execute("INSERT INTO tool_packs(hash) VALUES(?)")',
                 'c.execute("insert or replace into tool_pack_decisions VALUES(1)")',
                 'c.execute("REPLACE INTO \\"tool_packs\\" VALUES(1)")',
                 'c.execute("UPDATE tool_pack_decisions SET note=1")',
                 'c.execute("UPDATE OR IGNORE tool_packs SET name=1")',
                 'c.execute("DELETE FROM tool_packs")',
                 'c.execute("DELETE FROM " "tool_pack_decisions")',
                 'c.execute("DELETE FROM " + "tool_packs")',
                 'c.execute(f"INSERT INTO tool_packs({cols}) VALUES(1)")',
                 'c.execute("""INSERT\n   INTO\n tool_packs VALUES(1)""")'):
        assert sql_writes(code), code
    for code in ('c.execute("SELECT * FROM tool_packs")', 'x = ("tool_packs", "hash")',
                 'c.execute("CREATE TRIGGER t BEFORE UPDATE ON tool_packs BEGIN SELECT 1; END")',
                 'c.execute("BEFORE INSERT ON tool_pack_decisions WHEN 1")',
                 'c.execute("INSERT INTO tool_packs_audit VALUES(1)")'):
        assert not sql_writes(code), code
    rel = "toolpacks/runtime.py"
    for code in ("from hera.toolpacks.store import import_pack", "from .store import decide",
                 "from hera.toolpacks.store import *", "from hera.toolpacks import decide",
                 "from . import store\nstore.decide(1)", "from hera.toolpacks import store as s\ns.decide(1)",
                 "import hera.toolpacks.store\nhera.toolpacks.store.decide(1)",
                 "import hera.toolpacks.store as st\nst.decide(1)", "f = getattr(m, 'import_pack')"):
        assert authority_uses(rel, code), code
    assert authority_uses("agent/x.py", "from ..toolpacks.store import decide")
    for code in ("from hera.toolpacks.store import usable, get_pack", "from .store import usable\nusable(1)",
                 "from hera.oracle import summary\nsummary.decide(1)", "from . import store\nstore.usable(1)"):
        assert not authority_uses(rel, code), code
