# HERA: TUI, GUI and Rust decisions

Written 2026-12-01 against snapshot `26d0d50`, branch `dacp-design`. Design only. Three decision records in the
D1 to D5 style of `docs/DHCA-v2.md`, then tickets in the format of [DACP-TASKS.md](DACP-TASKS.md).

**Priority.** Every ticket here comes after the DACP tickets (T01 to T36). None of them blocks DACP, and none may be
started while an earlier unblocked DACP ticket is open.

"Unverified" marks what could not be checked from this repository. "Measured here" means a stdlib snippet run once in
the design container (Python 3.13, x86_64, 2 cores), not on the owner's hardware.

## What exists today

`src/hera/cli.py` is 2,832 lines with 79 top-level functions. `main` builds one argparse tree and dispatches with a
chain of `if a.cmd == ...` (`cli.py:184-211`). 59 leaf commands in 24 groups:

| Group (line) | Leaf commands | Kind |
|---|---|---|
| `init` (43), `status` (44), `doctor` (45), `report` (138), `sim` (2685) | 5 | read or set-up |
| `verify` (52), `checks freeze` (65), `run` (76) | 3 | the task path |
| `summary` (92) | `import show approve reject list` | human approval |
| `task` (111) | `status continue judge` | |
| `dispute` (129) | `list resolve` | human decision |
| `providers` (142) | `list check` | |
| `host` (150) | `status start stop reset runtimes check` | local model server |
| `probe` (163) | `api local` | |
| `setup` (182, `setup_wizard.add_parser`) | 1 | wizard |
| `artifact` (1463) | `put get ls verify gc` | |
| `dataset` (1594) | `build show` | |
| `decisions` (1688) | `export show` | |
| `exp` (1775) | `list show lineage promote rollback` | human or rule decision |
| `tool` (1997) | `draft import show approve reject list` | human approval |
| `worker` (2224) | `add list probe remove pair` | |
| `pair` (2539), `jobs list` (2649) | 2 | |
| `model` (2739) | `add list remove` | |

Facts that bind any interface:
- 9 commands already take `--json`. Queries and printing are mixed inside the command functions; there is no shared
  read layer.
- The store is SQLite in WAL mode (`store/db.py:42`), so a second process can read while `hera run` writes.
- Rule 1: the core has `dependencies = []` (`pyproject.toml`). Rule 3: the only listener is `worker/server.py`
  (`tests/test_network_isolation.py:11-13`). Rule 5: no model, and no interface, in the privacy or verdict path.
- Approvals are deliberate human acts recorded with `--by human:<name>` (`summary approve`, `tool approve`,
  `exp promote`, `dispute resolve`). An interface must not make them easier to do by accident.
- CI has an experimental native-Windows job (`.github/workflows`, `windows-experimental`) that runs `pytest -m
  portable` (`pyproject.toml` markers). Sandboxed work is refused on native Windows; reading the store is not.

---

## DR-UX1: a terminal interface for `hera`

| Option | Rule 1 | Platforms | What it gives | Cost and risk |
|---|---|---|---|---|
| A. Nothing new | Fits | All | Today's commands | None. Following a run means re-running `hera task status` |
| **B. Read-only `hera watch`: a shared view layer plus a plain ANSI renderer** (clear and reprint; no key handling; Ctrl-C to quit) | Fits (stdlib) | macOS, Linux, WSL2; native Windows where the terminal honours ANSI | One live screen: tasks, events, jobs, workers, spend, experiments, later DACP rounds | Small. The real work is extracting queries out of `cli.py`, which every later interface needs anyway |
| C. stdlib `curses` full-screen TUI | Fits | Not native Windows: the `curses` module is not shipped there (a third-party `windows-curses` exists) | Panes, scrolling, keys | Medium. Needs an import guard and a second code path for Windows; terminal handling is hard to test deterministically |
| D. Textual or Rich as an optional extra `hera[tui]`, behind a `Protocol` in `interfaces.py` | Fits only as an optional edge | All, when installed | The best-looking result, mouse, widgets | A third-party dependency tree in the interactive path; version churn; snapshot tests; must never be imported by the core |

