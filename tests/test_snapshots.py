"""W1.5 config and report snapshots in the artifact store (docs/ARTIFACTS.md section 10, 19-20). Invented data."""
import dataclasses

import pytest

from hera import cli, config, report
from hera.artifacts import LocalArtifactStore, index
from hera.store import db
from hera.types import RepoClass

from test_report import world  # noqa: F401  (module-scoped fixture with real attempts)

MARKER = "ENVVALUE-7f3a9c1e-unique"

TOML = """
[budget]
per_task_usd = 2.0
[prices]
as_of = "2026-01-01"
[prices.tiers.default]
input = 1.0
output = 2.0
[models]
default = "toy-model-1"
api_key = "fake-key-should-not-appear"
[providers.toy]
kind = "openai_compat"
url = "http://127.0.0.1:9/v1"
model = "toy-1"
key_env = "TOY_KEY_ENV"
[providers.toy.extra_headers]
x-api-key = "fake-header-secret"
x-team = "t1"
"""


def _cfg(tmp_path, text=TOML):
    p = tmp_path / "hera.toml"
    p.write_text(text, encoding="utf-8")
    return config.load(p)


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


def test_identical_configs_one_identifier_different_configs_differ(tmp_path, store, c):
    a = config.snapshot(c, store, _cfg(tmp_path))
    b = config.snapshot(c, store, _cfg(tmp_path))
    other = config.snapshot(c, store, _cfg(tmp_path, TOML.replace("per_task_usd = 2.0", "per_task_usd = 2.5")))
    assert a == b and a != other
    assert len(c.execute("SELECT hash FROM artifacts WHERE kind='config'").fetchall()) == 2
    assert len(index.pins(c, a)) == 1                      # second call did not pin again
    raw = store.get(a)
    assert raw == config.snapshot_bytes(_cfg(tmp_path))
    assert b" " not in raw and not raw.endswith(b"\n")     # fixed separators


def test_snapshot_has_no_environment_values_and_no_key_like_fields(tmp_path, store, c, monkeypatch):
    monkeypatch.setenv("TOY_KEY_ENV", MARKER)
    h = config.snapshot(c, store, _cfg(tmp_path))
    text = store.get(h).decode()
    for needle in (MARKER, "fake-key-should-not-appear", "fake-header-secret", "TOY_KEY_ENV",
                   "api_key", "x-api-key", "key_env"):
        assert needle not in text
    assert "x-team" in text and "toy-1" in text           # the ordinary fields are there


def test_config_row_kind_label_pin_and_restricted_repo_classes(tmp_path, store, c):
    h = config.snapshot(c, store, _cfg(tmp_path))
    row = index.get(c, h)
    assert (row["kind"], row["label"], row["origin"]) == ("config", "public", "local:config")
    assert [p[:2] for p in index.pins(c, h)] == [("config-snapshot", "rule:config")]
    h2 = config.snapshot(c, store, _cfg(tmp_path, TOML + "\n[recovery]\nmax_turns = 7\n"),
                         repo_classes=[RepoClass.PUBLIC, RepoClass.PROPRIETARY])
    assert index.label_of(c, h2) == RepoClass.PROPRIETARY


def test_report_snapshot_is_byte_identical_to_cli_output(world, store, capsys):  # noqa: F811
    assert cli.main(["report", "--json"]) == 0
    printed = capsys.readouterr().out.encode()
    h = report.snapshot(world.conn, store)
    assert store.get(h) == printed
    import hashlib
    assert h == hashlib.sha256(printed).hexdigest()
    row = index.get(world.conn, h)
    assert (row["kind"], row["label"], row["origin"]) == ("evaluation", "sensitive", "local:report")
    assert [p[:2] for p in index.pins(world.conn, h)] == [("report", "rule:report")]
    assert report.snapshot(world.conn, store) == h         # again: same id, still one pin
    assert len(index.pins(world.conn, h)) == 1
    assert cli.main(["report", "--task", "toyb", "--json"]) == 0
    assert store.get(report.snapshot(world.conn, store, task_id="toyb")) == capsys.readouterr().out.encode()
