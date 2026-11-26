"""Session B fixes 15, 17, 24, 25, 44, 46 (CLI messages, `--no-hidden`, SPEC.toml errors, lineage size,
`artifact get` temp file). Invented data only; the only network is a closed loopback port."""
import json
import socket
import time

import pytest

from hera import cli, paths
from hera.store import db


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---- 15: providers check names why a call failed when there is no HTTP status --------------------
def test_providers_check_says_why_when_the_server_is_not_running(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    assert cli.main(["init"]) == 0
    paths.config_path().write_text(
        "[prices.tiers.local]\ninput = 0.0\noutput = 0.0\n[providers.p]\nkind = \"openai_compat\"\n"
        f"url = \"http://127.0.0.1:{_closed_port()}/v1/chat/completions\"\nmodel = \"m\"\ntier = \"local\"\n"
        "local = true\ntimeout_s = 3\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["providers", "check", "p"]) == 3
    err = capsys.readouterr().err
    assert "error: provider failed" in err and "could not be reached" in err


# ---- 17: a hera.toml without `hera init` gets the right next step ---------------------------------
def test_config_without_init_points_at_init_not_the_example(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    (tmp_path / "h").mkdir()
    paths.config_path().write_text("", encoding="utf-8")
    for args in (["providers", "list"], ["providers", "check", "default"]):
        assert cli.main(args) == 2
        err = capsys.readouterr().err
        assert "hera init" in err and "hera.example.toml" not in err and "kept" in err
    assert paths.config_path().read_text(encoding="utf-8") == ""


def test_no_config_still_names_the_example(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    assert cli.main(["providers", "list"]) == 2
    err = capsys.readouterr().err
    assert "no hera.toml" in err and "hera setup" in err


# ---- 24: `verify --no-hidden` says it is not a verification ---------------------------------------
def test_no_hidden_pass_is_labelled_visible_only(toy, hera_home, capsys):
    from hera.oracle.checkstore import freeze
    from toyrepo import CANDIDATES, CHECK_FILES, CHECKS, REQUIREMENTS
    conn = db.connect(paths.db_path())
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    bad = toy.candidate(CANDIDATES["hardcoded"])
    conn.close()
    base = ["verify", "--task", "toy", "--checkset", cs.hash, "--allow-unsandboxed", "--commit", bad]
    cli.main([*base, "--no-hidden"])
    out = capsys.readouterr().out
    assert "verdict: PASS (visible checks only)" in out
    assert "hidden checks were NOT run" in out and "not a verification" in out


# ---- 25: SPEC.toml problems are named, never a bare TypeError/KeyError ------------------------------
CHECK_OK = '[[check]]\nid = "C-1"\nrequirements = ["R-1"]\nvisibility = "visible"\nfile = "test_t.py"\nnode = "test_t"\n'


@pytest.mark.parametrize("body, needle", [
    ('[[requirement]]\nid = "R-1"\n', "requirement[1]: missing key 'text'"),
    ("requirement = 5\n", "requirement: must be a list of tables"),
    ("check = [1]\n", "check: must be a list of tables"),
    ('[[requirement]]\nid = "R-1"\ntext = "x"\n' + CHECK_OK.replace('["R-1"]', '"R-1"'),
     "check[1].requirements: must be a list of requirement ids"),
    ('[[requirement]]\nid = "R-1"\ntext = "x"\n' + CHECK_OK.replace('node = "test_t"\n', ""),
     "check[1]: missing key 'node'"),
])
def test_read_spec_names_the_problem(tmp_path, body, needle):
    (tmp_path / "test_t.py").write_text("def test_t(): pass\n", encoding="utf-8")
    sp = tmp_path / "SPEC.toml"
    sp.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        cli._read_spec(sp)
    assert needle in str(ei.value)


def test_read_spec_still_reads_a_good_spec(tmp_path):
    (tmp_path / "test_t.py").write_text("def test_t(): pass\n", encoding="utf-8")
    sp = tmp_path / "SPEC.toml"
    sp.write_text('[[requirement]]\nid = "R-1"\ntext = "x"\n' + CHECK_OK, encoding="utf-8")
    reqs, checks, files, adapter = cli._read_spec(sp)
    assert [r.id for r in reqs] == ["R-1"] and checks[0].requirement_ids == ("R-1",) and "test_t.py" in files


# ---- 44: lineage of a long fine-tune chain stays small ---------------------------------------------
def test_lineage_of_a_long_chain_expands_each_experiment_once(hera_home, capsys):
    from hera.artifacts import index
    from hera.artifacts.store import LocalArtifactStore
    from hera.experiments import store as xs
    assert cli.main(["init"]) == 0
    c = db.connect(paths.db_path())
    objects = LocalArtifactStore()

    def art(kind, text):
        h = objects.put(f"invented {kind}: {text}\n".encode())
        index.record(c, objects, h, kind=kind, label="public", origin="local:test")
        return h

    cfg, data, base = art("config", "lr"), art("dataset", "rows"), art("weights", "base")
    tasks = [f"h{i:02d}" for i in range(20)]
    heldout = objects.put(json.dumps({"format": "hera-heldout/1", "tasks": tasks}, sort_keys=True,
                                     separators=(",", ":")).encode())
    index.record(c, objects, heldout, kind="dataset", label="public", origin="local:test")
    parent, ids = None, []
    for i in range(20):
        e = xs.create(c, kind="lora", target="adapter:toy", code_commit="ab" * 20, config_hash=cfg,
                      base_model_hash=base, dataset_hash=data, heldout_hash=heldout,
                      parent=parent)
        out = art("weights", f"adapter {i}")
        xs.link(c, e, "output", "adapter", out)
        parent, base = e, out
        ids.append(e)
    c.close()
    capsys.readouterr()
    t0 = time.monotonic()
    assert cli.main(["exp", "lineage", ids[-1]]) == 0
    text = capsys.readouterr().out
    assert time.monotonic() - t0 < 10
    for e in ids:
        assert text.count(f"experiment {e} kind=") == 1
    assert "(shown above)" in text
    assert cli.main(["exp", "lineage", ids[-1], "--json"]) == 0
    tree = json.loads(capsys.readouterr().out)["experiments"][0]
    assert tree["parent_node"]["experiment"] == ids[-2]


# ---- 46: `artifact get` never deletes a file it did not create -------------------------------------
def test_artifact_get_leaves_an_existing_part_file_alone(hera_home, tmp_path, capsys, monkeypatch):
    assert cli.main(["init"]) == 0
    src = tmp_path / "in.txt"
    src.write_text("data\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["artifact", "put", str(src), "--label", "public"]) == 0
    h = capsys.readouterr().out.strip()
    dest = tmp_path / "report"
    part = tmp_path / "report.hera-part"
    part.write_bytes(b"precious\n")
    assert cli.main(["artifact", "get", h, str(dest)]) == 1
    assert part.read_bytes() == b"precious\n" and not dest.exists()
    part.unlink()
    assert cli.main(["artifact", "get", h, str(dest)]) == 0
    assert dest.read_text(encoding="utf-8") == "data\n" and not part.exists()