Facts:
- A watcher needs no input handling, so it needs neither `curses` nor `msvcrt`.
- A read-only SQLite connection (`sqlite3.connect("file:...?mode=ro", uri=True)`) makes it impossible for the
  interface to write, whatever its code does.
- The interface shows only what existing commands already print (`hera jobs list` says "no secrets are shown",
  `cli.py:2651`). It must not print keys, policy, hidden checks, receipts' hidden parts or deny-list terms.

**Recommendation: B now; D later only if the owner asks for an interactive TUI; C never** (it costs as much as D,
looks worse, and still leaves Windows out).
1. Extract a pure, read-only **view layer** (`src/hera/ui/views.py`): functions that take a read-only connection and
   return frozen dataclasses. `cli.py` commands call it, with byte-identical output (golden tests).
2. `hera watch` repaints those views every 2 seconds. When stdout is not a terminal, `TERM=dumb`, or `NO_COLOR` is
   set, it prints frames as plain text without escape codes.
3. **Mutating actions stay on the command line.** If option D is ever built, an approval inside it must require
   typing the same `human:<name>` and the hash prefix, never a single key.
4. A boundary test: `hera/ui/` imports nothing from `privacy/gateway`, `providers/`, `agent/`, `oracle/verify`, and
   no third-party module.

**Unverified.** ANSI clear-and-home behaviour in the members' Windows terminals (Windows Terminal handles it;
the legacy console may not). Whether polling every 2 seconds is noticeable beside a long `hera run` (WAL readers do
not block the writer; not measured).

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

---

## DR-UX2: a graphical interface

| Option | New listener? | Rule 1 | Facts | Risk |
|---|---|---|---|---|
| A. Tkinter | No | stdlib, but an optional part of a Python build | Measured here: the design container's Python 3.13 has no `tkinter` (`ModuleNotFoundError`). Homebrew and many Linux Pythons ship it as a separate package. Unverified on the members' machines | A GUI that fails to import on some members' machines; dated widgets; hard to test headless in CI |
| **B. A static HTML report written to a file** (`hera report --html OUT.html`) | No | stdlib (`html.escape`) | Opened by the owner from disk. No server, no socket, works on every OS with a browser | Not live (regenerate to refresh); no actions |
| C. A native app (Swift, WinUI, Tauri) | No | Outside the Python core entirely | Reads the SQLite file | A second toolchain and a build per OS for four users; duplicates the view logic in another language |
| D. A localhost web UI (`http.server` bound to 127.0.0.1) | **Yes** | stdlib | Would be a third network exception in README rule 3 and a new allow-list in `tests/test_network_isolation.py` | Any web page the owner visits can send requests to localhost (cross-site request forgery, DNS rebinding), so it needs a per-session token, a strict `Host` check and no state-changing GET. A mutating endpoint would be an approval path reachable from a browser. The gateway treats loopback as local (`docs/DHCA-v2.md:41-43`), so a new loopback service must never be mistaken for a destination |

**Recommendation: B.** It fits rules 1 and 3 with no decision to change them, and it covers what a GUI is wanted
for in practice: reading the state of tasks, spend, experiments and training runs comfortably.
- One self-contained file: no external resource, **no JavaScript**, and a `<meta http-equiv="Content-Security-Policy"
  content="default-src 'none'; style-src 'unsafe-inline'">`, so the page cannot load or send anything even if a
  stored string were hostile.
- Every value passes through `html.escape(value, quote=True)`. Task ids, worker names and event kinds are data.
- Written under `<HERA_HOME>/reports/` with mode 0600 by default; the path is printed. The file never leaves the
  machine by HERA's doing.
- Same content limits as DR-UX1: only what existing commands print.
- Inline SVG (escaped numbers only) for the held-out accuracy and loss curves of an experiment.

Option D is not rejected for ever. If the owner later wants live updates and buttons, it needs its own decision
record with: the README rule 3 wording, the isolation-test change, the token and `Host` rules, a read-only first
version, and proof that no model output is rendered unescaped.

**Unverified.** Whether the members want actions in a GUI at all (if they do, B does not satisfy them). Browser
handling of a CSP meta tag on `file://` pages (the page is safe without it, because it has no script and no external
reference; the tag is a second line).

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

