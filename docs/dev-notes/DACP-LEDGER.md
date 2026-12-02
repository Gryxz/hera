# DACP ledger

| Ticket | Status | Commit | Notes |
|---|---|---|---|
| T01 | done | f910806 | boundary tests pass vacuously for third-party/pure rules, as the ticket says |
| T02 | done | 05c199e | record codec; protocol.py gained aliases only; tests: 11 in test_dacp_records.py |
| T03 | done | da14bb7 | nine records. Ticket types `n_candidates` as SMALL while design 4.2 says 1..9: followed the ticket. Records use `kw_only=True` dataclasses because optional fields sit mid-list. |
| T04 | done | 1800cee | HDT1 codec; reference vector matches (112 bytes, expected SHA-256) |
| T05 | done | 1fbde15 | HTK1 codec in tensorfile.py; `select` also refuses negative positions (a negative index would wrap) |
| T09 | done, with questions | c7549c7 | `dacp/rounds.py`; 45 tests. Questions below. |
| T10 | done | b9e06ba | schema v15, `dacp/store.py`, 12 gc roots; 11 tests in test_dacp_store.py |
| T13 | done | 39648dc | `train` workload in `inference/__init__.py`; 6 tests in test_dacp_jobspec.py |
| T06, T07, T08, T11, T12 | not in this batch | | T06 to T08 and T11 are BLOCKED-ON a design record; T12 is BLOCKED-ON DR2 |

## Questions (for the architect; none blocked a ticket)

- T09 / design 4.7: the table moves TRAINING -> SCREENING (`run_eval_1`) when every slot is terminal or DELIVERED or SCREENED, so `run_eval_1` can start while a slot still awaits its SCREEN verdict. Implemented literally. Is that intended, or should SCREENING wait until no slot is DELIVERED?
- T09: the tables give no action for RESTART, only "reload their leases". Used a new action string `reload_lease`, once per LEASED slot (the ticket's action list has no such string). RESTART is also exempt from the time-went-backward check (a restart starts a new monotonic clock) and does not touch `deadline_ms`; the caller must rebase it. Confirm.
- T09: log kinds for non-table cases. With `enforce=False`, a rejecting PROBE logs `slot_rejected_would, slot_accepted`; a rejecting GATE logs `round_rolled_back_would, round_committed`; a rejecting SPOT logs only `slot_replaced_would` (slot unchanged). The AGGREGATED transition and `LEASE_ENDED accepted` log nothing (the tables name no log kind). Confirm.
- T09: a `release` action is emitted once per LEASED slot dropped at the deadline; the caller finds which slots from the returned round.
- T03: the ticket types `n_candidates` as SMALL (0..65535) while design 4.2 says 1..9; followed the ticket.

T10 notes:
- Bumping `SCHEMA_VERSION` to 15 broke existing tests that hard-code 14 or list the tables of a stepped-back store. Updated them (expectation only, no check weakened): `== 14` became `== 15` in test_store, test_artifact_index, test_decisions, test_dhca_schema, test_experiments_store, test_toolpack_store, test_sessiona_integrate, test_sessionc_integrate; the "newer than this build" test now uses user_version 16; the stepped-back-store tests also drop the v15 tables (`_DROP_V15`, `_V15_TABLES` in test_store.py); the ledger gc-root test excludes the `dacp_*` roots from its ledger-only comparison.
- `tests/test_doctor.py::test_a_healthy_machine_is_all_ok` and `test_healthy_output_says_ready_and_json_has_counts_and_verdict` fail on this Linux box with and without my changes (checked with `git stash`); unrelated.
- Choices the ticket left open: `dacp_slots.worker_id`, `lease_job_id` and `round_spec` are nullable (an OPEN slot has none yet); `dacp_slots` and `dacp_spot_checks` have a foreign key `job_id -> dacp_jobs` like `dacp_rounds` (only `dacp_checkpoints.job_id` has none, per the ticket's note); `dacp_rounds.base_checkpoint` is NOT NULL; a slot's `excluded` is not a column, so `load_round` rebuilds it from the workers of the slot's earlier attempt rows plus its own worker when its state is OPEN or DROPPED-after-a-lease-fault. `deadline_ms` and `last_now_ms` are monotonic and are not stored.

T13 notes: `WORKLOADS` now has five entries, so `tests/test_inference_router.py` was updated (not weakened): the tuple check includes "train", `set(PREFERENCE) == set(WORKLOADS) - {"train"}` (the router has no preference list for `train`; no adapter declares it, so `route` refuses at step 2 with `no_adapter`), and the parametrized round-trip tests also run a `train` spec. Question: should `router.PREFERENCE` get a `train` entry, or is `train` meant to bypass the inference router entirely (T17 and T21 will say)? `train_spec(base_model=...)` takes the bare 64-hex hash and adds the `sha256:` prefix itself.
