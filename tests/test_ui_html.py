"""UX-T04: the static HTML report (invented data; hostile strings must come out escaped)."""
import os
import re
import sqlite3
import sys
import time
from contextlib import closing

import pytest

from hera import cli, paths
from hera.ui import html as H
from hera.ui import readonly, views
from ui_fixtures import build

HOSTILE_TASK = "<script>alert(1)</script>"
HOSTILE_URL = 'https://" onmouseover="x'
FORBIDDEN = ("<script", "javascript:", "onerror", "onload", "http://", "https://")
CSP = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'


def sample(**over):
    v = dict(
        overview=views.Overview(3, 1.5, 2, 1, True, None),
        task=views.TaskView(HOSTILE_TASK, "passed", (views.TaskEvent(1, 1.0, "<b>kind</b>", "{}"),)),
        jobs=(views.JobLease("job-1", HOSTILE_TASK, "pc-1", "OFFERED", 1, 1, 6.0),),
        workers=(views.WorkerRow("pc-1", HOSTILE_URL, "ab" * 6, ("public",), True, 1),),
        dacp_jobs=(), dacp_rounds=(),
        experiments=(views.ExperimentRow("exp-1", "group", "<i>t</i>:x", 1.0, True, "created"),))
    v.update(over)
    return v


def test_hostile_strings_are_escaped():
    doc = H.render(sample(), generated_at=1_700_000_000.0)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in doc
    assert "&quot; onmouseover=&quot;x" in doc and '" onmouseover="' not in doc
    assert "&lt;b&gt;kind&lt;/b&gt;" in doc and "<b>" not in doc and "<i>" not in doc
    low = doc.lower()
    for bad in FORBIDDEN:
        assert bad not in low, bad


def test_control_characters_become_question_marks():
    doc = H.render(sample(task=views.TaskView("t\x1b[31m\n", None, ())), generated_at=0.0)
    assert "\x1b" not in doc and "t?[31m?" in doc


def test_document_has_csp_and_no_external_reference():
    doc = H.render(sample(), generated_at=1_700_000_000.0)
    assert doc.startswith("<!doctype html>") and '<meta charset="utf-8">' in doc and CSP in doc
    assert doc.count("<style>") == 1
    low = doc.lower()
    for bad in ("<script", "<link", "<img", "<iframe", "<object", "<embed", "src=", "url(", "@import"):
        assert bad not in low, bad
    for href in re.findall(r'href="([^"]*)"', doc):
        assert href.startswith("#"), href


def test_svg_contains_only_digits_in_points():
    svg = H.svg_line([(0, 5), (1, -3), (2, 1_000_000)])
    pts = re.search(r'points="([^"]*)"', svg).group(1)
    assert re.fullmatch(r"\d+,\d+( \d+,\d+)*", pts)
    assert svg.startswith("<svg") and "<script" not in svg
    for xy in pts.split():
        x, y = map(int, xy.split(","))
        assert 0 <= x <= 600 and 0 <= y <= 160
    assert 'points=""' in H.svg_line([])
    assert re.fullmatch(r"\d+,\d+", re.search(r'points="([^"]*)"', H.svg_line([(4, 4)])).group(1))
    with pytest.raises(TypeError):
        H.svg_line([(1, "<x>")])
    with pytest.raises(TypeError):
        H.svg_line([(1.5, 2)])


def test_dacp_chart_is_drawn_per_job():
    job = views.DacpJob("j" * 36, "running", "t", 1, (("COMMITTED", 2),))
    rounds = tuple(views.DacpRound(0, i, "COMMITTED", "", (views.DacpSlot(0, 1, "pc-1", "ACCEPTED", "", 900_000 - i),
                                                           views.DacpSlot(1, 1, None, "DROPPED", "", None)))
                   for i in range(3))
    doc = H.render(sample(dacp_jobs=(job,), dacp_rounds=rounds), generated_at=0.0)
    assert doc.count("<svg") == 1 and "<polyline" in doc
    assert "<svg" not in H.render(sample(), generated_at=0.0)