---

## DR-RUST: should any HERA library be written in Rust?

Rule 1 allows Rust only as an **optional accelerator**: a pure-Python reference implementation stays the default
and the specification; both pass identical test vectors; CI passes with no Rust toolchain installed.

Measured here (pure Python 3.13, one x86_64 core):

| Candidate | Where | Measurement or fact | Is it a bottleneck? | Clears the bar? |
|---|---|---|---|---|
| Hashing | `artifacts/store.py`, `hashlib` everywhere | `hashlib.sha256` runs at 775 MB/s (it is already C, from OpenSSL). A 3 GB model hashes in about 4 s | No | **No** |
| Manifest and record canonicalisation | `artifacts/manifest.py:69-110`, `dhca/protocol.py:414-416` | A 100,000-entry tree manifest (11.5 MB): encode 0.056 s, parse 0.05 s (the `json` module is C). The canonical form is security-relevant: `parse_manifest` accepts only bytes that re-encode identically. Two implementations mean two chances to disagree on what is canonical | No | **No** |
| Artifact store and gc | `artifacts/store.py`, `artifacts/gc.py` | Dominated by file I/O and `fsync`. The open gc bugs (ARTIFACTS-1 to 3) are logic errors, not slowness | No | **No** |
| Delta aggregation | `dacp/aggregate.py` (designed) | 688,128 float32 values (rank 8 on a 1.5B model): mean of 3 deltas 0.07 s, Nesterov step 0.10 s, median 0.11 s, three norms 0.08 s. Linear in size: about 15 s per operation at 100 million values. A second coordinator must reproduce the result **byte for byte** (DACP DR1), so an accelerator here carries a correctness risk, not only a speed gain | Not at milestone 1 sizes | **No, but first in line** if adapters grow about 100 times |
| Sandbox launcher | `sandbox.py:564-566` (`Popen(..., preexec_fn=...)`) | The known gap is the missing seccomp filter (`docs/DHCA-v2.md:344`, open item 7). `bwrap --seccomp` takes a compiled BPF program, which is a list of 8-byte records that `struct.pack` can write (inference, unverified, same as DHCA-v2's). `preexec_fn` is documented by Python as unsafe when threads exist, and the worker runs jobs from a thread: a real concern, but a small trampoline process fixes it without Rust. A Rust launcher would move the most safety-critical code out of the Python test suite and put a binary on every worker | No (it is a correctness question) | **No** |
| Scanners over large artifacts | `privacy/scanners/`, `dhca/transfer.py:158-183` | Regex scanning in 1 MiB windows with overlap; throughput on gigabytes of weights is **not measured**. It is in the privacy path: a second implementation of a privacy rule is a way for the two to diverge, and default-deny says the reference decides | Unknown | **No**; measure first (RS-T01) |
| Tensor and token codecs | `dacp/tensorfile.py` (designed) | `array` and `struct` copy in bulk at C speed | No | **No** |

**The bar ("only if best").** A component may get a Rust accelerator only when all of these hold:
1. measured on the owner's hardware, it takes at least 10% of the wall-clock of a real workflow or more than 10 s
   of a person's waiting per operation;
2. a restructuring in the stdlib was tried and measured first;
3. the function is pure, with a byte-exact specification, so one vector file can gate both implementations;
4. it is not in the privacy or verdict path, unless its output is byte-identical to the reference on the vectors
   and the reference stays the default there;
5. packaging is solved for every member's platform: an optional extra (`hera[accel]`) of prebuilt wheels (PyO3 and
   maturin, stable ABI) for macOS arm64 and Linux x86_64 (which covers WSL2); an import guard; `HERA_NO_ACCEL=1`
   forces the reference; the normal CI jobs install nothing and still pass; one extra CI job builds the wheel and
   runs the same vectors against both.

**Recommendation: write no Rust now.** Nothing clears the bar on today's numbers. Add a small benchmark command
(RS-T01) so the question is answered with the owner's own measurements, and revisit aggregation and scanning with
those numbers. If aggregation is ever accelerated, its vectors must include the exact float32 rounding order of
`dacp/aggregate.py` (double-precision operations, then one rounding to float32 per stored value).

