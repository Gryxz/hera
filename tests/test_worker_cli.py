"""W4.C: `hera worker add|list|probe|remove`, `hera jobs list`, `hera sim`. Invented data only.

`probe` runs through the gateway's worker path; the network seam is the same fake connection the
gateway worker tests use, so nothing here touches a network."""
import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

from hera import cli, paths
from hera.dhca import protocol as P
from test_gateway_worker import LAN, WORKER_DER, WORKER_PIN, OTHER_DER, FakeConn, certs  # noqa: F401

URL = "https://pc-1.lan.invented:8443/v1/dhca"
SRC = Path(__file__).resolve().parents[1] / "src" / "hera"


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def run(capsys, *args):
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def add(capsys, wid="pc-1", url=URL, fp=WORKER_PIN, *extra):
    return run(capsys, "worker", "add", wid, "--url", url, "--fingerprint", fp, *extra)


def db_rows(sql, *args):
    c = sqlite3.connect(paths.db_path())
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


# ---------------------------------------------------------------- add

def test_add_stores_the_row_and_prints_only_a_short_fingerprint(home, capsys):
    code, out, err = add(capsys, "pc-1", URL, WORKER_PIN.upper(), "--labels", "public,personal")
    assert code == 0 and err == ""
    assert WORKER_PIN not in out and WORKER_PIN[:12] in out
    (row,) = db_rows("SELECT worker_id, endpoint_url, cert_fingerprint, allowed_labels_json, enabled, added_by "
                     "FROM workers")
    assert row == ("pc-1", URL, WORKER_PIN, '["personal", "public"]', 1, "human:owner")


def test_add_accepts_openssl_style_colons(home, capsys):
    colon = ":".join(WORKER_PIN[i:i + 2] for i in range(0, 64, 2)).upper()
    assert add(capsys, "pc-1", URL, "SHA256:" + colon)[0] == 0
    assert db_rows("SELECT cert_fingerprint FROM workers") == [(WORKER_PIN,)]


@pytest.mark.parametrize("fp", ["", "abc", "g" * 64, "a" * 63, "a" * 65])
def test_add_requires_a_real_pinned_fingerprint(home, capsys, fp):
    code, out, err = add(capsys, "pc-1", URL, fp)
    assert code == 2 and "fingerprint" in err and db_rows("SELECT * FROM workers") == []


def test_add_without_a_fingerprint_is_a_usage_error(home, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["worker", "add", "pc-1", "--url", URL])
    assert e.value.code == 2 and db_rows("SELECT * FROM workers") == []


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8443/v1", "https://127.5.5.5/v1", "https://localhost:8443/v1", "https://LOCALHOST/",
    "https://x.localhost/", "https://[::1]:8443/v1", "https://[::ffff:127.0.0.1]/", "https://0.0.0.0/",
    "http://192.168.1.20:8443/v1", "ftp://192.168.1.20/", "https://u:p@192.168.1.20/", "https://192.168.1.20/?q=1"])
def test_add_refuses_loopback_and_other_bad_addresses(home, capsys, url):
    code, out, err = add(capsys, "pc-1", url)
    assert code == 2 and "error" in err and db_rows("SELECT * FROM workers") == []


@pytest.mark.parametrize("wid", ["local", "Local", "PC1", "pc_1", "", "a" * 33, "pc 1", "pc.1", "../x"])
def test_add_refuses_a_malformed_worker_id(home, capsys, wid):
    code, out, err = add(capsys, wid)
    assert code == 2 and "worker name" in err and db_rows("SELECT * FROM workers") == []


@pytest.mark.parametrize("wid", ["a", "pc-1", "a" * 32, "0-9"])
def test_add_takes_a_good_worker_id(home, capsys, wid):
    assert add(capsys, wid)[0] == 0


@pytest.mark.parametrize("labels", ["sensitive", "public,sensitive", "secret", "", "public,public"])
def test_add_refuses_sensitive_and_unknown_labels(home, capsys, labels):
    code, out, err = add(capsys, "pc-1", URL, WORKER_PIN, "--labels", labels)
    assert code == 2 and db_rows("SELECT * FROM workers") == []