def test_rows_are_cut_at_500_with_a_note():
    many = tuple(views.ExperimentRow(f"exp-{i}", "group", None, 1.0, False, "created") for i in range(520))
    doc = H.render(sample(experiments=many), generated_at=0.0)
    assert doc.count("<td>exp-") == 500 and "cut at 500 rows" in doc
    assert "cut at" not in H.render(sample(), generated_at=0.0)


@pytest.mark.parametrize(("job_count", "first_disappears"), [(2, False), (4, False), (4, True)])
def test_archive_report_limits_job_details(home, monkeypatch, job_count, first_disappears):
    monkeypatch.setattr(H, "ROW_LIMIT", 2)
    jobs = tuple(views.DacpJob(f"archive-{n}", "complete", None, None, ()) for n in range(job_count))
    listed = []
    expanded = []

    def job_list(conn, *, limit=None):
        listed.append(limit)
        return jobs[:limit]

    def job_detail(conn, job_id):
        expanded.append(job_id)
        if first_disappears and job_id == jobs[0].job_id:
            return None
        return views.DacpDetail(job_id, "complete", None, None, (), (), 0, 0, None, (), ())

    monkeypatch.setattr(views, "dacp_jobs", job_list)
    monkeypatch.setattr(views, "dacp_detail", job_detail)
    conn = readonly.open_readonly()
    try:
        doc = H.render(H.collect_all(conn), generated_at=0.0)
    finally:
        conn.close()

    assert listed == [3]
    assert expanded == ["archive-0", "archive-1"]
    assert ("archive-0" in doc) is not first_disappears
    assert "archive-1" in doc and "archive-2" not in doc and "archive-3" not in doc
    assert ("older DACP jobs omitted" in doc) is (job_count > 2)


def test_empty_store_renders_a_valid_document(hera_home):
    assert cli.main(["init"]) == 0
    conn = readonly.open_readonly()
    try:
        data = H.collect_all(conn)
    finally:
        conn.close()
    doc = H.render(data, generated_at=0.0)
    assert doc.startswith("<!doctype html>") and doc.rstrip().endswith("</html>")
    assert doc.count("<table") == doc.count("</table>") and doc.count("<section") == doc.count("</section>")


@pytest.fixture
def home(hera_home, monkeypatch):
    build(monkeypatch, hostile=HOSTILE_TASK)
    c = sqlite3.connect(paths.db_path())
    c.execute("INSERT INTO workers(worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, enabled, "
              "added_by, added_at) VALUES ('pc-2', 'n', ?, ?, '[]', 1, 'human:x', 1.0)", (HOSTILE_URL, "cd" * 32))
    c.commit()
    c.close()
    return hera_home


def test_cli_writes_a_report_from_a_real_store(home, capsys):
    capsys.readouterr()
    assert cli.main(["report", "--html", "r.html"]) == 0
    out = capsys.readouterr().out.strip()
    target = home / "reports" / "r.html"
    assert out == str(target) and os.path.isabs(out) and target.exists()
    doc = target.read_text(encoding="utf-8")
    low = doc.lower()
    assert "&lt;script&gt;" in doc and "pc-2" in doc
    for bad in FORBIDDEN:
        assert bad not in low, bad


def test_html_snapshot_keeps_one_read_view_during_a_concurrent_commit(home, monkeypatch):
    with closing(sqlite3.connect(paths.db_path())) as writer, writer:
        writer.execute("CREATE TABLE report_fixture(state TEXT NOT NULL)")
        writer.execute("INSERT INTO report_fixture VALUES ('before')")

    collect_all = H.collect_all

    def collect_with_interleaved_write(conn):
        assert conn.execute("SELECT state FROM report_fixture").fetchone()[0] == "before"
        with closing(sqlite3.connect(paths.db_path())) as writer, writer:
            writer.execute("UPDATE report_fixture SET state = 'after'")
        assert conn.execute("SELECT state FROM report_fixture").fetchone()[0] == "before"
        return collect_all(conn)

    monkeypatch.setattr(H, "collect_all", collect_with_interleaved_write)
    assert cli.main(["report", "--html", "snapshot.html"]) == 0
    assert (home / "reports" / "snapshot.html").is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_file_mode_is_0600_and_existing_file_needs_force(home, capsys):
    assert cli.main(["report", "--html", "r.html"]) == 0
    target = home / "reports" / "r.html"
    assert target.stat().st_mode & 0o777 == 0o600
    capsys.readouterr()
    target.write_text("old")
    assert cli.main(["report", "--html", "r.html"]) == 2
    assert target.read_text() == "old" and "--force" in capsys.readouterr().err
    assert cli.main(["report", "--html", "r.html", "--force"]) == 0
    assert target.read_text() != "old" and target.stat().st_mode & 0o777 == 0o600