**Unverified.** Scanner throughput on real weights. That Rust's default floating-point code generation never fuses a
multiply and an add (it should not without fast-math flags; a vector test would catch it). Wheel builds for the
members' exact OS versions.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

**Superseded in part, 2026-12-02 11:26 EST.** For the gateway and the GPU path this record is replaced by
`docs/dev-notes/DR-RUST-2.md` (Connor, executive order; Isa countersign pending). Rust is adopted there; Go is
excluded. The bar above still applies to every other component.

---

# Tickets

Same rules and format as [DACP-TASKS.md](DACP-TASKS.md) ("Standing rules for every ticket" apply unchanged). Order:
UX-T01, UX-T02, UX-T03, UX-T04, RS-T01, UX-T05, UX-T06, RS-T02.

## UX-T01 — Read-only connection helper and UI boundary test
BLOCKED-ON: DR-UX1
Depends on: all DACP tickets that are not blocked
Files: src/hera/ui/__init__.py (new), src/hera/ui/readonly.py (new), tests/test_ui_boundaries.py (new)
Do:
  1. `readonly.open_readonly(path=None) -> sqlite3.Connection`: `path` defaults to `paths.db_path()`; raise
     `FileNotFoundError` when the file does not exist (never create it); open with
     `sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=ro", uri=True)` (`as_uri` percent-encodes
     spaces and `#`; `urllib` is not imported). Set `conn.row_factory = sqlite3.Row` and `PRAGMA query_only=ON`.
     Do not run migrations. If `PRAGMA user_version` differs from `db.SCHEMA_VERSION`, raise `SchemaMismatch` with
     both numbers.
  2. `tests/test_ui_boundaries.py`: an AST walk over `src/hera/ui/**/*.py`.
Tests (in tests/test_ui_boundaries.py):
  - test_readonly_refuses_writes: `INSERT` into `task_events` through the connection -> `sqlite3.OperationalError`.
  - test_readonly_does_not_create_a_database: a missing path -> `FileNotFoundError`, and the path still does not
    exist.
  - test_schema_mismatch_is_reported: a database with `user_version` one below the current -> `SchemaMismatch`.
  - test_ui_imports_are_narrow: no file under `src/hera/ui/` imports `hera.privacy.gateway`, `hera.providers`,
    `hera.agent`, `hera.oracle.verify`, `hera.worker`, `hera.sandbox`, any network module of
    `tests/test_network_isolation.py`, or any module that is not standard library or `hera.*`.
  - test_a_path_with_spaces_and_a_hash_sign_opens.
Done when: tests/test_ui_boundaries.py and tests/test_network_isolation.py pass.
Must not: import `urllib`; write to the store; run a migration.

## UX-T02 — View layer extracted from `cli.py`
BLOCKED-ON: DR-UX1
Depends on: UX-T01
Files: src/hera/ui/views.py (new), src/hera/cli.py (the five branches named below only), tests/test_ui_views.py (new)
Do:
  1. Before changing anything, add golden tests: build a store with the fixtures the existing CLI tests use and
     capture the exact stdout of `hera status`, `hera task status T`, `hera jobs list`, `hera worker list` and
     `hera exp list` (through `cli.main([...])` and `capsys`). Commit the captured text as string constants in the
     test file.
  2. For each of those five commands, move its SQL and row shaping, unchanged, into a function in `views.py` that
     takes a connection and returns a frozen dataclass (or a tuple of them) holding only `str`, `int`, `float`,
     `bool`, `None` and tuples: `overview(conn)`, `task_events(conn, task_id, after_seq=0, limit=200)`,
     `jobs(conn, task_id=None, limit=50)`, `workers(conn)`, `experiments(conn, kind=None, target=None)`.
  3. Each CLI branch then calls its view function and only formats. Output must stay byte-identical.
  4. Add `views.dacp_jobs(conn)` and `views.dacp_rounds(conn, job_id, limit=20)` over the v15 tables
     (`dacp_jobs`, `dacp_rounds`, `dacp_slots`): job id, status, head round, rounds by state, and per round its
     slots' worker, state and reason. Return `()` when the tables are absent.
  5. View functions never raise on an empty store; they return empty tuples and zero counts.