def test_add_twice_is_refused_and_changes_nothing(home, capsys):
    assert add(capsys)[0] == 0
    code, out, err = add(capsys, "pc-1", "https://192.168.9.9:1/x", "b" * 64)
    assert code == 2 and "already exists" in err
    assert db_rows("SELECT endpoint_url, cert_fingerprint FROM workers") == [(URL, WORKER_PIN)]


def test_add_needs_a_human_name_and_an_initialised_home(hera_home, capsys):
    assert add(capsys)[0] == 1                      # not initialised
    cli.main(["init"])
    capsys.readouterr()
    assert add(capsys, "pc-1", URL, WORKER_PIN, "--by", "rule:x")[0] == 2
    assert add(capsys, "pc-1", URL, WORKER_PIN, "--by", "human:")[0] == 2
    assert add(capsys, "pc-1", URL, WORKER_PIN, "--by", "human:connor")[0] == 0


# ---------------------------------------------------------------- list / remove

def test_list_shows_a_prefix_never_the_full_fingerprint(home, capsys):
    assert run(capsys, "worker", "list")[1].startswith("no workers")
    add(capsys, "pc-1")
    add(capsys, "pc-2", "https://192.168.1.21:8443/v1/dhca", "b" * 64)
    code, out, err = run(capsys, "worker", "list")
    assert code == 0 and WORKER_PIN[:12] in out and "b" * 12 in out
    assert WORKER_PIN not in out and "b" * 64 not in out
    code, out, err = run(capsys, "worker", "list", "--json")
    rows = json.loads(out)
    assert [r["worker_id"] for r in rows] == ["pc-1", "pc-2"]
    assert rows[0]["fingerprint_prefix"] == WORKER_PIN[:12] and WORKER_PIN not in out
    assert all("fingerprint" not in k or k == "fingerprint_prefix" for r in rows for k in r)


def seed_lease(worker_id="pc-1"):
    from hera.dhca.scheduler import record_snapshot
    c = sqlite3.connect(paths.db_path())
    c.execute("PRAGMA foreign_keys=ON")
    h = record_snapshot(c, {"workers": [], "job": {}}, 5.0)
    c.execute("INSERT INTO job_leases (job_id, task_id, worker_id, epoch, attempt_no, state, lease_nonce, "
              "snapshot_hash, granted_at) VALUES ('job-1','task-1',?,1,1,'OFFERED',?,?,6.0)",
              (worker_id, "c" * 64, h))
    c.commit()
    c.close()


def test_remove_deletes_an_unused_worker(home, capsys):
    add(capsys)
    code, out, err = run(capsys, "worker", "remove", "pc-1")
    assert code == 0 and db_rows("SELECT * FROM workers") == []
    assert run(capsys, "worker", "remove", "pc-1")[0] == 2


def test_remove_switches_off_a_worker_with_job_history(home, capsys):
    add(capsys)
    seed_lease()
    code, out, err = run(capsys, "worker", "remove", "pc-1")
    assert code == 0 and "switched off" in out
    assert db_rows("SELECT enabled FROM workers") == [(0,)]
    assert '"enabled": false' in run(capsys, "worker", "list", "--json")[1]


# ---------------------------------------------------------------- jobs

def test_jobs_list_never_shows_the_lease_nonce(home, capsys):
    assert run(capsys, "jobs", "list")[1] == "no jobs yet\n"
    add(capsys)
    seed_lease()
    code, out, err = run(capsys, "jobs", "list")
    assert code == 0 and "job-1" in out and "OFFERED" in out and "pc-1" in out and "c" * 64 not in out
    code, out, err = run(capsys, "jobs", "list", "--json", "--task", "task-1")
    assert json.loads(out)[0]["job_id"] == "job-1" and "c" * 16 not in out
    assert json.loads(run(capsys, "jobs", "list", "--json", "--task", "other")[1]) == []
    assert run(capsys, "jobs", "list", "--limit", "0")[0] == 2
    assert "running=1" in run(capsys, "worker", "list")[1]


def test_jobs_list_keeps_an_explicit_empty_task_filter(home, capsys):
    add(capsys)
    seed_lease()

    code, out, err = run(capsys, "jobs", "list", "--json", "--task", "")
    assert (code, err) == (0, "")
    assert json.loads(out) == []
    assert run(capsys, "jobs", "list", "--task", "")[1] == "no jobs yet\n"
    assert [row["job_id"] for row in json.loads(run(capsys, "jobs", "list", "--json")[1])] == ["job-1"]


