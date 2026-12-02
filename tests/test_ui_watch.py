"""UX-T03: `hera watch` and the pure frame renderer (invented data)."""
import io
import json
import os
import sqlite3
from argparse import Namespace

import pytest

from hera import cli, paths
from hera.ui import readonly, render, views, watch
from ui_fixtures import build


class Out(io.StringIO):
    def __init__(self, tty=False):
        super().__init__()
        self.tty = tty

    def isatty(self):
        return self.tty


def ns(**kw):
    d = dict(interval=2.0, once=False, plain=False)
    d.update(kw)
    return Namespace(**d)


def big(**over):
    base = dict(
        overview=views.Overview(3, 1.5, 2, 1, True, None),
        task=views.TaskView("t-1", "passed", tuple(views.TaskEvent(i, 1.0, "kind%d" % i, "{}") for i in range(1, 16))),
        jobs=tuple(views.JobLease(f"job-{i}", "t-1", "pc-1", "OFFERED", 1, 1, 1.0) for i in range(8)),
        workers=(views.WorkerRow("pc-1", "https://x.invented:1", "ab" * 6, ("public",), True, 1),),
        dacp_jobs=(), dacp_rounds=(),
        experiments=tuple(views.ExperimentRow(f"exp-{i}", "group", None, 1.0, False, "created") for i in range(8)))
    base.update(over)
    return base


def test_frame_is_cut_to_width_and_height():
    lines = render.frame(big(), width=30, height=12)
    assert len(lines) == 12 and all(len(x) <= 30 for x in lines)
    assert lines[-1].startswith("... ") and lines[-1].endswith(" more lines")
    full = render.frame(big(), width=200, height=1000)
    assert len(full) > 12 and not any(x.startswith("... ") for x in full)
    n = int(lines[-1].split()[1])
    assert n == len(full) - 11
    # section order, newest 10 events, limits of 5
    titles = [x for x in full if x.startswith("== ")]
    assert [t.split()[1] for t in titles] == ["overview", "task", "jobs", "workers", "experiments"]
    assert sum(1 for x in full if x.startswith("[")) == 10 and "[15]" in " ".join(full) and "[5]" not in " ".join(full)
    assert sum(1 for x in full if x.lstrip().startswith("job-")) == 5
    assert sum(1 for x in full if x.lstrip().startswith("exp-")) == 5


def test_dacp_section_only_when_present():
    rounds = tuple(views.DacpRound(0, i, "TRAINING", "", (views.DacpSlot(0, 1, "pc-1", "LEASED", ""),))
                   for i in range(7))
    jobs = (views.DacpJob("j" * 36, "running", "t-1", None, (("TRAINING", 7),)),)
    with_d = render.frame(big(dacp_jobs=jobs, dacp_rounds=rounds), width=200, height=1000)
    assert any(x.startswith("== dacp") for x in with_d)
    assert sum(1 for x in with_d if x.lstrip().startswith("round ")) == 5
    assert not any(x.startswith("== dacp") for x in render.frame(big(), width=200, height=1000))


def test_control_characters_are_neutralised():
    evil = "pc\x1b[31m-1\x07\n\x9b"
    v = big(workers=(views.WorkerRow(evil, "u\x1b]0;x", "ab", ("l\x1b[2J",), True, 0),),
            task=views.TaskView("t\x1b[1m", "p\x00", (views.TaskEvent(1, 1.0, "k\x1b[0m", "{}"),)))
    lines = render.frame(v, width=200, height=1000)
    text = "\n".join(lines)
    assert "\x1b" not in text and "\x07" not in text and "\x00" not in text and "\x9b" not in text
    assert "pc?[31m-1" in text
    assert all("\n" not in x for x in lines)


@pytest.fixture
def home(hera_home, monkeypatch):
    build(monkeypatch)
    return hera_home


def run(args, *, out=None, sleep=None, size=lambda: os.terminal_size((100, 40)), now=lambda: 1_700_000_000.0):
    out = out if out is not None else Out()
    code = watch.run(args, out=out, sleep=sleep or (lambda s: None), now=now, size=size)
    return code, out.getvalue()


def test_once_plain_prints_one_frame_and_exits_zero(home):
    code, text = run(ns(once=True, plain=True))
    assert code == 0 and "== overview" in text and "pc-1" in text and "t-1" in text
    assert text.count("== overview") == 1 and text.rstrip("\n").endswith("-" * 100)
    assert "\x1b" not in text


def test_terminal_mode_writes_the_clear_sequence_and_plain_mode_does_not(home, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    code, text = run(ns(once=True), out=Out(tty=True))
    assert code == 0 and text.startswith("\x1b[H\x1b[2J") and text.count("\x1b") == 2
    for kw, env in ((dict(plain=True), None), (dict(), ("TERM", "dumb")), (dict(), ("NO_COLOR", "1"))):
        if env:
            monkeypatch.setenv(*env)
        code, text = run(ns(once=True, **kw), out=Out(tty=True))
        assert "\x1b" not in text, (kw, env)
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR", raising=False)
    code, text = run(ns(once=True), out=Out(tty=False))
    assert "\x1b" not in text


@pytest.mark.parametrize("bad", [0, 0.5, 3601])
def test_interval_bounds(home, bad, capsys):
    assert run(ns(interval=bad, once=True))[0] == 2
    assert "interval" in capsys.readouterr().err
    assert run(ns(interval=1, once=True))[0] == 0 and run(ns(interval=3600, once=True))[0] == 0


def test_interval_bounds_through_the_cli(home, capsys):
    assert cli.main(["watch", "--interval", "0", "--once"]) == 2
    assert cli.main(["watch", "--interval", "3601", "--once"]) == 2
    assert cli.main(["watch", "--once", "--plain"]) == 0
    assert "== overview" in capsys.readouterr().out


def test_loop_opens_and_closes_a_connection_per_frame(home, monkeypatch):
    events = []
    real = readonly.open_readonly

    class Spy:
        def __init__(self, c):
            self._c = c
            events.append("open")

        def close(self):
            events.append("close")
            self._c.close()

        def __getattr__(self, n):
            return getattr(self._c, n)

    monkeypatch.setattr(readonly, "open_readonly", lambda *a, **k: Spy(real(*a, **k)))
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 3:
            raise KeyboardInterrupt

    out = Out()
    code, text = run(ns(plain=True, interval=5), out=out, sleep=sleep)
    assert code == 0 and sleeps == [5, 5, 5]
    assert events == ["open", "close"] * 3 and text.count("== overview") == 3


def test_missing_database_exits_3_without_creating_it(hera_home, capsys):
    assert not paths.db_path().exists()
    code, text = run(ns(once=True, plain=True))
    assert code == 3 and text == "" and not paths.db_path().exists()
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "hera init" in err


def test_schema_mismatch_exits_3(hera_home, capsys):
    from hera.store import db
    db.connect(paths.db_path()).close()
    c = sqlite3.connect(str(paths.db_path()))
    c.execute(f"PRAGMA user_version={db.SCHEMA_VERSION - 1}")
    c.close()
    assert run(ns(once=True, plain=True))[0] == 3
    assert capsys.readouterr().err.count("\n") == 1


def test_watch_never_writes_to_the_store(home):
    before = open(paths.db_path(), "rb").read()
    run(ns(once=True, plain=True))
    assert open(paths.db_path(), "rb").read() == before
