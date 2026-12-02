# DACP ledger

| Ticket | Status | Commit | Notes |
|---|---|---|---|
| T01 | done | (see git log) | boundary tests pass vacuously for third-party/pure rules, as the ticket says |
| T02 | done | (see git log) | record codec; protocol.py gained aliases only; tests: 11 in test_dacp_records.py |
| T03 | done | (see git log) | nine records. Ticket types `n_candidates` as SMALL while design 4.2 says 1..9: followed the ticket. Records use `kw_only=True` dataclasses because optional fields sit mid-list. |
| T04 | done | (see git log) | HDT1 codec; reference vector matches (112 bytes, expected SHA-256) |
| T05 | done | (see git log) | HTK1 codec in tensorfile.py; `select` also refuses negative positions (a negative index would wrap) |
| T09 | done, with questions | (see git log) | `dacp/rounds.py`; 45 tests. Questions below. |

## Questions (for the architect; none blocked a ticket)

- T09 / design 4.7: the table moves TRAINING -> SCREENING (`run_eval_1`) when every slot is terminal or DELIVERED or SCREENED, so `run_eval_1` can start while a slot still awaits its SCREEN verdict. Implemented literally. Is that intended, or should SCREENING wait until no slot is DELIVERED?
- T09: the tables give no action for RESTART, only "reload their leases". Used a new action string `reload_lease`, once per LEASED slot (the ticket's action list has no such string). RESTART is also exempt from the time-went-backward check (a restart starts a new monotonic clock) and does not touch `deadline_ms`; the caller must rebase it. Confirm.
- T09: log kinds for non-table cases. With `enforce=False`, a rejecting PROBE logs `slot_rejected_would, slot_accepted`; a rejecting GATE logs `round_rolled_back_would, round_committed`; a rejecting SPOT logs only `slot_replaced_would` (slot unchanged). The AGGREGATED transition and `LEASE_ENDED accepted` log nothing (the tables name no log kind). Confirm.
- T09: a `release` action is emitted once per LEASED slot dropped at the deadline; the caller finds which slots from the returned round.
- T03: the ticket types `n_candidates` as SMALL (0..65535) while design 4.2 says 1..9; followed the ticket.