# ---------------------------------------------------------------- probe (through the gateway only)

def probe_reply(worker_id="pc-1"):
    r = P.ProbeReply(worker_id=worker_id, schema_version=12, protocol_version=P.PROTOCOL_VERSION,
                     worker_program_version="0.1.0", probe_time_ms=1, probe_hash="d" * 64, os="linux",
                     arch="x86_64", sandbox_mechanism="bwrap", sandbox_ok=True, cpu_cores=8,
                     total_ram_bytes=32 * 2**30, free_ram_bytes_at_probe=16 * 2**30, backends=("cuda", "cpu"),
                     gpus=(P.GpuInfo(vendor="nvidia", vram_bytes=12 * 2**30, unified_memory=False),),
                     runtimes=(), mode="jobs")
    return P.frame(P.encode(r))


@pytest.fixture
def seams(monkeypatch, certs):
    state = {"log": [], "conn_kw": {"body": probe_reply()}, "connects": []}

    def connector(address, port, host, timeout, context):
        state["connects"].append((address, port, host))
        return FakeConn(state["log"], **state["conn_kw"])
    monkeypatch.setattr(cli, "_WORKER_SEAMS", {"resolver": lambda h, p: [LAN], "worker_connector": connector})
    os.chmod(certs["coordinator"][1], 0o600)     # W4.D: probe refuses a key other users can read
    state["args"] = ("--client-cert", certs["coordinator"][0], "--client-key", certs["coordinator"][1])
    return state


def test_probe_reports_capability_through_the_gateway(home, capsys, seams):
    add(capsys)
    code, out, err = run(capsys, "worker", "probe", "pc-1", *seams["args"])
    assert code == 0, err
    assert "linux x86_64, 8 cores, 32 GiB" in out and "nvidia (12 GiB)" in out and "bwrap" in out
    assert "claims" in out
    assert seams["connects"] == [(LAN, 8443, "pc-1.lan.invented")]
    (req,) = [e for e in seams["log"] if e[0] == "request"]
    assert req[1:3] == ("POST", "/v1/dhca") and P.unframe(req[3])[0] == P.ProbeRequest(worker_id="pc-1")
    rows = db_rows("SELECT destination, purpose, decision FROM transmissions")     # the gateway logged it
    assert rows == [("pc-1", "dhca:probe", "sent")]
    assert WORKER_PIN not in out + err


def test_probe_json_and_default_certificate_location(home, capsys, seams, certs):
    add(capsys)
    cert_dir = paths.hera_home() / "certs"
    cert_dir.mkdir()
    (cert_dir / "coordinator.crt").write_bytes(Path(certs["coordinator"][0]).read_bytes())
    (cert_dir / "coordinator.key").write_bytes(Path(certs["coordinator"][1]).read_bytes())
    os.chmod(cert_dir / "coordinator.key", 0o600)
    code, out, err = run(capsys, "worker", "probe", "pc-1", "--json")
    assert code == 0 and json.loads(out)["worker_id"] == "pc-1" and json.loads(out)["cpu_cores"] == 8


def test_probe_refuses_a_certificate_that_is_not_the_pinned_one(home, capsys, seams):
    add(capsys)
    seams["conn_kw"]["der"] = OTHER_DER
    code, out, err = run(capsys, "worker", "probe", "pc-1", *seams["args"])
    assert code == 1 and "not reached" in err and "pin" in err
    assert not [e for e in seams["log"] if e[0] == "request"]                  # nothing was sent


@pytest.mark.parametrize("timeout", ["inf", "nan", "-inf", "0", "-1"])
def test_probe_rejects_invalid_timeout_before_opening_store(capsys, monkeypatch, timeout):
    def unexpected_read():
        pytest.fail("invalid timeout opened the store")

    monkeypatch.setattr(cli, "_open_db", unexpected_read)
    code, out, err = run(capsys, "worker", "probe", "pc-1", f"--timeout={timeout}")
    assert (code, out) == (2, "")
    assert "--timeout must be finite and above 0" in err


