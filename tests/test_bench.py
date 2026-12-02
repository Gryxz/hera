"""RS-T01: `hera bench` (standard library only; sizes are shrunk by _UNIT_DIVISOR in these tests)."""
import json
import re
import socket
import sys
import tempfile

import pytest

from hera import bench, cli


class Clock:
    """Advances one second per call."""
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


@pytest.fixture(autouse=True)
def small(monkeypatch):
    monkeypatch.setattr(bench, "_UNIT_DIVISOR", 64)


def test_every_benchmark_returns_positive_integer_fields():
    res = bench.run(list(bench.NAMES), clock=Clock())
    assert set(res) == set(bench.NAMES)
    for name, fields in res.items():
        assert fields, name
        for k, v in fields.items():
            assert type(v) is int and v >= 0, (name, k, v)
        if not fields.get("skipped"):
            assert fields["micros"] == 1_000_000 and all(v > 0 for v in fields.values()), (name, fields)
    assert res["sha256"]["bytes"] == (64 << 20) // 64
    assert res["manifest"]["items"] == 20000 // 64
    assert res["store_put"]["bytes"] == (64 << 20) // 64


def test_scale_multiplies_the_sizes():
    res = bench.run(["sha256", "manifest"], size_scale=4, clock=Clock())
    assert res["sha256"]["bytes"] == 4 * (64 << 20) // 64 and res["manifest"]["items"] == 4 * 20000 // 64


def test_bench_opens_no_socket(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("socket used")
    monkeypatch.setattr(socket, "socket", boom)
    bench.run(list(bench.NAMES), clock=Clock())


def test_bench_leaves_no_file_behind(tmp_path, monkeypatch, hera_home):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = sorted(p.name for p in hera_home.rglob("*"))
    bench.run(list(bench.NAMES), clock=Clock())
    assert list(scratch.iterdir()) == []
    assert sorted(p.name for p in hera_home.rglob("*")) == before


def test_only_filters_and_unknown_name_exits_2(capsys, hera_home):
    assert cli.main(["bench", "--only", "sha256"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("sha256") and "manifest" not in out and out.count("\n") == 1
    assert cli.main(["bench", "--only", "nope"]) == 2
    assert "nope" in capsys.readouterr().err
    assert cli.main(["bench", "--scale", "0"]) == 2
    assert cli.main(["bench", "--scale", "65"]) == 2


def test_json_output_parses(capsys, hera_home):
    assert cli.main(["bench", "--only", "sha256", "--only", "manifest", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert set(doc) == {"sha256", "manifest"}
    assert all(type(v) is int for f in doc.values() for v in f.values())


def test_text_lines_use_integer_rates(capsys, hera_home):
    assert cli.main(["bench", "--only", "sha256", "--only", "manifest"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert re.fullmatch(r"sha256: \d+ MB/s", lines[0]) and re.fullmatch(r"manifest: \d+ items/s", lines[1])


def test_aggregate_is_skipped_cleanly_when_the_module_is_absent(monkeypatch):
    monkeypatch.setitem(sys.modules, "hera.dacp.aggregate", None)     # makes the import raise ImportError
    res = bench.run(["aggregate"], clock=Clock())
    assert res == {"aggregate": {"skipped": 1}}


def test_scan_is_skipped_cleanly_when_seeds_are_absent(monkeypatch):
    monkeypatch.setitem(sys.modules, "hera.dacp.seeds", None)
    assert bench.run(["scan"], clock=Clock()) == {"scan": {"skipped": 1}}