def test_html_force_keeps_previous_report_when_staged_write_fails(home, tmp_path, capsys, monkeypatch):
    target = tmp_path / "report.html"
    target.write_text("previous complete report")

    def failed_sync(_fd):
        raise OSError("invented write failure")

    monkeypatch.setattr(os, "fsync", failed_sync)
    capsys.readouterr()
    assert cli.main(["report", "--html", str(target), "--force"]) == 2
    assert target.read_text() == "previous complete report"
    assert list(tmp_path.glob(".hera-report-*")) == []
    assert "cannot write HTML report" in capsys.readouterr().err


def test_html_default_preserves_a_destination_created_during_render(home, tmp_path, capsys, monkeypatch):
    target = tmp_path / "report.html"
    render = H.render

    def competing_report(*args, **kwargs):
        target.write_text("a different report")
        return render(*args, **kwargs)

    monkeypatch.setattr(H, "render", competing_report)
    capsys.readouterr()
    assert cli.main(["report", "--html", str(target)]) == 2
    assert target.read_text() == "a different report"
    assert list(tmp_path.glob(".hera-report-*")) == []
    assert "--force" in capsys.readouterr().err


def test_a_path_with_a_directory_is_used_as_given(home, tmp_path, capsys):
    d = tmp_path / "out"
    d.mkdir()
    assert cli.main(["report", "--html", str(d / "x.html")]) == 0
    assert (d / "x.html").exists() and not (home / "reports").exists()
    assert cli.main(["report", "--html", str(tmp_path / "missing" / "x.html")]) == 2


def test_default_report_destination_handles_directory_collision(home, monkeypatch, capsys):
    from hera.ui import readonly

    reports = home / "reports"
    reports.write_text("existing unrelated file")

    def unexpected_store_open():
        pytest.fail("report opened the store for an unusable destination")

    monkeypatch.setattr(readonly, "open_readonly", unexpected_store_open)
    capsys.readouterr()
    assert cli.main(["report", "--html", "r.html"]) == 2
    assert reports.read_text() == "existing unrelated file"
    assert "could not create the HTML reports folder" in capsys.readouterr().err

@pytest.mark.parametrize(("options", "included"), [
    (["--task", "task-selected"], {"old-attempt", "new-attempt"}),
    (["--since", "2026-11-01"], {"new-attempt", "other-attempt"}),
    (["--task", "task-selected", "--since", "2026-11-01"], {"new-attempt"}),
    (["--task", "task-missing"], set()),
    (["--task", ""], set()),
])
def test_filtered_html_report_only_includes_scoped_attempts(home, tmp_path, capsys, monkeypatch, options, included):
    cutoff = time.mktime(time.strptime("2026-11-01", "%Y-%m-%d"))
    markers = {"old-attempt", "new-attempt", "other-attempt", "running-attempt"}
    with sqlite3.connect(paths.db_path()) as conn:
        conn.executemany(
            "INSERT INTO attempts(id,task_id,seq,status,started_at,summary) VALUES(?,?,?,?,?,?)",
            [("old-attempt", "task-selected", 1, "submitted", cutoff - 1, "private-summary-canary"),
             ("new-attempt", "task-selected", 2, "submitted", cutoff, "private-summary-canary"),
             ("other-attempt", "other-task", 1, "submitted", cutoff + 1, "private-summary-canary"),
             ("running-attempt", "task-selected", 3, "running", cutoff + 2, "private-summary-canary")],
        )

    def unexpected_global_read(_conn):
        pytest.fail("scoped report read the global dashboard")

    monkeypatch.setattr(H, "collect_all", unexpected_global_read)
    target = tmp_path / "report.html"
    assert cli.main(["report", "--html", str(target), *options]) == 0
    doc = target.read_text()
    assert {name for name in markers if name in doc} == included
    assert "private-summary-canary" not in doc and "pc-2" not in doc and "job-1" not in doc
    assert all(f'id="{section}"' not in doc for section in ("overview", "workers", "jobs", "experiments", "dacp"))
    assert CSP in doc
    assert cli.main(["report", "--html", str(target), *options]) == 2
    assert target.read_text() == doc
    assert "--force" in capsys.readouterr().err