@pytest.mark.parametrize("timeout", ["inf", "nan", "-inf", "0", "-1"])
def test_pair_rejects_invalid_timeout_before_processing_pairing_line(capsys, monkeypatch, timeout):
    from hera.dhca import pairing

    def unexpected_access(*args, **kwargs):
        pytest.fail("invalid timeout reached pairing data or the store")

    monkeypatch.setattr(pairing, "parse_line", unexpected_access)
    monkeypatch.setattr(cli, "_open_db", unexpected_access)
    code, out, err = run(capsys, "pair", "pc-1", "invented-line", f"--timeout={timeout}")
    assert (code, out) == (2, "")
    assert "--timeout must be finite and above 0" in err


def test_probe_failures_are_plain_errors(home, capsys, seams):
    assert run(capsys, "worker", "probe", "nope", *seams["args"])[0] == 2
    add(capsys)
    assert run(capsys, "worker", "probe", "pc-1")[0] == 2                         # no client certificate yet
    seams["conn_kw"]["status"] = 500
    assert run(capsys, "worker", "probe", "pc-1", *seams["args"])[0] == 1
    seams["conn_kw"].update(status=200, body=b"garbage")
    assert "not understood" in run(capsys, "worker", "probe", "pc-1", *seams["args"])[2]
    seams["conn_kw"]["body"] = probe_reply("pc-2")
    assert "did not match" in run(capsys, "worker", "probe", "pc-1", *seams["args"])[2]
    seams["conn_kw"]["connect_error"] = ConnectionRefusedError()
    assert run(capsys, "worker", "probe", "pc-1", *seams["args"])[0] == 1


def test_probe_of_a_disabled_worker_is_refused(home, capsys, seams):
    add(capsys)
    seed_lease()
    run(capsys, "worker", "remove", "pc-1")
    assert run(capsys, "worker", "probe", "pc-1", *seams["args"])[0] == 2 and not seams["connects"]


# ---------------------------------------------------------------- sim

def test_sim_defaults_are_seeded_and_plain(capsys):
    code, out, err = run(capsys, "sim")
    assert code == 0 and "simulated" in out and "fastest:" in out
    for name in ("control", "speed_gap", "flaky_worker", "straggler", "sleeping_laptop"):
        assert name in out
    assert run(capsys, "sim")[1] == out                                           # same seed, same text


def test_sim_one_scenario_json_list_and_errors(capsys):
    code, out, err = run(capsys, "sim", "--scenario", "control", "--seed", "3", "--json")
    (o,) = json.loads(out)
    assert code == 0 and o["scenario"] == "control" and o["seed"] == 3 and set(o["policies"]) >= {"tuple_rank"}
    assert "control" in run(capsys, "sim", "--list")[1]
    assert run(capsys, "sim", "--scenario", "nope")[0] == 2


def test_sim_list_json_reports_catalog_without_running_scenarios(capsys, monkeypatch):
    from hera.dhca import sim

    def unexpected_simulation(*args, **kwargs):
        pytest.fail("listing scenarios ran a simulation")

    monkeypatch.setattr(sim, "simulate", unexpected_simulation)
    code, out, err = run(capsys, "sim", "--list", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == [{"scenario": item.name, "description": item.description}
                               for item in sim.SCENARIOS.values()]


# ---------------------------------------------------------------- trust fields and secrets

def test_every_command_has_plain_help(capsys):
    for argv in (["worker"], ["worker", "add"], ["worker", "list"], ["worker", "probe"], ["worker", "remove"],
                 ["jobs"], ["jobs", "list"], ["sim"]):
        with pytest.raises(SystemExit) as e:
            cli.main([*argv, "--help"])
        assert e.value.code == 0
        assert len(capsys.readouterr().out) > 80


WRITE = re.compile(r"(INSERT\s+(OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+workers\b", re.I)


def test_only_the_worker_cli_writes_trust_fields():
    """The `workers` table holds the address, pin, labels and enabled flag: no module but cli.py writes it."""
    writers = sorted(p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py")
                     if WRITE.search(re.sub(r"\s+", " ", p.read_text(encoding="utf-8"))))
    assert writers == ["cli.py"]
    # the matcher does see a write when there is one
    assert WRITE.search("conn.execute('UPDATE  workers SET enabled=0')") and WRITE.search("INSERT OR REPLACE INTO workers")


def test_cli_imports_no_network_module():
    from test_network_isolation import banned_imports
    import ast
    assert banned_imports(ast.parse((SRC / "cli.py").read_text(encoding="utf-8"))) == []
