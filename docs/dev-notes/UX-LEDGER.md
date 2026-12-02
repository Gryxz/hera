# UX and Rust ledger

Tickets of [HERA-UX-RUST-DECISIONS.md](HERA-UX-RUST-DECISIONS.md), worked in ticket order UX-T01, UX-T02, UX-T03,
UX-T04, UX-T05, UX-T06, RS-T01, RS-T02.

| Ticket | Status | Commit | Notes |
|---|---|---|---|
| UX-T01 | done | 35d4b46 | `ui/readonly.py`; boundary test also allows `textual` inside a function of `ui/tui_textual.py` only (for UX-T06, not built) |
| UX-T02 | done | 4ba144e | `ui/views.py`; golden output of the five commands is byte-identical; `tests/ui_fixtures.py` is shared by the UI tests |
| UX-T03 | done | 7e19512 | `ui/render.py`, `ui/watch.py`, `hera watch`. The opt-in live-device check (one minute beside `hera run`, in a named terminal) is for the owner and was not run |
| UX-T04 | done | e701d0b | `ui/html.py`, `hera report --html PATH [--force]` |
| UX-T05 | done | this commit | Adds a selected-job panel to `hera watch` and a section per job in the HTML report, with verified head, round and worker counts, byte accounting, and charts from experiment metrics. |
| UX-T06 | skipped | | Needs the owner to choose option D in addition to B; DR-UX1 was approved "as recommended", which is B only |
| RS-T01 | done | ef14393 | `bench.py`, `hera bench`. `aggregate` and `scan` now call the real `dacp.aggregate.aggregate_round(theta, velocity, deltas_by_slot, manifest)` and `dacp.seeds.a_values`/`stream` (fixed after the DACP merge, 69ad715). The opt-in `hera bench --json` on Mac and PC is for the owner |
| RS-T02 | skipped | | Only applies if the owner, after RS-T01's numbers, names one component that clears the bar; none is named |

## Questions

- UX-T02: `experiments(conn, kind, target)` returns the listing. The `hera exp list --target` branch prints a
  promotion history (a different query over `decisions`), so it stays in `cli.py`; the view's `target` argument
  only filters the listing. Confirm, or ask for a `promotion_history` view.
- UX-T02: the `watch` screen needs the newest events of the newest task. Added `views.latest_task(conn)` (not in the
  ticket) so `watch` can ask for `task_events(after_seq=last_seq - 10)`. `task_events` takes `limit=None` for "all",
  which `hera task status` uses.
- UX-T02: `hera task status` still computes its `summary:` and health lines in `cli.py` (they need
  `hera.agent.orchestrator`, which `hera/ui` may not import).
- UX-T03: event lines in `hera watch` show `[seq] kind`, not the full sentence of `format_event` (that function
  lives in `cli.py`, and `hera/ui` may not import `hera.agent`). Should `format_event` move into `hera/ui`?
- UX-T03: `watch.run(..., out=sys.stdout)` looks `sys.stdout` up at call time (`out=None` default) so a redirected
  stdout is honoured; the behaviour is otherwise as the ticket says. With `TERM` unset, terminal mode is allowed
  (only `TERM=dumb` turns it off), as written.
- UX-T04: the test needs "no `http://` or `https://` anywhere in the document", but a worker's address is stored as
  `https://...`. The report shows addresses without the scheme. Confirm.
- UX-T04: the ticket names no source for the chart's y value ("round against `probe_loss_e6`"): I plot the integer
  mean of the slots' `probe_loss_e6` per round (`DacpSlot` gained a `probe_loss_e6` field for it).
- UX-T04: a path with a directory part is used as given (it may be outside `<HERA_HOME>`); only a bare file name is
  placed under `<HERA_HOME>/reports/`, as the ticket says. A missing parent folder is an error, not created.
- UX-T04: the hostile-worker test uses a hostile worker address, because worker ids and labels are constrained by
  the schema and the worker `name` column is not shown.
- UX-T05: older checkpoints can lack aggregate step counts in the experiment ledger. The report displays
  unavailable for those values. Older held-out metrics without a recorded denominator do not produce chart points.
- RS-T01: the `aggregate` and `scan` benchmarks now use the real signatures. `aggregate` builds theta, velocity and
  3 deltas (one tensor `w` of 700,000 x scale values from `seeds.a_values(seed, name, count, fan_in=64)`) and a
  `SimpleNamespace` standing in for the job manifest (nesterov 700/900, mean, clip 2000), then times
  `aggregate_round`. `seeds.stream(key, label, i)` returns 32 bytes, not a stream of blocks, so `scan` builds one 1 MiB
  block from it before the timer starts and scans it repeatedly with the 64 KiB overlap (so the scanned bytes repeat).
  Confirm that a repeated block is acceptable. No test needed changing.