Tests (in tests/test_ui_views.py):
  - test_golden_output_unchanged: the five captured outputs are reproduced exactly after the refactor.
  - test_views_work_on_a_readonly_connection: each view function runs through `open_readonly`.
  - test_views_hold_only_plain_values: recursively, every field is one of the allowed types.
  - test_empty_store_gives_empty_views.
  - test_views_never_return_secret_columns: no dataclass field is named, or holds a value read from, the columns
    `spot_key`, `lease_nonce`, `receipt_json`, `key`, `client_key` (assert on the SQL text in `views.py`: none of
    these column names appears).
Done when: tests/test_ui_views.py and the existing test files of the five commands (tests/test_cli_run.py,
tests/test_worker_cli.py, tests/test_exp_cli.py) pass.
Must not: change any printed character of an existing command; add a write; select a secret column.

## UX-T03 — `hera watch`
BLOCKED-ON: DR-UX1
Depends on: UX-T02
Files: src/hera/ui/render.py (new), src/hera/ui/watch.py (new), src/hera/cli.py (one `add_parser` call and one
dispatch line), tests/test_ui_watch.py (new)
Do:
  1. `render.frame(views: Mapping[str, object], *, width: int, height: int) -> list[str]`: pure. Sections in this
     order, each with a one-line title: overview, the 10 newest task events of the newest task, jobs (5), workers,
     DACP rounds (5) when present, experiments (5). Every line is cut to `width` characters; at most `height` lines,
     with a last line `... N more lines` when cut. Control characters in any value are replaced by `?` (so a stored
     string can never emit an escape sequence).
  2. `watch.run(argv_namespace, *, out=sys.stdout, sleep=time.sleep, now=time.time, size=shutil.get_terminal_size)
     -> int`: options `--interval SECONDS` (default 2, minimum 1, maximum 3600), `--once`, `--plain`. Loop: open a
     fresh read-only connection, build the views, close it, render, write. In terminal mode (stdout is a tty,
     `TERM` is not `dumb`, `NO_COLOR` is unset, `--plain` not given) write `"\x1b[H\x1b[2J"` before each frame; in
     plain mode write the frame followed by a line of `-`. `KeyboardInterrupt` -> return 0. A `SchemaMismatch` or
     missing database -> one line on stderr and return 3.
  3. Register `hera watch` in `cli.py` beside the other parsers.
Tests:
  - test_frame_is_cut_to_width_and_height.
  - test_control_characters_are_neutralised: a worker name containing `\x1b[31m` renders with `?` and no `\x1b`.
  - test_once_plain_prints_one_frame_and_exits_zero.
  - test_terminal_mode_writes_the_clear_sequence_and_plain_mode_does_not (inject a fake `out` with `isatty`).
  - test_interval_bounds: 0 and 3601 -> exit 2.
  - test_loop_opens_and_closes_a_connection_per_frame (spy), runs 3 frames, then a `KeyboardInterrupt` raised by
    the injected `sleep` ends it with 0.
  - test_missing_database_exits_3_without_creating_it.