@pytest.mark.parametrize("date", ["not-a-date", "2026-2-01", "2026-02-1", "2026-02-29"])
def test_filtered_html_invalid_date_does_not_touch_destination(home, tmp_path, capsys, monkeypatch, date):
    def unexpected_read():
        pytest.fail("invalid date opened the report store")

    monkeypatch.setattr(readonly, "open_readonly", unexpected_read)
    target = tmp_path / "existing.html"
    target.write_text("existing content")
    assert cli.main(["report", "--html", str(target), "--force", "--since", date]) == 2
    assert target.read_text() == "existing content"
    assert "--since must be a date" in capsys.readouterr().err


def test_report_rejects_conflicting_output_formats_before_writing(home, tmp_path, capsys):
    target = tmp_path / "report.html"
    target.write_text("previous report")
    capsys.readouterr()
    with pytest.raises(SystemExit) as failure:
        cli.main(["report", "--json", "--html", str(target), "--force"])
    assert failure.value.code == 2
    output = capsys.readouterr()
    assert not output.out and "--html" in output.err and "--json" in output.err
    assert target.read_text() == "previous report"


@pytest.mark.parametrize("options", [[], ["--json"], ["--html", ""]])
def test_report_force_requires_html_before_reading_store(capsys, monkeypatch, options):
    def unexpected_read():
        pytest.fail("invalid output options opened the store")

    monkeypatch.setattr(cli, "_open_db", unexpected_read)
    assert cli.main(["report", "--force", *options]) == 2
    output = capsys.readouterr()
    assert not output.out and "--force requires --html" in output.err


def test_empty_html_destination_never_falls_back_to_stdout(capsys, monkeypatch):
    def unexpected_read():
        pytest.fail("an explicit empty destination opened the report store")

    monkeypatch.setattr(cli, "_open_db", unexpected_read)
    monkeypatch.setattr(readonly, "open_readonly", unexpected_read)
    assert cli.main(["report", "--html", ""]) == 2
    out, err = capsys.readouterr()
    assert not out
    assert "--html requires a nonempty destination" in err


def test_report_text_output_unchanged_without_html(hera_home, capsys):
    from hera import report
    assert cli.main(["init"]) == 0
    capsys.readouterr()
    assert cli.main(["report"]) == 0
    assert capsys.readouterr().out == report.render_summary(report.summary([])) + "\n"
    assert not (hera_home / "reports").exists()


def test_html_module_starts_no_server_and_has_no_network_import():
    src = open(H.__file__, encoding="utf-8").read()
    assert "http.server" not in src and "socket" not in src and "<script" not in src


def test_report_without_force_opens_new_file_exclusively(hera_home, tmp_path, monkeypatch, capsys):
    import os

    from hera.ui import html

    assert cli.main(["init"]) == 0
    target = tmp_path / "report.html"
    render = html.render

    def publish_concurrent_report(*args, **kwargs):
        target.write_text("other process's report", encoding="utf-8")
        return render(*args, **kwargs)

    monkeypatch.setattr(html, "render", publish_concurrent_report)
    assert cli.main(["report", "--html", os.fspath(target)]) == 2
    assert target.read_text(encoding="utf-8") == "other process's report"
    assert "--force" in capsys.readouterr().err