Done when: tests/test_ui_watch.py and tests/test_ui_boundaries.py pass.
Must not: read the keyboard; import `curses`; write to the store; print raw control characters from data.
Live-device check (opt-in, each member's terminal, no GPU needed): run `hera watch` for one minute beside a
`hera run`; record whether the screen repaints cleanly in that terminal (name it) and whether `hera run` slowed.

## UX-T04 — Static HTML report
BLOCKED-ON: DR-UX2
Depends on: UX-T02
Files: src/hera/ui/html.py (new), src/hera/cli.py (the `report` parser gains `--html PATH`), tests/test_ui_html.py
(new)
Do:
  1. `html.render(views, *, generated_at: float) -> str`: pure. One document: `<!doctype html>`, `<meta
     charset="utf-8">`, the CSP meta tag of DR-UX2, one inline `<style>`, then one `<section>` with a `<table>` per
     view (the same sections as `render.frame`, without the row limits: at most 500 rows each, with a note when
     cut). No `<script>`, no `<link>`, no `<img src>`, no `href` to anything but `#` anchors inside the page.
  2. Every text value goes through `html.escape(str(v), quote=True)`. Numbers are formatted with `str` only.
  3. `svg_line(points: Sequence[tuple[int, int]], *, width=600, height=160) -> str`: an inline `<svg>` polyline
     built only from integers. Used for one chart per DACP job (round against `probe_loss_e6`) when present.
  4. `hera report --html PATH`: refuse a path that exists unless `--force`; create the parent directory under
     `<HERA_HOME>/reports/` when `PATH` is a bare file name; write with `os.open(..., 0o600)`; print the absolute
     path. The existing text output of `hera report` is unchanged without `--html`.
Tests:
  - test_hostile_strings_are_escaped: a task id `<script>alert(1)</script>` and a worker name `" onmouseover="x`
    appear only escaped; the document contains no `<script`, `javascript:`, `onerror`, `onload`, `http://` or
    `https://`.
  - test_document_has_csp_and_no_external_reference.
  - test_svg_contains_only_digits_in_points.
  - test_file_mode_is_0600_and_existing_file_needs_force (POSIX only).
  - test_report_text_output_unchanged_without_html.
  - test_empty_store_renders_a_valid_document.
Done when: tests/test_ui_html.py and tests/test_hunt5_report.py pass.
Must not: start a server; reference any external resource; emit JavaScript; include a secret column.

## RS-T01 — `hera bench`: measure before deciding
BLOCKED-ON: DR-RUST
Depends on: DACP T07 (for the aggregation benchmark; the others need nothing)
Files: src/hera/bench.py (new), src/hera/cli.py (one `add_parser` call and one dispatch line),
tests/test_bench.py (new)
Do:
  1. `bench.run(names, *, size_scale: int = 1, clock=time.perf_counter) -> dict[str, dict[str, int]]`, standard
     library only, no network, writes only inside a `tempfile.TemporaryDirectory`. Benchmarks, each returning
     integers (`bytes`, `items`, `micros`):
     - `sha256`: hash 64 MiB × `size_scale` of zeros in 1 MiB updates.
     - `manifest`: `artifacts.manifest.encode_manifest` then `parse_manifest` for 20,000 × `size_scale` entries.
     - `store_put`: `LocalArtifactStore.put_file` of a 64 MiB × `size_scale` temporary file, then `verify`.
     - `aggregate`: `dacp.aggregate.aggregate_round` for 3 deltas of 700,000 × `size_scale` values built with
       `dacp.seeds.a_values` (skipped with a `"skipped": 1` entry when `hera.dacp.aggregate` is absent).
     - `scan`: `default_scanners()` over 16 MiB × `size_scale` of bytes produced by `seeds.stream` in the window
       pattern of `dhca/transfer.py:158-183` (1 MiB blocks with the 64 KiB overlap).
  2. `hera bench [--only NAME ...] [--scale N] [--json]`: prints one line per benchmark with MB/s or items/s
     computed by integer division, or the dict as JSON. `--scale` is 1 to 64.
  3. Add a section "Deciding about Rust" to this file's "Live results" with the table to fill: benchmark, machine,
     value, and the share of a real workflow it represents.
Tests (with an injected clock that advances 1 second per call, and `size_scale` patched down through a module
constant `_UNIT_DIVISOR = 64` in tests):
  - test_every_benchmark_returns_positive_integer_fields.
  - test_bench_opens_no_socket (patch `socket.socket` to raise, as `tests/test_capability.py` does).
  - test_bench_leaves_no_file_behind.
  - test_only_filters_and_unknown_name_exits_2; test_json_output_parses.
  - test_aggregate_is_skipped_cleanly_when_the_module_is_absent (monkeypatch the import).
Done when: tests/test_bench.py passes.
Must not: add a dependency; write outside the temporary directory; claim a number is a decision.
Live-device check (opt-in, Mac and PC, no GPU needed): `hera bench --json` on each machine; paste both outputs.
The owner compares them with the bar of DR-RUST.

## UX-T05 — DACP panel in `hera watch` and the HTML report
BLOCKED-ON: DR-UX1, DR-UX2
Depends on: UX-T03, UX-T04, DACP T28
Files: src/hera/ui/render.py, src/hera/ui/html.py, src/hera/ui/views.py, tests/test_ui_dacp.py (new)
Do:
  1. `views.dacp_detail(conn, job_id)`: head round and lineage; the last 20 rounds with state, accepted and
     rejected slot counts and reason; per-worker totals (slots delivered, accepted, rejected by reason, dropped);
     `steps_total`, `wire_bytes_total`, bytes per step (integer division); the list of (round, `probe_loss_e6`)
     and (round, `heldout_correct`, `heldout_n`) from the experiment ledger's `metric` events.
  2. `hera watch --dacp JOB` shows this panel first; the HTML report adds one section per job with the two charts.
Tests:
  - test_detail_counts_match_the_tables (a store with 3 rounds built through `dacp.store`).
  - test_rejection_reasons_are_from_the_closed_list (`dacp.verify.REASONS` plus the gate reasons); any other
    stored value renders as `other`.
  - test_no_spot_key_in_any_view_or_output.
Done when: tests/test_ui_dacp.py passes.
Must not: read `dacp_jobs.spot_key`; show a hash in full where the CLI shows a prefix.

## UX-T06 — Optional interactive TUI
BLOCKED-ON: DR-UX1 (only if the owner chooses option D in addition to B)
Depends on: UX-T03
Files: src/hera/interfaces.py (one Protocol), src/hera/ui/tui_textual.py (new), pyproject.toml (extra `tui`),
tests/test_ui_tui_optional.py (new)
Do:
  1. `interfaces.py`: `class UiFrontend(Protocol): name: str; def run(self, load_views: Callable[[], Mapping]) ->
     int: ...`.
  2. `tui_textual.py`: imports `textual` only inside `Frontend.run`. Read-only: it shows the same views with
     scrolling and a task picker. No action that writes.
  3. `hera watch --tui` loads it lazily; when the extra is not installed, print `install the optional extra:
     pip install -e '.[tui]'` and return 3.
  4. Extra: `tui = ["textual"]`; the version is pinned only after the owner's first successful run (write a
     question, as DACP T33 step 1).
Tests:
  - test_core_never_imports_textual: an AST walk over `src/hera/` finds `textual` imported only in
    `ui/tui_textual.py`, inside a function.
  - test_watch_tui_without_the_extra_exits_3_with_the_install_hint.
Done when: tests/test_ui_tui_optional.py and tests/test_ui_boundaries.py pass without the extra installed.
Must not: add any approving, promoting, resolving or deleting action; import the extra at module level.

## RS-T02 — Accelerator scaffold
BLOCKED-ON: DR-RUST (only if the owner, after RS-T01's numbers, names one component that clears the bar)
Depends on: RS-T01
Files: tests/vectors/<component>.json (new), tests/test_accel_vectors.py (new), src/hera/accel.py (new)
Do:
  1. Write the vector file for the named component from the reference implementation: at least 50 cases, inputs
     and outputs as hex of the exact bytes.
  2. `accel.py`: `available() -> bool` (tries `import hera_accel`; False when `HERA_NO_ACCEL=1`), and one dispatch
     function per accelerated operation that calls the extension when available and the reference otherwise.
  3. `tests/test_accel_vectors.py`: runs every vector against the reference always, and against the extension when
     `available()`; a mismatch fails.
  4. Do not write Rust in this ticket. Write a question describing the crate layout proposed for the named
     component, for the owner and the architect to confirm.
Tests: as step 3; plus test_no_accel_env_forces_reference; test_ci_passes_without_the_extension.
Done when: tests/test_accel_vectors.py passes with no Rust toolchain installed.
Must not: make the extension required; let the extension's result be used where it differs from the reference.

---

## Questions

(Codex writes here.)

## Live results

(The owner pastes opt-in results here, with the date and the machine.)

### Deciding about Rust

Fill from `hera bench --json` on each machine (the owner pastes the raw output above this table, with date and
machine). A value here is a measurement, not a decision; the bar is the one in DR-RUST.

| Benchmark | Machine | Value (MB/s or items/s) | Share of a real workflow it represents |
|---|---|---|---|
| sha256 | | | |
| manifest | | | |
| store_put | | | |
| aggregate (needs DACP T07) | | | |
| scan (needs `dacp/seeds.py`) | | | |
