# DACP milestone 1: tickets for Codex

Design: [DACP-MILESTONE-1.md](DACP-MILESTONE-1.md) ("the design"; section numbers below refer to it). Do the tickets
in order. One ticket per loop iteration, on branch `dacp-m1`.

## Standing rules for every ticket

- **No design decisions.** If a step is unclear or two steps conflict, write the question under "Questions" at the
  bottom of this file, mark the ticket `STUCK`, and go to the next ticket that does not depend on it.
- **`BLOCKED-ON: DRn`** means: skip the ticket until the "Owner decision:" line of that record in the design is
  filled in. If the owner chose something other than the recommendation, the ticket is void: write a question.
- **"OPEN BUGS first"** means the named `OPEN-BUGS.md` entries must be in its "Fixed" list before you start.
- Tests are written first, are deterministic, use `tmp_path` and the `conn` fixture, never the real `~/.hera`, never
  the network beyond the in-process worker harness of `tests/test_dhca_dispatch.py` (`service` line 101, `Router`
  128, `LocalRT` 140, `add_worker` 154, `Coord` 160), and need no GPU and no third-party package.
- Run only the listed test files plus `tests/test_network_isolation.py`, `tests/test_authority_isolation.py` and
  `tests/test_dacp_boundaries.py`. Never run the full suite inside a ticket.
  Command form: `.venv/bin/python -m pytest -q -p no:cacheprovider <files>`.
- Stay under about 400 changed lines. Touch only the files listed under "Files".
- Everything in `src/hera/dacp/` is standard library only, except inside functions of
  `dacp/trainer/mlx_backend.py` and `dacp/trainer/torch_backend.py`.
- No floats in any record, table column or log payload: reals are scaled integers (`_e6`, `_milli`, `_e9`).
- **No credential-like key names.** No record field, and no JSON key in anything DACP writes into an artifact, may
  contain `password`, `passwd`, `secret`, `token`, `api_key`, `apikey` or `api-key` (any case): the gateway's secret
  scanner reads such a key followed by a hash or a long value as an assigned secret, and the artifact could then
  never be sent (design section 4.2, field-name rule). `records.register` refuses such a field. Never work around a
  finding by storing a record with `labels.record_public` instead of `labels.put_record`, and never change
  anything in `src/hera/privacy/`.
- `fl32(x)` always means `struct.unpack("<f", struct.pack("<f", x))[0]`.
- **Live-device check** lines are for the owner's machines. They are opt-in: run them only when the environment
  variable `HERA_TEST_REAL_GPU=1` is set, and never in CI. Paste the output under "Live results" at the bottom. A
  failing live check never justifies weakening a sandbox, privacy or verdict rule: record it and stop.
- Reference vectors in this file were computed by the architect with stdlib snippets that are not in the repository.
  If your implementation disagrees with a vector, re-read the formula; if it still disagrees, write a question.

Ticket index: T01 to T11 pure types and codecs; T12 to T17 hooks in existing modules; T18 to T20 stores and local
runs; T21 to T28 coordinator; T29 to T30 simulation; T31 to T36 hardware edge and docs.

**Order from 2026-12-02 (architect review 2).** Done: T01 to T13, T09a, T16 to T19. T14 is split into T14a (bwrap,
buildable now) and T14b (Seatbelt, after SANDBOX-1 is fixed on a Mac). Do the rest in this order, which replaces
"in order" above: **T29, T14a, T21, T15, T20, T30, T22, T23, T24, T25, T26, T27, T28, T31, T32, T36.** Every one
of these is provable in CI with the `fake` backend. T29, T14a and T21 have all their dependencies done today.
Waiting on a real machine: T14b (SANDBOX-1), then the live checks of T33 and T34 and all of T35. The code of T33
and T34 may be written after T15, but nothing on a Mac counts as measured before T14b.

---

## T01 — Package skeleton and boundary tests
Depends on: none
Files: src/hera/dacp/__init__.py (new), src/hera/dacp/trainer/__init__.py (new), tests/test_dacp_boundaries.py (new),
tests/test_authority_isolation.py (one tuple entry)
Do:
  1. Create both `__init__.py` files with a one-line docstring and nothing else.
  2. In `tests/test_authority_isolation.py` add `"hera.dacp",` to `AUTHORITY_FORBIDDEN` (the tuple that starts at
     line 76) with the comment `# training coordination: never imported by privacy/ or oracle/`.
  3. Write `tests/test_dacp_boundaries.py` with an AST walker over `src/hera/dacp/**/*.py` (copy the import-collecting
     approach of `tests/test_worker_server.py::_imported_modules`, lines 160-176).
Tests (write first, in tests/test_dacp_boundaries.py):
  - test_dacp_imports_no_network_library: no file under `src/hera/dacp/` imports `urllib`, `http`, `socket`, `ssl`,
    `requests`, `httpx`, `aiohttp` -> empty offender dict.
  - test_dacp_does_not_import_hera_worker: no file under `src/hera/dacp/` imports `hera.worker` -> empty.
  - test_third_party_names_only_in_backends: the module names `mlx`, `mlx_lm`, `torch`, `transformers`, `peft`,
    `numpy`, `safetensors` are imported only in `dacp/trainer/mlx_backend.py` and `dacp/trainer/torch_backend.py`,
    and there only inside a function body (not at module level) -> empty offender dict. Passes vacuously now.
  - test_pure_modules_stay_pure: for each of `records.py`, `tensorfile.py`, `seeds.py`, `aggregate.py`, `verify.py`,
    `gate.py`, `rounds.py`, `eligibility.py`, `sim.py` that exists, it imports none of `sqlite3`, `subprocess`,
    `time`, `random`, `secrets`, `os`, and nothing from `hera.privacy.gateway` -> empty. (`gate.py` may import
    `hera.experiments.promotion`; `sim.py` may import `hera.dhca.sim`.)
  - test_the_walker_catches_a_planted_import(tmp_path): a planted `import socket` in a fake `dacp/x.py` is reported.
Done when: the three boundary test files pass.
Must not: weaken any existing list in the two isolation tests; add `hera.dacp` to an allow-list.

## T02 — Record codec
Depends on: T01
Files: src/hera/dhca/protocol.py (add names only), src/hera/dacp/records.py (new), tests/test_dacp_records.py (new)
Do:
  1. At the end of `dhca/protocol.py` add public aliases and nothing else: `Kind = _Kind`, `Message = _Message`,
     `field_of = _f`, `int_kind = _int`, `enum_kind = _enum`, `list_kind = _list`, `to_plain = _to_plain`,
     `from_plain = _from_plain`, `canonical = _canonical`, `no_dupes = _no_dupes`, `refuse_number = _refuse`.
     Do not touch `MESSAGES`, `REQUEST_KINDS` or any existing function.
  2. In `records.py`: `RECORD_VERSION = 1`; `class RecordError(ValueError)`; `RECORDS: dict[str, type]` (empty for
     now); `register(cls)` decorator that adds `cls.KIND` and refuses a duplicate; `CAPS: dict[str, int]` (kind ->
     byte cap).
  3. `encode(rec) -> bytes`: `P.canonical({"kind": rec.KIND, "v": RECORD_VERSION, **P.to_plain(rec)})`; raise
     `RecordError` if the type is not registered or the result exceeds `CAPS[kind]`.
  4. `decode(data: bytes, *, kind: str | None = None) -> record`: same strictness as `protocol.decode` (lines
     477-500): bytes only, cap, ASCII, `object_pairs_hook=P.no_dupes`, `parse_float=P.refuse_number`,
     `parse_constant=P.refuse_number`, known kind, `v == RECORD_VERSION`, `P.from_plain`, and the re-encoded bytes
     must equal `data`. If `kind` is given and differs, raise. Convert every `ProtocolError` to `RecordError`.
  5. `record_hash(rec) -> str`: SHA-256 hex of `encode(rec)`.
  6. `encode_clean(rec, is_blocked: Callable[[bytes], bool]) -> tuple[bytes, record]`: the record must have an int
     field `salt`; try `salt = 0, 1, ..., 4095` with `dataclasses.replace`; return the first encoding for which
     neither `is_blocked(data)` nor `is_blocked(json.dumps(sha256hex(data)).encode("ascii"))` is true; raise
     `RecordError("no clean salt")` if none.
  7. Define the kind constants used by later tickets: `SALT = P.int_kind(0, 4095)`, `E6 = P.int_kind(-(2**62),
     2**62)`, `COUNT = P.int_kind(0, 2**40)`, `SMALL = P.int_kind(0, 65535)`.
Tests (write first, in tests/test_dacp_records.py), using a private test record `_T(KIND="dacp/test")` with fields
`h: ARTIFACT_HASH`, `n: COUNT`, `salt: SALT`, registered inside the test module and removed in a fixture finalizer:
  - test_round_trip: `decode(encode(r)) == r`.
  - test_decode_refuses: for each of: a float value, a duplicate key, an unknown field, a missing field, a
    non-canonical key order, trailing space, `v` = 2, unknown `kind`, 1 byte over the cap -> `RecordError`.
  - test_decode_kind_mismatch: `decode(data, kind="dacp/other")` -> `RecordError`.
  - test_encode_clean_picks_the_first_passing_salt: `is_blocked = lambda d: b'"salt":0' in d or b'"salt":1' in d` ->
    returned record has `salt == 2`.
  - test_encode_clean_gives_up: `is_blocked = lambda d: True` -> `RecordError`.
  - test_protocol_aliases_are_the_same_objects: `P.Kind is P._Kind` and so on for all eleven.
  - test_wire_codec_unchanged: `set(P.MESSAGES)` equals the sixteen kinds listed at `protocol.py:393-396`.
Done when: tests/test_dacp_records.py and tests/test_dhca_protocol.py pass.
Must not: add a message to the wire protocol; allow a free string or float in a record.

## T03 — The nine record types
Depends on: T02
Files: src/hera/dacp/records.py, tests/test_dacp_records.py
Do:
  1. Add frozen dataclasses (base `P.Message`, fields with `P.field_of`), registered, with exactly the fields of
     design section 4.2 and these kinds, caps and class names: `dacp/job` 16384 `JobManifest`; `dacp/round` 4096
     `RoundSpec`; `dacp/receipt` 4096 `TrainReceipt`; `dacp/preflight` 4096 `PreflightReport`; `dacp/eval` 4096
     `EvalRequest`; `dacp/eval-report` 65536 `EvalReport` with nested `CandidateScore`; `dacp/checkpoint` 16384
     `CheckpointManifest`; `dacp/head` 4096 `HeadAnnouncement`; `dacp/handover` 4096 `Handover`.
  2. Field kinds: hashes named in section 4.2 as ARTIFACT_HASH use `P.ARTIFACT_HASH`; `seed` uses `P.NONCE`;
     `vocab_probe` uses `P.SHA256`; `job_id` `P.UUID`; `coordinator_id`, `from_coordinator`, `to_coordinator`
     `P.WORKER_ID`; `trainer_version` `P.VERSION`; `salt` `SALT`; every `_e6`, `_e9`, `_e12` field `E6`; `_milli`
     fields `P.int_kind(0, 1_000_000)`; `rank` `P.int_kind(1, 64)`; `slots` `P.int_kind(1, 8)`; `round`, `slot`,
     `attempt`, `lineage`, `seq`, `layer_from`, `layer_to`, `n_tensors`, `warmup_steps`, `batch`, `seq_cap`,
     `steps_h`, `min_steps`, `rounds_max`, `min_accept`, `eval_every`, `spot_num`, `spot_den`, `verified_rounds`,
     `index` `SMALL`; `n_candidates` `P.int_kind(1, 9)` (design section 4.2; corrected 2026-12-01, was `SMALL`); every other integer `COUNT`; booleans `P.BOOL`; enums exactly as listed in
     section 4.2; `targets` `P.list_kind(enum, 7)`; `label_ids` `P.list_kind(COUNT, 64)`; `accepted_slots`,
     `rejected_slots` `P.list_kind(SMALL, 8)`; `sets` `P.list_kind(enum, 4)`; `scores`
     `P.list_kind(CandidateScore, 9)`; `heldout_pass` `P.list_kind(P.BOOL, 4096)`.
  3. Optional fields (`optional=True`): `CheckpointManifest.predecessor`, `.bundle`, `.eval_report`,
     `.heldout_correct`, `.heldout_n`. `CheckpointManifest.momentum_reset` is a required `P.BOOL`.
  4. `_extra_checks`:
     - `JobManifest`: `layer_from <= layer_to`; `min_steps <= steps_h`; `1 <= min_accept <= slots`; `spot_den >= 1`
       and `spot_num <= spot_den`; `len(label_ids) >= 2` and all distinct; `targets` non-empty, distinct, sorted;
       `steps_h >= 1`; `batch >= 1`; `rounds_max >= 1`; `1000 <= round_deadline_ms <= 86_400_000`.
     - `CheckpointManifest`: `round == 0` iff `predecessor is None`; `round == 0` implies `bundle is None`, both
       slot lists empty and `momentum_reset` False; `round > 0` implies `bundle` and `eval_report` present and `accepted_slots` non-empty,
       sorted, distinct, and disjoint from `rejected_slots`; `heldout_correct` and `heldout_n` both present or both
       absent, and `heldout_correct <= heldout_n`.
     - `TrainReceipt`: `steps_done >= 0`.
     - `EvalReport`: `scores[i].index == i` for every i; `len(heldout_pass) == heldout_n`.
     - `HeadAnnouncement`, `Handover`, `RoundSpec`, `EvalRequest`, `PreflightReport`: none.
  5. Add `artifact_refs(rec) -> tuple[str, ...]` returning `P.artifact_hashes(rec)`.
  6. Add a module-level helper `example_job(**overrides) -> JobManifest` that returns a valid manifest for tests:
     `rank=8, scale_milli=2000, targets=("q_proj","v_proj"), layer_from=0, layer_to=1, n_tensors=4, n_params=64,
     compute_dtype="fp32", label_ids=(1,2), inner_opt="adamw", lr_e9=200_000, wd_e9=0, beta1_e6=900_000,
     beta2_e6=999_000, eps_e12=10_000, warmup_steps=0, batch=4, seq_cap=64, steps_h=10, min_steps=5,
     outer_opt="nesterov", outer_lr_milli=700, outer_mu_milli=900, slots=4, rounds_max=30,
     round_deadline_ms=600_000, min_accept=1, aggregator="mean", clip_milli=2000, value_cap_e6=10_000_000,
     norm_cap_e6=100_000_000, probe_tol_e6=1000, canary_tol_e6=50_000, regress_tol_e6=2_000_000, round_tol_e6=1000,
     drift_cap_e6=1_000_000_000, spot_num=1, spot_den=4, spot_rel_l2_e6=100_000, enforce=True, eval_every=5,
     salt=0`, hashes = SHA-256 hex of the field name, `seed` = 62 zeros then `01`, `job_id` =
     `"123e4567-e89b-42d3-a456-426614174000"`, `coordinator_id="coord-a"`, `created_ms=0`.
     The tolerances are calibrated for the toy objective of T12 (architect, 2026-12-02): `canary_tol_e6` was 1000
     in the first draft, and every honest delta was then rejected as `canary` from round 5 on, because an honest
     delta that corrects a momentum overshoot lowers the toy's canary loss by up to 7,897 millionths (the canary
     loss itself is about 1,287,000 there). 50,000 is about six times that. Tickets T21 to T30 build their test
     manifests from `example_job` and must not lower it. `tests/test_dacp_verify.py::
     test_example_tolerances_fit_the_honest_toy_run` pins this.
  7. Field-name rule (added 2026-12-02, design section 4.2): `CREDENTIAL_WORDS =
     re.compile(r"password|passwd|secret|token|api[_-]?key", re.IGNORECASE)`; `check_field_names(cls)` raises
     `RecordError` when a field name of `cls`, or of a class nested in one of its lists, matches it; `register`
     calls it. The field names are therefore `train_set`, `label_ids` (`JobManifest`), `tok_count`
     (`TrainReceipt`), `tok_per_s`, `vocab_probe` (`PreflightReport`).
Tests:
  - test_every_record_round_trips: one valid instance of each of the nine -> `decode(encode(x)) == x`.
  - test_job_extra_checks: each violated rule in step 4 for `JobManifest` -> `ProtocolError` at construction (seven
    cases, one per rule).
  - test_checkpoint_genesis_rules: genesis with a predecessor -> error; round 3 without bundle -> error; overlap of
    accepted and rejected -> error.
  - test_no_field_can_hold_free_text: for every registered record and every field, the field's kind name is one of
    `int bool enum tuple artifact_hash sha256 nonce uuid worker_id version` -> true.
  - test_artifact_refs_of_checkpoint: lists `job, state, momentum, predecessor, bundle, eval_report` in field order.
  - test_no_field_name_reads_as_a_credential; test_register_refuses_a_credential_like_field_name; and in
    tests/test_dacp_labels.py: the scanner's key-word list equals `CREDENTIAL_WORDS`, no record type gets a
    `secret:` finding from the default scanners even with large values, and a job manifest goes through
    `labels.put_record` scanned and clean.
  - test_caps: a `JobManifest` encodes to under 4096 bytes; an `EvalReport` with 9 scores of 4096 bools is refused
    by the cap (`RecordError`), one with 9 scores of 500 bools is accepted.
Done when: tests/test_dacp_records.py passes.
Must not: add a string kind with a pattern looser than those in `dhca/protocol.py:110-119`.

## T04 — `HDT1` tensor file
Depends on: T01
Files: src/hera/dacp/tensorfile.py (new), tests/test_dacp_tensorfile.py (new)
Do:
  1. Implement design section 4.3 exactly. `MAGIC = b"HDT1"`, `MAX_BYTES = 512 * 1024 * 1024`, `MAX_TENSORS = 4096`,
     `NAME = re.compile(r"[a-z0-9_./-]{1,96}", re.ASCII)`; `class TensorFileError(ValueError)`.
  2. `encode(tensors: Mapping[str, tuple[tuple[int, ...], array.array]], *, salt: int = 0) -> bytes`. Each array has
     typecode `"f"`; its length must equal the product of the shape; 1 or 2 dimensions, each 1..2**31-1. Header =
     `json.dumps({"dtype":"f32","salt":salt,"tensors":[[name,[dims]],...]}, sort_keys=True,
     separators=(",",":")).encode("ascii")`, names in ascending byte order. Data: each array as little-endian
     (`array.byteswap()` on a copy when `sys.byteorder == "big"`).
  3. `decode(data: bytes) -> tuple[dict[str, tuple[tuple[int, ...], array.array]], int]` (tensors, salt). Refuse:
     not bytes; over `MAX_BYTES`; wrong magic; header length past the end; header not ASCII JSON; header that does not
     equal the re-encoded header byte for byte; keys other than `dtype`, `salt`, `tensors`; dtype not `"f32"`; salt
     not an int in 0..4095; names not matching `NAME`, not strictly ascending, more than `MAX_TENSORS`; total length
     not exactly `8 + header_len + 4 * elements`.
  4. `layout(data) -> tuple[tuple[str, tuple[int, ...]], ...]` (names and shapes only, same checks, without building
     arrays); `expected_size(layout_, salt) -> int`; `all_finite(tensors) -> bool` (`math.isfinite` on every value);
     `zeros_like(layout_) -> tensors`; `flat(tensors) -> Iterator[float]` in file order.
  5. `encode_clean(tensors, is_blocked) -> tuple[bytes, int]`: like `records.encode_clean`, salt 0..4095, testing
     only the JSON-quoted hex SHA-256 of the file (not the file body).
Tests:
  - test_reference_vector: the two-tensor file of design section 4.3 -> 112 bytes, SHA-256
    `c95bd158a13c8023b74206a812aec121904953204a203b6f62422e88ff590087`, header exactly
    `{"dtype":"f32","salt":0,"tensors":[["l0.q_proj.b",[2,2]],["l0.v_proj.b",[1,2]]]}`.
  - test_round_trip_and_order_independent: the same tensors given in two dict orders encode to identical bytes;
    `decode` returns equal arrays.
  - test_decode_refuses: one case per refusal in step 3 (twelve cases) -> `TensorFileError`.
  - test_one_extra_byte_and_one_missing_byte_are_refused.
  - test_all_finite: a NaN or +inf value -> False.
  - test_expected_size_matches: `expected_size(layout(b), salt) == len(b)`.
  - test_encode_clean_changes_only_the_salt: with `is_blocked` true for the salt-0 hash only -> salt 1, tensors equal.
Done when: tests/test_dacp_tensorfile.py passes.
Must not: import numpy or safetensors; accept two encodings of one tensor set.

## T05 — `HTK1` token file
Depends on: T04
Files: src/hera/dacp/tensorfile.py, tests/test_dacp_tensorfile.py
Do:
  1. Implement design section 4.5. `TOKEN_MAGIC = b"HTK1"`, `SETS = ("train","probe","canary","regress","heldout")`,
     `MAX_SEQ = 4096`. `@dataclass(frozen=True) class Example: id: int; label: int; tokens: tuple[int, ...]`.
  2. `encode_tokens(sets: Mapping[str, Sequence[Example]], *, salt: int = 0) -> bytes`: header
     `{"salt":salt,"sets":[[name,count],...]}` with only the sets present, in `SETS` order; within a set, examples in
     strictly ascending `id` (raise on a duplicate); each example `struct.pack("<IHH", id, label, n)` then
     `n` tokens as `"<%dI"`; `1 <= n <= MAX_SEQ`; `label <= 65535`; ids and tokens below 2**32.
  3. `decode_tokens(data) -> tuple[dict[str, tuple[Example, ...]], int]` with the mirror-image refusals, including
     trailing bytes, a set name outside `SETS`, sets out of order, ids not ascending, and re-encode equality.
  4. `select(examples, ids: Sequence[int]) -> tuple[Example, ...]`: the examples whose position (0-based index in the
     set) is in `ids`, in the order of `ids`; a position that is not an int in `0..len-1` -> `TensorFileError` (a negative position is
     refused, never wrapped).
Tests:
  - test_tokens_round_trip: two sets with three examples -> decode equals input; bytes identical on re-encode.
  - test_tokens_refusals: eight cases from step 3 -> `TensorFileError`.
  - test_select_keeps_the_given_order: positions `[2, 0]` -> examples 2 then 0.
Done when: tests/test_dacp_tensorfile.py passes.
Must not: store text; a token file holds integers only.

## T06 — Seeds
BLOCKED-ON: DR4
Depends on: T04
Files: src/hera/dacp/seeds.py (new), tests/test_dacp_seeds.py (new)
Do (design section 4.4, formulas exact):
  1. `stream(key: bytes, label: bytes, i: int) -> bytes`.
  2. `a_values(seed: bytes, name: str, count: int, fan_in: int) -> array.array("f")`.
  3. `make_a(seed: bytes, layout_: Sequence[tuple[str, tuple[int, int]]]) -> dict` of tensors: for each `(name,
     (r, fan_in))` the array `a_values(seed, name, r * fan_in, fan_in)`.
  4. `order(seed: bytes, epoch: int, n: int) -> list[int]`.
  5. `slot_window(seed, n, *, round: int, slot: int, slots: int, steps_h: int, batch: int) -> list[int]`; raise
     `ValueError` when `n < steps_h * batch`.
  6. `spot_draw(spot_key: bytes, job_id: str, round: int, delivered: Sequence[int], num: int, den: int) -> int |
     None`: None when not drawn or `delivered` is empty, else the chosen slot. Uses `hmac.new(spot_key, msg,
     hashlib.sha256)`.
Tests:
  - test_stream_vector: key = 31 zero bytes + `01`, label `b"a:l0.q_proj.a"`, i = 0 -> hex
    `f688e11d2b04a93d5141385ddd35b5a548431590c124490e42a1d7a98a617216`.
  - test_a_values_vector: same key, name `"l0.q_proj.a"`, count 4, fan_in 16 -> exactly `[-0.19163867831230164,
    -0.1295698881149292, -0.0679301843047142, 0.07364814728498459]`.
  - test_a_values_are_bounded: 4096 values with fan_in 64 all lie in [-0.125, 0.125].
  - test_order_vector: same key, epoch 0, n 10 -> `[6, 5, 3, 0, 1, 8, 9, 7, 4, 2]`.
  - test_order_is_a_permutation_and_epochs_differ: n = 1000.
  - test_slot_windows_are_disjoint_within_an_epoch: n = 1000, slots 4, steps_h 5, batch 4: the windows of rounds
    0..11 x slots 0..3 inside epoch 0 share no index; a window depends only on (round, slot).
  - test_spot_draw_vector: key = 32 bytes of `0x11`, job id `"123e4567-e89b-42d3-a456-426614174000"`, round 3,
    delivered `[0, 1, 2]`, num 1, den 4 -> slot 0.
  - test_spot_draw_rate: over rounds 0..3999 with num 1, den 4 the number of draws is between 900 and 1100.
Done when: tests/test_dacp_seeds.py passes on macOS and Linux CI.
Must not: use `random` or `secrets`; the module is deterministic.

## T07 — Aggregation maths
BLOCKED-ON: DR4
Depends on: T04
Files: src/hera/dacp/aggregate.py (new), tests/test_dacp_aggregate.py (new)
Do (design section 5.3, exact order of operations):
  1. `fl32(x)`; `l2(values: Iterable[float]) -> float` = `math.sqrt(math.fsum(x * x for x in values))`.
  2. `sub(after, before) -> tensors` element-wise `fl32(a - b)`; both must have equal layouts else `ValueError`.
  3. `norm(tensors) -> float`; `cosine(a, b) -> float` (0.0 when either norm is 0).
  4. `clip_factors(norms: Sequence[float], clip_milli: int) -> list[float]`.
  5. `scale(tensors, f: float) -> tensors` (`fl32(f * x)`; return the input object unchanged when `f == 1.0`).
  6. `mean(deltas: Sequence[tensors]) -> tensors` (left-to-right sum, then divide, then `fl32`); `median(deltas)`.
  7. `outer_step(theta, velocity, delta_bar, *, outer_opt: str, lr_milli: int, mu_milli: int) -> tuple[tensors,
     tensors]` returning `(theta_new, velocity_new)`.
  8. `aggregate_round(theta, velocity, deltas_by_slot: Mapping[int, tensors], manifest) -> tuple[theta_new,
     velocity_new, info]`: sort slots ascending; norms; `clip_factors`; scale; `mean` or `median` per
     `manifest.aggregator`; `outer_step`; `info = {"norms_e6": [...], "factors_e6": [...], "cos_e6": [...]}` (cosine
     of each clipped delta to the mean, each `round(x * 1e6)`).
  9. `to_e6(x: float) -> int` = `round(x * 1_000_000)`.
Tests:
  - test_outer_step_vector: theta `[0, 1]`, velocity `[0, 0]`, delta `[1, -0.5]`, nesterov 700/900 -> theta
    `[1.3300000429153442, 0.33500000834465027]`, velocity `[1.0, -0.5]`; applied again -> theta `[3.2269999980926514,
    -0.6134999990463257]`, velocity `[1.899999976158142, -0.949999988079071]`.
  - test_outer_sgd: same inputs, `outer_opt="sgd"` -> theta `[fl32(0.7), fl32(1 - 0.35)]`, velocity unchanged.
  - test_mean_and_median_small: deltas `[1,2]`, `[3,4]`, `[100,0]` -> mean `[fl32(104/3), 2.0]`, median `[3.0, 2.0]`;
    median of two deltas equals their mean.
  - test_clip_factors: norms `[1, 1, 10]`, clip 2000 -> `[1.0, 1.0, 0.2]`; clip 0 -> all 1.0; a zero norm -> 1.0.
  - test_aggregate_round_is_order_independent: the same slots given in two dict orders -> identical encoded bytes
    (`tensorfile.encode`).
  - test_layout_mismatch_raises.
  - test_bytes_are_stable: aggregate a fixed 3-slot, 64-value case built with `seeds.a_values`; assert the SHA-256
    of the encoded result equals a constant you compute once and paste into the test. CI on macOS and Linux then
    proves cross-platform equality (design DR1, unverified item).
Done when: tests/test_dacp_aggregate.py passes on both CI platforms.
Must not: use `statistics.mean`, `sum()` of floats for norms (use `math.fsum`), or any third-party array library.

## T08 — Verdict code: screening and gates
BLOCKED-ON: DR5
Depends on: T03, T07
Files: src/hera/dacp/verify.py (new), src/hera/dacp/gate.py (new), tests/test_dacp_verify.py (new)
Do (design section 5.2):
  1. `verify.py`: `REASONS = ("size","format","finite","value_cap","norm_cap","receipt","probe","canary","spot")`;
     `@dataclass(frozen=True) class Verdict: ok: bool; reason: str = ""; norm_e6: int = 0`.
  2. `screen(delta_bytes, receipt_bytes, *, round_spec_hash, round_spec, manifest, layout_, expected_size) ->
     Verdict`: the six checks in the listed order; the first failure wins. `receipt.delta` must equal
     `hashlib.sha256(delta_bytes).hexdigest()`.
  3. `probe_verdict(score, head_score, manifest) -> Verdict` and `spot_verdict(worker_delta, evaluator_delta,
     manifest) -> tuple[Verdict, int]` (verdict and `rel_l2_e6`).
  4. `gate.py`: `round_gate(new_score, head_score, genesis_regress_e6, b_norm_e6, manifest) -> Verdict` with reasons
     `probe`, `canary`, `regress`, `drift` in that order; `final_gate(pass_new: Sequence[bool], pass_base:
     Sequence[bool], heldout_ids: Sequence[str], heldout_hash: str, thresholds=promotion.DEFAULTS) ->
     promotion.Decision` exactly as described in section 5.2 (verdict strings `"PASS"` and `"FAIL"`).
  5. Scores are `records.CandidateScore`. All comparisons are on integers.
  6. Decided 2026-12-02 (design section 5.2): `round_gate` uses `round_tol_e6` for `probe` and `canary_tol_e6` for
     `canary` (the same canary rule as `probe_verdict`); `probe_tol_e6` is used only by `probe_verdict`. The caps in
     `screen` and the spot tolerance are compared exactly with `fractions.Fraction` against `x_e6 / 10**6`; the
     reported `norm_e6` is `round(norm * 1e6)` and is also reported when the failure is `norm_cap` or `receipt`.
     `spot_verdict` never raises: a layout mismatch, a non-finite value, an overflow, or a ratio of `2**62`
     millionths or more is `Verdict(False, "spot")` with `rel_l2_e6 = REL_L2_MAX_E6 = 2**62`.
Tests:
  - test_screen_order: a delta that is both the wrong size and non-finite -> reason `size`.
  - test_screen_each_reason: one constructed input per reason `size format finite value_cap norm_cap receipt`.
  - test_screen_receipt_cases: wrong round, wrong slot, wrong state hash, wrong delta hash, `steps_done >
    steps_h`, `steps_done < min_steps`, not yielded but `steps_done < steps_h` -> each `receipt`; a yielded receipt
    with `steps_done == min_steps` -> ok.
  - test_probe_verdict_boundaries: `probe_loss == head + tol` -> ok; `+ tol + 1` -> `probe`; `canary_loss == head -
    tol` -> ok; `- tol - 1` -> `canary`.
  - test_spot_verdict: identical deltas -> ok, 0; a zero delta against a non-zero one -> `spot`, 1_000_000.
  - test_spot_verdict_fails_closed_on_unusable_input: inf, NaN, another layout, a float32 overflow, a ratio beyond
    the record range -> `spot`, `REL_L2_MAX_E6`, no exception.
  - test_round_gate_reasons_and_order.
  - test_final_gate_uses_decide: 40 items, base passes 10, new passes those 10 plus 20 more -> action `promote`,
    rule 8; new equal to base -> `hold`, rule 7; assert the returned object is a `promotion.Decision`.
  - test_no_model_in_verdict_path: AST check that `verify.py` and `gate.py` import nothing from `hera.dacp.trainer`,
    `hera.inference`, `hera.providers`, `hera.decide`.
Done when: tests/test_dacp_verify.py passes.
Must not: read a clock, a file or a database; accept a float from a report.

## T09 — Round and slot state machine
Depends on: T03
Files: src/hera/dacp/rounds.py (new), tests/test_dacp_rounds.py (new)
Do (design section 4.7; style of `dhca/leases.py`):
  1. Enums `SlotState` (OPEN LEASED DELIVERED SCREENED ACCEPTED REJECTED DROPPED), `RoundState` (PLANNED TRAINING
     SCREENING AGGREGATED COMMITTED ROLLED_BACK ABANDONED), `REv` (START ASSIGN LEASE_ENDED DELIVERED SCREEN PROBE
     SPOT TICK EVAL1_DONE GATE RESTART).
  2. Frozen dataclasses `Slot(slot, state, attempt=0, worker_id="", lease_job_id="", reason="", excluded=())`,
     `Round(round, state, slots: tuple[Slot, ...], deadline_ms=None, last_now_ms=0)`, `RoundEvent(kind, now_ms,
     slot=-1, worker_id="", lease_job_id="", status="", reason="")`, `RoundStep(round, actions, log)`.
  3. `MAX_SLOT_ATTEMPTS = 2`. `step(round, ev, *, deadline_ms: int, min_accept: int, enforce: bool) -> RoundStep`
     implementing both tables of section 4.7 row by row. `LEASE_ENDED.status` is one of `accepted`, `failed`,
     `expired`, `blocked`; `accepted` is followed by a separate `DELIVERED` event once the delta is in the store.
     Actions are the strings in the tables: `dispatch`, `screen`, `release`, `count_worker_fault`, `run_eval_1`,
     `aggregate`, `run_eval_2`, `commit_checkpoint`, `replicate`, plus `reload_lease` (one per LEASED slot on
     RESTART). Log kinds as in the tables. ASSIGN returns the action `dispatch`.
  4. Time going backward, an event for an unknown slot, or ASSIGN to a non-OPEN slot raises `RoundError`. A late
     event for a terminal slot or round leaves the state unchanged.
  5. With `enforce=False`, a rejecting PROBE, SPOT or GATE event is logged with the suffix `_would` (for example
     `slot_rejected_would`) and takes the accepting transition. A rejecting SCREEN event always rejects.
  6. `free_slots(round) -> list[int]` (OPEN, ascending); `accepted(round) -> list[int]`.
Tests (table-driven):
  - test_every_table_row: one case per row of both tables -> exact next state, actions and log.
  - test_reopen_then_drop: a slot whose lease expires twice -> OPEN then DROPPED; the first worker is in `excluded`.
  - test_deadline_drops_leased_slots_and_releases_them.
  - test_min_accept: 0 accepted of 3 with `min_accept=1` -> ABANDONED; 1 accepted -> AGGREGATED.
  - test_calibration_mode_never_rejects_on_probe_or_gate_but_does_on_screen.
  - test_spot_mismatch_replaces_the_slot: ACCEPTED + SPOT reject -> REJECTED, action `count_worker_fault`, log
    `slot_replaced`.
  - test_restart_keeps_state_and_asks_to_reload_leases.
  - test_terminal_states_ignore_events; test_time_backward_raises.
Done when: tests/test_dacp_rounds.py passes.
Must not: read a clock or draw randomness; change `dhca/leases.py`.

## T09a — State machine corrections after review
Depends on: T09, T10
Files: src/hera/dacp/rounds.py, src/hera/dacp/store.py (only if a test below needs it), tests/test_dacp_rounds.py,
tests/test_dacp_store.py
Why: the architect's answers of 2026-12-01 (design section 4.7 notes; `DACP-LEDGER.md`, "Architect answers").
Do:
  1. RESTART: keep the exemption from the time-went-backward check and one `reload_lease` per LEASED slot. When the
     round is TRAINING, also set `deadline_ms = ev.now_ms + deadline_ms` (the `deadline_ms` argument of `step`).
     In every other state leave `deadline_ms` as it is.
  2. EVAL1_DONE in SCREENING while any slot is DELIVERED or SCREENED raises `RoundError("slots still awaiting a
     verdict")`. (In any state other than SCREENING it stays a no-op.)
  3. SPOT with status `reject` and `enforce=True` on a SCREENED or ACCEPTED slot: the new `Slot` is
     `state=ACCEPTED, attempt=slot.attempt + 1, worker_id="local", lease_job_id="", reason="spot"`, and `excluded`
     gains the old `worker_id` (once). Actions `("count_worker_fault",)`, log `("slot_replaced",)`. The caller writes
     the old attempt's `dacp_slots` row as REJECTED with reason `spot` before it stores the new round (T24).
     With `enforce=False` nothing changes from today (`slot_replaced_would`, state unchanged).
  4. Add `replaced(round) -> list[int]`: slots, ascending, that are ACCEPTED with `worker_id == "local"`.
Tests (change the existing rows that these steps contradict; do not delete any other case):
  - test_restart_gives_a_training_round_a_fresh_deadline: TRAINING, `deadline_ms=None`, RESTART at now 10 with
    `deadline_ms=60_000` -> `deadline_ms == 60_010`; a TICK at 60_010 then drops the open slots. A SCREENING round's
    `deadline_ms` is unchanged by RESTART.
  - test_a_round_loaded_from_the_store_gets_its_deadline_back_on_restart (tests/test_dacp_store.py): `upsert_round`
    a TRAINING round, `load_round`, feed RESTART -> `deadline_ms` is not None.
  - test_eval1_done_refuses_slots_without_a_verdict: one case with a DELIVERED slot, one with a SCREENED slot ->
    `RoundError`; the table row "screening: too few accepted -> abandoned" uses only terminal slots.
  - test_spot_mismatch_replaces_the_slot: ACCEPTED (attempt 1, worker `w1`, lease `j1`) + SPOT reject, enforce ->
    the exact `Slot` of step 3 with `excluded == ("w1",)`; `accepted(round)` and `replaced(round)` both list it;
    the same from SCREENED. The two SLOT_ROWS spot rows expect ACCEPTED.
  - test_a_replaced_slot_round_trips: write the old attempt as REJECTED, then the round with the replaced slot;
    `load_round` returns the same `Slot` (including `excluded`).
Done when: tests/test_dacp_rounds.py and tests/test_dacp_store.py pass.
Must not: read a clock; change any transition not named here; change the schema.

## T10 — Schema v15 and the DACP store
Depends on: T03, T09
Files: src/hera/store/db.py (new migration step only), src/hera/artifacts/index.py (`REFERENCING_TABLES`),
src/hera/dacp/store.py (new), tests/test_dacp_store.py (new)
Do:
  1. In `db.py` set `SCHEMA_VERSION = 15` and add `if version < 15:` after the v14 step, as one
     `_run_script(conn, "BEGIN;...PRAGMA user_version=15;COMMIT;")` with `IF NOT EXISTS` everywhere. Do not edit any
     earlier step.
  2. Tables (design section 6.2). Use the `_hex64` and `_wid` check fragments of the v12 step. Every hash column is
     `REFERENCES artifacts(hash) ON DELETE RESTRICT`.
     - `dacp_jobs(job_id TEXT PRIMARY KEY, manifest_hash NOT NULL, experiment_id TEXT NOT NULL REFERENCES
       experiments(id), task_id TEXT NOT NULL, spot_key TEXT NOT NULL (64 hex), participants_json TEXT NOT NULL
       (json array), mirrors_json TEXT NOT NULL (json array), status TEXT NOT NULL CHECK IN
       ('created','running','stalled','finished','stopped'), created_at REAL NOT NULL)`; trigger: UPDATE of any
       column other than `status`, `participants_json`, `mirrors_json` aborts; DELETE aborts.
     - `dacp_rounds(job_id REFERENCES dacp_jobs, lineage INTEGER, round INTEGER, state TEXT CHECK IN the seven round
       states, base_checkpoint, started_at REAL, ended_at REAL, eval1_report NULL, eval2_report NULL, reason TEXT
       NOT NULL DEFAULT '', PRIMARY KEY(job_id, lineage, round))`; trigger: a row whose state is COMMITTED,
       ROLLED_BACK or ABANDONED cannot be updated; DELETE aborts.
     - `dacp_slots(job_id, lineage, round, slot, attempt, worker_id (the `_wid` check, or 'local'), lease_job_id
       TEXT, round_spec, state TEXT CHECK IN the seven slot states, delta_hash NULL, receipt_hash NULL, delta_bytes
       INTEGER, norm_e6 INTEGER, cos_e6 INTEGER, probe_loss_e6 INTEGER, canary_loss_e6 INTEGER, verdict TEXT NOT NULL
       DEFAULT '', reason TEXT NOT NULL DEFAULT '', would_reject INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job_id,
       lineage, round, slot, attempt))`; DELETE aborts.
     - `dacp_checkpoints(checkpoint_hash PRIMARY KEY, job_id, lineage, round, predecessor NULL, state_hash,
       momentum_hash, bundle_hash NULL, verified INTEGER CHECK IN (0,1), origin TEXT CHECK IN ('own','imported'),
       created_at REAL)`; trigger: only `verified` may change and only 0 -> 1; DELETE aborts; UNIQUE(job_id, lineage,
       round).
     - `dacp_spot_checks(job_id, lineage, round, slot, evaluator_delta, rel_l2_e6 INTEGER, verdict TEXT, PRIMARY
       KEY(job_id, lineage, round))`; append-only.
     Note: `dacp_checkpoints.job_id` has no foreign key to `dacp_jobs` (an imported chain is stored before the local
     job row exists). `dacp_rounds`, `dacp_slots` and `dacp_spot_checks` do have that foreign key.
     `dacp_slots.worker_id`, `lease_job_id` and `round_spec` are nullable; `dacp_rounds.base_checkpoint` is NOT
     NULL. `load_round` rebuilds `Slot.excluded` and returns `deadline_ms=None`, `last_now_ms=0` (design section
     6.2, column notes).
  3. In `artifacts/index.py` append to `REFERENCING_TABLES`: `("dacp_jobs","manifest_hash")`,
     `("dacp_rounds","base_checkpoint")`, `("dacp_rounds","eval1_report")`, `("dacp_rounds","eval2_report")`,
     `("dacp_slots","round_spec")`, `("dacp_slots","delta_hash")`, `("dacp_slots","receipt_hash")`,
     `("dacp_checkpoints","checkpoint_hash")`, `("dacp_checkpoints","state_hash")`,
     `("dacp_checkpoints","momentum_hash")`, `("dacp_checkpoints","bundle_hash")`,
     `("dacp_spot_checks","evaluator_delta")`.
  4. `dacp/store.py` (imports `sqlite3`, `json`; no clock: callers pass `at`): `insert_job`, `set_job_status`,
     `get_job`, `list_jobs`, `upsert_round(conn, job_id, lineage, round_: rounds.Round, *, base_checkpoint, at,
     reason="")`, `upsert_slot(...)`, `insert_checkpoint`, `mark_verified`, `checkpoints(conn, job_id)`,
     `insert_spot_check`, `load_round(conn, job_id, lineage, round) -> rounds.Round | None`, and
     `canonical_head(conn, job_id) -> str | None` = among `verified = 1` rows the greatest `round`, then the
     greatest `lineage`, then the smallest `checkpoint_hash`.
Tests:
  - test_v14_database_migrates_to_v15_with_rows_unchanged (build a v14 store as `tests/test_dhca_schema.py` builds
    older ones).
  - test_triggers: each UPDATE/DELETE rule in step 2 raises `sqlite3.IntegrityError` or `OperationalError`.
  - test_hash_columns_need_indexed_artifacts: an unindexed hash is refused (foreign key).
  - test_gc_keeps_dacp_referenced_artifacts: an artifact referenced only by `dacp_slots.delta_hash`, older than the
    grace period, is not a gc candidate (`artifacts.gc.plan`).
  - test_canonical_head_rule: rows (round 5, lineage 0, verified), (round 5, lineage 1, verified), (round 6,
    lineage 0, unverified) -> the lineage-1 row; a tie on round and lineage (two jobs excluded) cannot occur
    (UNIQUE), so also test two verified rows with rounds 3 and 4 -> round 4.
  - test_round_round_trips_through_load_round.
Done when: tests/test_dacp_store.py, tests/test_dhca_schema.py and tests/test_artifacts.py pass.
Must not: edit a migration step below 15; store `spot_key` anywhere else.

## T11 — Recording and labelling coordinator-written artifacts
BLOCKED-ON: DR6
Depends on: T02, T04, T10
Files: src/hera/dacp/labels.py (new), tests/test_dacp_labels.py (new)
Do:
  1. `ORIGIN = "local:dacp"`.
  2. `blocked_by(gateway) -> Callable[[bytes], bool]`: returns a function that runs every scanner in
     `gateway.scanners` over the bytes, collects `str(n)` findings, and returns `bool(found) and
     bool(gateway.blocking(found))` (the test of `dhca/dispatch.py:194-201`, on raw bytes).
  3. `record_public(conn, store, data: bytes, *, kind: str, parents: Sequence[str]) -> str`: `parents` are label ids
     (`artifact:<hash>`). Every parent must have a `labels` row with class `public`; otherwise raise
     `LabelRefused` (default-deny, design DR6: M1 is public only). Then `h = store.put(data)`;
     `index.record(conn, store, h, kind=kind, label=RepoClass.PUBLIC, origin=ORIGIN)`; write the label with
     `LabelStore(conn).put(Label(index.label_id(h), RepoClass(row["label"]), h, findings, derived))` where
     `findings` is the sorted union of the parents' `restricted_findings` and of any already on this id, and
     `derived` is the existing `derived_from` followed by the parents not already listed (the pattern of
     `artifacts/outputs.py:55-82`), all in one transaction. Return `h`.
  4. `record_root(conn, store, h: str, *, kind: str, declared_public_by: str) -> None`: for an artifact with no
     parents that a person imported (base model tree, token files, held-out list). `declared_public_by` must match
     `human:?*`. `index.record(..., label=RepoClass.PUBLIC, origin="local:dacp-import")` and a label with
     `derived_from = ("dacp-import:" + declared_public_by,)`.
  5. `scan(conn, store, gateway, h) -> None`: `transfer.scan_artifact(conn, store, h, scanners=gateway.scanners,
     blocking=gateway.blocking, clock=gateway.clock)`; then if the stored label has findings raise
     `Unsendable(h)`.
  6. `put_record(conn, store, gateway, rec, *, kind, parents) -> tuple[str, record]`: `records.encode_clean(rec,
     blocked_by(gateway))`, `record_public`, `scan`; returns the hash and the salted record.
  7. `put_tensors(conn, store, gateway, tensors, *, kind, parents, scan: bool = True) -> str`:
     `tensorfile.encode_clean`, `record_public`, `scan`. With `scan=False` (added 2026-12-02, design section 6.1a)
     the file is stored and labelled but not scanned; it cannot be sent until `labels.scan` passes it, because the
     transfer layer refuses unscanned artifacts. Only for files that never leave the coordinator.
  8. `require_public(conn, hashes) -> None`: raise `LabelRefused` naming the first hash whose indexed label is not
     `public` or that is not indexed.
Tests (with a real `Gateway` built as in `tests/test_dhca_dispatch.py::Coord`, default scanners):
  - test_record_public_refuses_a_non_public_parent: parent labelled `personal` -> `LabelRefused`, nothing stored
    or indexed.
  - test_record_public_refuses_an_unlabelled_parent.
  - test_put_record_salts_until_clean: monkeypatch `blocked_by` to block salts 0 and 1 -> stored record has salt 2,
    is indexed `public`, kind as given, origin `local:dacp`, `scanned_at` set.
  - test_scan_raises_unsendable_when_the_scanner_blocks_the_body.
  - test_put_tensors_is_scanned_and_public.
  - test_record_root_needs_a_human: `declared_public_by="rule:x"` -> `ValueError`.
  - test_labels_never_get_looser: recording bytes already indexed as `proprietary` keeps `proprietary`
    (`index.record` rule) and `require_public` then refuses it.
Done when: tests/test_dacp_labels.py passes.
Must not: call `LabelStore.put` for an id that does not start with `artifact:`; change anything in `privacy/`.

## T12 — Trainer interface, entry point and fake backend
BLOCKED-ON: DR2
Depends on: T03, T05, T06, T07
Files: src/hera/interfaces.py (add one Protocol), src/hera/dacp/trainer/core.py (new),
src/hera/dacp/trainer/__main__.py (new), src/hera/dacp/trainer/fake_backend.py (new), tests/test_dacp_trainer.py (new)
Do:
  1. `interfaces.py`: add
     `class TrainerBackend(Protocol): name: str; def preflight(self, model_dir, job) -> dict: ...; def train(self,
     model_dir, job, a, b, examples, control) -> dict: ...; def evaluate(self, model_dir, job, a, candidates, sets)
     -> list[dict]: ...; def tokenize(self, model_dir, texts) -> list[list[int]]: ...`
     with a docstring: runs only inside `sandbox.run`, on the worker or on the coordinator's own machine; results
     are measurements or claims, never verdicts. `job` is a `records.JobManifest`; `a`, `b`, candidates are tensor
     dicts; `examples`/`sets` are `tensorfile.Example` sequences; `control()` returns `""`, `"throttle"` or
     `"yield"`.
  2. `core.py`:
     - `BACKENDS = {"fake": "hera.dacp.trainer.fake_backend", "mlx": "hera.dacp.trainer.mlx_backend", "torch":
       "hera.dacp.trainer.torch_backend"}`; `load_backend(name)` imports lazily with `importlib` and returns
       `module.Backend()`; an `ImportError` -> exit code 3.
     - `control_reader(control_dir) -> Callable[[], str]`: `"yield"` if the file `yield` exists there, else
       `"throttle"` if `throttle` exists, else `""`; with `control_dir` None always `""`.
     - `run(entry, backend_name, cwd, model_dir, control_dir) -> int`. Exit codes: 0 ok, 2 bad input, 3 backend
       unavailable, 4 backend error. Never raises.
     - entry `train`: read `job.json`, `round.json`, `state.hdt`, `a.hdt`, `shard.tok` from `cwd`; decode strictly;
       require `round.job == sha256(job.json)`, `round.state == sha256(state.hdt)`, `job.a_file ==
       sha256(a.hdt)`, `round.steps_h == job.steps_h` (M1 fixes H per job, design 7.4), the shard's `train` set to
       have `round.shard_examples` examples, and the state layout to pass `layout_for(job, state_layout)`; call `backend.train(...)` which returns `{"b": tensors, "steps_done", "examples",
       "tok_count", "loss_first_e6", "loss_last_e6", "peak_mem_mb", "yielded", "compute_dtype"}`; write
       `out/delta.hdt` = `tensorfile.encode(aggregate.sub(b_after, b_before))` (salt 0) and `out/receipt.json` (a
       `TrainReceipt` with `wall_ms` from `time.monotonic`, `backend` = the backend's `name`, `trainer_version =
       "1"`).
     - entry `eval`: read `job.json`, `eval.json`, `a.hdt`, `sets.tok`, `cand/<i>.hdt` for i in
       `range(n_candidates)`; call `backend.evaluate`; write `out/eval-report.json`.
     - entry `preflight`: write `out/preflight.json` from `backend.preflight`.
     - entry `tokenize`: read `texts.jsonl` (lines `{"id": int, "set": str, "text": str, "label": int}`, at most
       2,000,000 lines, each at most 65,536 bytes) and write `out/tokens.tok` (`HTK1`); truncate each prompt to
       `job.seq_cap` tokens from the left end (keep the last tokens).
     - `layout_for(job, state_layout) -> tuple[(name, (out, r)), ...]` (signature decided 2026-12-02): the
       manifest does not hold the model's widths, so the layout always comes from `state.hdt`
       (`tensorfile.layout(state_bytes)`); `layout_for` checks `len(layout) == job.n_tensors`, every name ends in
       `.b`, and the element total equals `job.n_params`, and returns the layout or raises bad input (exit 2).
  3. `__main__.py`: argparse `--entry {train,eval,preflight,tokenize}`, `--backend`, `--model-dir` (optional),
     `--control-dir` (optional); `sys.exit(core.run(..., cwd=os.getcwd(), ...))`.
  4. `fake_backend.py` (stdlib; the toy objective of the simulation). `class Backend: name = "fake"`.
     - target `t` for a tensor `name` with `count` elements: element `j` = `fl32((u / 2**32) * 2 - 1)` with `u` =
       word `j % 8` of `seeds.stream(bytes.fromhex(job.seed), b"toy:" + name.encode(), j // 8)`.
     - `train`: `RATE = 0.125`. For each step `s` in `range(job.steps_h)`: if `control() == "yield"` and `s >=
       job.min_steps`, stop with `yielded=True`; otherwise every element `b = fl32(b + RATE * (t - b))`. `examples`
       = `steps_done * job.batch`, `tok_count` = sum of token counts of the first `examples` shard examples (cycled),
       `loss_first_e6`/`loss_last_e6` = `loss_e6(b)` before and after, `peak_mem_mb = 1`.
     - `loss_e6(b)` = `round(1e6 * mean((b - t)**2))` over all elements (`math.fsum`); `canary_e6(b)` = same with
       `-t`; `regress_e6(b)` = `round(1e6 * mean(b**2))`.
     - `evaluate`: for candidate `i`: `probe_loss_e6 = loss_e6`, `canary_loss_e6 = canary_e6`, `regress_loss_e6 =
       regress_e6`, `probe_n` = size of the probe set, `probe_correct` = number of flat positions `j < probe_n` with
       `abs(b[j % n] - t[j % n]) < 0.25`; when `sets` holds `heldout`: `heldout_n` = its size, `heldout_pass[k] =
       abs(b[k % n] - t[k % n]) < 0.25`, `heldout_correct` = their count; otherwise 0 and `()`.
     - `preflight`: `device_ok=True`, `mem_total_mb=1024`, `mem_free_mb=1024`, `model_load_ms=0`,
       `steps_per_ks=1_000_000`, `tok_per_s=1_000_000`, `peak_mem_mb=1`, `compute_dtype="fp32"`,
       `vocab_probe` = SHA-256 of `b"fake"`.
     - `tokenize`: each text -> `[b + 1 for b in text.encode("utf-8")]`.
Tests (call `core.run` in-process on a `tmp_path` tree; no sandbox):
  - test_train_writes_delta_and_receipt: a 2-tensor zero state, fake backend -> exit 0; `out/delta.hdt` decodes;
    the receipt decodes, names the right hashes, `steps_done == steps_h`, `yielded` False.
  - test_fake_training_moves_toward_the_target: after one call the probe loss of `state + delta` is below that of
    the state, and equals `round(initial * (0.875 ** (2 * steps_h)))` within 2 units.
  - test_yield_stops_early: a control dir holding `yield` -> `steps_done == min_steps`, `yielded` True.
  - test_bad_inputs_exit_2: wrong state hash in `round.json`; missing file; a non-canonical `job.json`.
  - test_unknown_backend_exits_3: backend `mlx` without the package installed -> 3 (skip if `mlx` is importable).
  - test_eval_report_shape: 3 candidates, sets probe+canary+regress+heldout -> a valid `EvalReport` with 3 scores.
  - test_tokenize_round_trip: 5 lines -> an `HTK1` file with the right sets and labels.
  - test_two_runs_are_byte_identical: the same input twice -> identical `delta.hdt` bytes.
  - test_round_steps_must_equal_the_job_steps: a `round.json` with another `steps_h` -> exit 2, no output.
Done when: tests/test_dacp_trainer.py and tests/test_dacp_boundaries.py pass.
Must not: import a third-party module at module level anywhere; let `core.py` open a network connection or read
outside `cwd`, `model_dir` and `control_dir`.

## T13 — Job spec workload `train`
Depends on: T01
Files: src/hera/inference/__init__.py, tests/test_dacp_jobspec.py (new)
Do:
  1. `WORKLOADS = ("command", "chat", "score", "embed", "train")`; `_LIMITS["train"] = {"wall_s",
     "max_output_bytes"}`.
  2. In `_validate`: for `train`, `model_ref` must be `sha256:<64 hex>` (the existing non-command rule already
     requires `provider:` or `sha256:`; add a check that refuses `provider:` for `train`); `limits` must contain
     `wall_s`.
  3. In `_check_params`: for `train`, `set(params) == {"entry", "backend"}`, `entry` in `("train", "eval",
     "preflight", "tokenize")`, `backend` in `("mlx", "torch", "fake")`, exactly one input, and `determinism ==
     "nondeterministic"`.
     A `train` spec is never routed: `inference/router.py` gets no `PREFERENCE` entry for it and `route` refuses
     it with `no_adapter` (design section 4.6).
  4. Add `TRAIN_ENTRIES` and `TRAIN_BACKENDS` tuples and a helper `train_spec(*, base_model: str, tree: str, entry:
     str, backend: str, wall_s: int) -> JobSpec`.
Tests:
  - test_train_spec_round_trips: `parse_job_spec(encode_job_spec(train_spec(...)))` equals the spec.
  - test_train_spec_refusals: provider model_ref; missing `wall_s`; unknown entry; unknown backend; two inputs;
    `determinism="exact"`; an extra param key; a `cpu_s` limit -> `InferenceRefused("bad_spec")` each.
  - test_existing_workloads_unchanged: run the four existing example specs of `tests/test_inference_command.py`
    through encode/parse (import its helpers if exported, else rebuild one of each).
  - test_command_adapter_still_refuses_train: `CommandAdapter.infer(train_spec(...))` raises
    `InferenceRefused("not_supported")` (existing lines `adapters/command.py:105-106`).
Done when: tests/test_dacp_jobspec.py and every test file matching `tests/test_inference_*.py` pass.
Must not: change `SPEC_VERSION`; let `train` carry `argv` or `env`.

## T14 — Sandbox `gpu=` option (split on 2026-12-02 into T14a and T14b)
Why split: the Seatbelt half must be written against the profile that the SANDBOX-1 fix produces, and SANDBOX-1 can
only be fixed and checked on a real Mac. The bwrap half touches no Seatbelt line and does not wait. Design DR3
point 5 binds T14b only. Tickets that say "Depends on: T14" mean T14a.

## T14a — Sandbox `gpu=` option, bwrap half (`wsl-cuda`)
BLOCKED-ON: DR3
Depends on: T01; OPEN BUGS that must be fixed first: SANDBOX-2 (fixed, `0af9dbb`)
Files: src/hera/sandbox.py, tests/test_dacp_sandbox_gpu.py (new), docs/SANDBOX.md (one new section)
Do:
  1. `GPU_MODES = (None, "wsl-cuda")` (a module constant; T14b adds `"metal"`). Add keyword-only `gpu: str | None =
     None` to `run()` and `_bwrap_command()`. Do not touch `_sbpl_profile` or the `sandbox-exec` branch of `run()`
     except for the check in step 2.
  2. In `run()`, right after the mechanism has been resolved and checked (after the existing `SandboxUnavailable`
     checks, before any directory or process is created): a `gpu` not in `GPU_MODES` raises `ValueError("unknown
     gpu mode")` (so `gpu="metal"` raises until T14b); `gpu="wsl-cuda"` with mechanism `sandbox-exec` raises
     `ValueError`; with mechanism `none` (only possible with `allow_unsandboxed=True`) `gpu` is ignored: no bind
     and no environment variable.
  3. `_bwrap_command(gpu="wsl-cuda")`: immediately after the existing `"--dev", "/dev"` pair insert
     `"--dev-bind-try", "/dev/dxg", "/dev/dxg"`; immediately after the system `--ro-bind` loop (the `for d in
     system` loop) add `"--ro-bind-try", "/usr/lib/wsl", "/usr/lib/wsl"`. With `gpu=None` the returned list must be
     identical to what it is today. `_bwrap_command` raises `ValueError` for any other non-None value.
  4. In `run()`: when the mechanism is `bwrap` and `gpu == "wsl-cuda"`, `child_env.setdefault("LD_LIBRARY_PATH",
     "/usr/lib/wsl/lib")`, after `_scrubbed_env` and before the command is built.
  5. Add a "GPU access (opt-in)" section to `docs/SANDBOX.md`: the one mode that exists (`wsl-cuda`), the exact two
     binds and the one variable, that it is untested until the live check below passes, that `gpu` is set only by
     `hera.dacp` callers from the worker's or coordinator's own config and never by a coordinator's job spec, and
     that the macOS mode (`metal`) is ticket T14b and does not exist yet.
Tests (pure: they call `_bwrap_command` and inspect the list; `run()` is called only where noted):
  - test_bwrap_unchanged_without_gpu: `_bwrap_command(...)` without `gpu` and with `gpu=None` return equal lists,
    and neither contains `/dev/dxg`, `/usr/lib/wsl` or `--dev-bind-try`.
  - test_bwrap_wsl_cuda_order: `--dev-bind-try /dev/dxg /dev/dxg` directly follows `--dev /dev`; `--ro-bind-try
    /usr/lib/wsl /usr/lib/wsl` is present exactly once and comes before `--proc`; `--unshare-all` is still the
    second element; removing those six elements gives exactly the `gpu=None` list.
  - test_unknown_gpu_raises: `run([...], cwd=tmp_path, gpu="cuda", mechanism="none", allow_unsandboxed=True)` ->
    `ValueError`; the same for `gpu="metal"` (not a mode until T14b).
  - test_wrong_mechanism_raises: `gpu="wsl-cuda"` with `mechanism="sandbox-exec"` -> `ValueError` (monkeypatch
    `sys.platform` and `os.access` so the mechanism check passes; nothing is executed because the error comes
    first).
  - test_unsandboxed_run_ignores_gpu: `run([sys.executable, "-c", "import os; print(os.environ.get(
    'LD_LIBRARY_PATH', 'unset'))"], cwd=tmp_path, gpu="wsl-cuda", mechanism="none", allow_unsandboxed=True)`
    prints `unset`.
  - test_ld_library_path_is_set_only_with_wsl_cuda: monkeypatch `subprocess.Popen` in `hera.sandbox` with a spy
    that records `env` and raises `OSError`, and `shutil.which` to return `/usr/bin/bwrap`; with
    `mechanism="bwrap", gpu="wsl-cuda"` the recorded env has `LD_LIBRARY_PATH == "/usr/lib/wsl/lib"`, with
    `gpu=None` it has no such key. (If `run()` wraps the `OSError`, assert on the spy only.)
  - test_seatbelt_profile_is_untouched: `inspect.signature(sandbox._sbpl_profile)` has no `gpu` parameter (T14b
    adds it), and `tests/test_sandbox.py` passes unchanged.
  - test_network_still_denied_with_gpu (skips unless `shutil.which("bwrap")` and the existing bwrap smoke test of
    `tests/test_sandbox.py` can run here): under real bwrap with `gpu="wsl-cuda"`, a Python child that opens a
    TCP socket to 1.1.1.1:53 fails, and the child cannot list the caller's home directory.
Done when: tests/test_dacp_sandbox_gpu.py and tests/test_sandbox.py pass.
Must not: add any other bind, device, allow rule or environment variable; make `gpu` default to anything but None;
change one character of `_sbpl_profile`; accept `"metal"`; relax a file or network rule to make a live check pass.
Live-device check (opt-in, WSL2 PC): inside `sandbox.run(gpu="wsl-cuda", limits=Limits(memory_mb=None))`, `python -c
"import torch; print(torch.cuda.is_available()); print(float((torch.ones(512,512,device='cuda') @
torch.ones(512,512,device='cuda')).sum()))"`; expected `True` and `134217728.0`. If it prints `False` or fails,
record stderr in full and stop: do not add binds.

## T14b — Sandbox `gpu=` option, Seatbelt half (`metal`)
BLOCKED-ON: DR3
Depends on: T14a; OPEN BUGS that must be fixed first: SANDBOX-1 (in the "Fixed" list of `OPEN-BUGS.md`, with its
`HERA_TEST_REAL_KEYCHAIN=1` test passed on a Mac and recorded in `LIVE-DEVICE-LEDGER.md`). Not startable in CI.
Files: src/hera/sandbox.py, tests/test_dacp_sandbox_gpu.py, docs/SANDBOX.md (the section of T14a)
Do:
  1. `GPU_MODES = (None, "metal", "wsl-cuda")`. Add keyword-only `gpu: str | None = None` to `_sbpl_profile()` and
     pass it from the `sandbox-exec` branch of `run()`. `gpu="metal"` with a mechanism other than `sandbox-exec`
     raises `ValueError` (mechanism `none` with `allow_unsandboxed=True` ignores it, as in T14a).
  2. `_sbpl_profile(gpu="metal")`: append exactly these two lines after every other rule about `mach-lookup`,
     `mach*` or `iokit*` that the profile contains at that time (including everything the SANDBOX-1 fix added: its
     `(deny mach-lookup)` and its allow list), and before the final `deny file-read-data` block:
     `(allow iokit-open (iokit-user-client-class "AGXDeviceUserClient"))`
     `(allow mach-lookup (global-name "com.apple.MTLCompilerService"))`
     Do not route the second line through the SANDBOX-1 allow list (`_MACH_ALLOW` / `mach_extra`): it must exist
     only when `gpu="metal"`. `com.apple.MTLCompilerService` must not be in `_MACH_NEVER`; if it is, stop and write
     a question. With `gpu=None` the profile text must be byte-identical to what it was before this ticket.
  3. Update the `docs/SANDBOX.md` section: the second mode, its two rules, untested until the live check passes.
Tests:
  - test_profile_unchanged_without_gpu: `_sbpl_profile(...)` without `gpu` and with `gpu=None` are equal strings.
  - test_metal_adds_exactly_two_lines_in_the_right_place: the two lines are present once each; removing them gives
    exactly the `gpu=None` profile; no line containing `mach-lookup`, `mach-register` or `iokit` comes after them;
    the final `(deny file-read-data ...` block still comes after them.
  - test_metal_with_bwrap_raises; test_wsl_cuda_with_sandbox_exec_still_raises; the T14a tests still pass, except
    that `gpu="metal"` is no longer "unknown" (change that one assertion to the mechanism error) and
    test_seatbelt_profile_is_untouched is replaced by test_profile_unchanged_without_gpu.
  - test_network_still_denied_with_metal (macOS with `sandbox-exec` only): a Python child that opens a TCP socket to
    1.1.1.1:53 fails under `gpu="metal"`.
  - test_keychain_still_closed_with_metal: macOS only and only with `HERA_TEST_REAL_KEYCHAIN=1` (the pattern of
    `tests/test_open_sandbox.py:35-36`): `security dump-keychain` inside the sandbox with `gpu="metal"` returns no
    keychain item.
Done when: tests/test_dacp_sandbox_gpu.py, tests/test_sandbox.py and the SANDBOX-1 test pass on the Mac.
Must not: add any other allow rule; weaken or reorder a rule the SANDBOX-1 fix added; make `gpu` default to
anything but None; relax a file, network or mach deny to make a live check pass.
Live-device check (opt-in, Mac): `HERA_TEST_REAL_GPU=1` then run, inside `sandbox.run(gpu="metal", read_only=[the
venv])`, `python -c "import mlx.core as mx; a = mx.ones((512,512)); print(float((a @ a).sum()))"`; expected output
`134217728.0`, exit 0. Then the same with `gpu=None`; expected: a crash or abort (this confirms the two rules are
what grants access). Record both. If the first fails, try nothing else: record stderr and the fallback class
named in design DR3 (`IOGPUDeviceUserClient`) as a question for the owner.

## T15 — Worker: run `train` jobs
BLOCKED-ON: DR2, DR3
Depends on: T12, T13, T14a; OPEN BUGS that must be fixed first: SANDBOX-2, ARTIFACTS-5 (both fixed)
Files: src/hera/worker/runtime.py, src/hera/worker/server.py, tests/test_dacp_worker.py (new)
Do:
  1. `LocalWorkerRuntime.run` gains keyword-only `gpu: str | None = None`, `read_only: Sequence[str] = ()`,
     `limits_obj: sandbox.Limits | None = None` (when given it replaces `_check_limits(limits)`), all passed through
     `_execute` to `sandbox.run`. Defaults keep today's behaviour exactly.
  2. `WorkerConfig` gains: `train_enabled: bool = False`, `train_backends: tuple = ()` (subset of `("mlx", "torch",
     "fake")`; JSON list accepted), `train_gpu: str = ""` (`""` or a non-None member of `sandbox.GPU_MODES`: read the tuple, do
     not copy it, so `"metal"` is refused until T14b adds it), `models_root: str = ""`,
     `control_dir: str = ""`. Validation in `__post_init__`: with `train_enabled` the mode must be `jobs`,
     `train_backends` non-empty, `models_root` and `control_dir` non-empty; without it all four must be at their
     defaults. So a `serve` or `mirror` worker with any train setting is refused (this completes T16, whose mirror
     check could only cover the serve settings).
  3. `WorkerService.__init__` receives these five values. `_plan(spec_hash)`:
     - keep the `command` path unchanged;
     - for `spec.workload == "train"`: refuse `unsupported` unless `train_enabled`, `spec.params["backend"] in
       train_backends`, `spec.requires == {}` and `wall_s <= max_wall_s`;
     - resolve the model: `tree = spec.model_ref[7:]`; `model_dir = <models_root>/<tree>`; if that directory does
       not exist: if `store.has(tree)` then `store.materialize(tree, model_dir + ".tmp")` followed by `os.rename` to
       `model_dir` (materialize re-hashes every member); else refuse with reason `unsupported`. For entry
       `tokenize` and backend `fake` the model directory is not required: pass none.
     - argv = `[sys.executable, "-m", "hera.dacp.trainer", "--entry", entry, "--backend", backend]` plus
       `["--model-dir", model_dir]` when resolved, plus `["--control-dir", control_dir]`;
     - limits object = `sandbox.Limits(wall_s=wall, cpu_s=min(wall * (os.cpu_count() or 1), 2**31 - 1),
       memory_mb=None, max_procs=512, max_output_bytes=2_000_000, max_file_mb=4096)`;
     - read-only paths = the `hera` package directory (`os.path.dirname(os.path.realpath(hera.__file__))`) and
       `control_dir`, plus `model_dir` when resolved; `gpu = train_gpu or None`, but `None` when backend is `fake`.
     - return a 6-tuple `(argv, tree_input, limits_dict_or_None, limits_obj, read_only, gpu)`; adapt `_on_offer` and
       `_run_job` to pass the extras to `runtime.run`.
  4. `_run_job`: after an `ok` result, compute `extra` = the output-tree entries whose path is exactly one of
     `out/delta.hdt`, `out/receipt.json`, `out/preflight.json`, `out/eval-report.json`, `out/tokens.tok` (from
     `result["outputs"]`), and store it in the outcome as `extra_outputs` (list of `{hash, size}`), only when the
     job's workload is `train`.
  5. `_on_result` (decided 2026-12-02, design section 4.6): for a `train` job the outputs are exactly record,
     stdout, stderr (all three, in that order, **without** dropping an entry whose hash equals an earlier one), then
     the `extra_outputs` entries in the path order of step 4, each listed even if its hash was listed before. The
     coordinator reads `outputs[3:]` by position (T17). For a `command` job keep today's code unchanged (it drops
     duplicate hashes among the three). The outcome must record the workload so `_on_result` can tell.
  6. Yield flag: `WorkerService.set_control(state: str)` creates or removes the files `yield` and `throttle` in
     `control_dir` (`""` removes both). At `__init__` remove both.
  7. `_on_offer`: when `train_enabled` and the spec is a `train` job with entry `train` and
     `self.eligible()` is False, answer `busy`. `eligible` is a `Callable[[], bool]` constructor argument,
     default `lambda: True` (T31 supplies the real one).
Tests (in-process `WorkerService`, backend `fake`, `allow_unsandboxed=True` where no mechanism exists):
  - test_command_jobs_unchanged: an existing command job gives the same `ResultReply.outputs` as before (three).
  - test_train_job_lists_delta_and_receipt: offer a `train`/`fake` spec over a valid input tree -> poll `done` ->
    `ResultReply.outputs` has 5 entries; the 4th and 5th are the delta and the receipt; `blob/get` returns bytes
    that decode. The fake trainer prints nothing, so stdout and stderr are both empty and entries 2 and 3 carry the
    same hash: assert that, and that the reply still decodes (`P.decode`).
  - test_preflight_job_lists_four_outputs: entry `preflight` -> record, stdout, stderr, `out/preflight.json`.
  - test_train_refused_when_disabled / when backend not enabled / when `requires` non-empty / when `wall_s` too
    large -> `refused`, `unsupported`.
  - test_missing_model_is_refused_and_a_stored_model_is_materialized_once: backend `torch` with a tree not in the
    store -> refused; put a 2-file tree in the store -> accepted plan, the directory exists and a second plan does
    not re-materialize (spy).
  - test_argv_is_built_by_the_worker: no value from the spec other than `entry` and `backend` (both from closed
    enums) appears in argv.
  - test_not_eligible_answers_busy; test_set_control_creates_and_removes_files.
  - test_config_validation: each rule of step 2, including `mode = "mirror"` or `"serve"` with `train_enabled`
    or any other train setting -> `ValueError`, and `train_gpu = "metal"` -> `ValueError` while
    `"metal" not in sandbox.GPU_MODES`.
Done when: tests/test_dacp_worker.py, tests/test_worker_server.py, tests/test_worker_runtime.py and
tests/test_hunt9_runtime.py pass.
Must not: take argv, environment, a path or a GPU mode from the coordinator; import `hera.dacp.coordinator`,
`hera.privacy.gateway` or any network module in `worker/runtime.py` (its import test must stay green).
Live-device check (opt-in, each machine): start the worker with `train_enabled`, backend `fake`, and run
`hera dacp preflight --worker <id> --backend fake`; expected `device_ok true`. Proves the sandboxed
`python -m hera.dacp.trainer` can read the installed `hera` package on that machine.

## T16 — Worker `mirror` mode
BLOCKED-ON: DR1
Depends on: T02
Files: src/hera/worker/server.py, src/hera/dhca/protocol.py (one enum value), src/hera/dhca/scheduler.py (one
validator), tests/test_dacp_mirror_mode.py (new)
Do:
  1. `protocol.py:211`: `mode: str = _f(_enum("jobs", "serve", "mirror"))`.
  2. `scheduler.py:113`: `"mode": lambda v: v in ("jobs", "serve", "mirror")`. The mode filter at line 382 already
     makes a mirror ineligible for any job (`rec["mode"] != job["mode"]`).
  3. `worker/server.py`: `WorkerConfig.mode` accepts `"mirror"`; with it, every serve setting and every train
     setting must be at its default. `WorkerService.handle`: in mirror mode serve `probe`, `blob/has`, `blob/put`,
     `blob/get` normally. `_on_offer` in mirror mode returns `refused` / `wrong_mode` before anything else.
     `poll`, `result`, `release` reach the lease slot as today (they answer `unknown_job`).
  4. A mirror never constructs a job thread: assert in `_run_job` that `self.mode == "jobs"`.
Tests:
  - test_mirror_refuses_every_offer: a valid command offer and a valid train offer -> `refused`, `wrong_mode`; no
    thread started; the sandbox is never called (spy on `sandbox.run`).
  - test_mirror_stores_and_serves_blobs: `blob/put` of a 2.5 MiB object in three slices, then `blob/has` present,
    then `blob/get` returns the bytes.
  - test_probe_reports_mirror_and_decodes.
  - test_scheduler_never_assigns_a_mirror: a snapshot with one mirror worker -> `assign` is blocked with reason
    `mode` for it.
  - test_mirror_config_refuses_train_and_serve_settings.
  - test_scan_table_still_matches: importing `hera.dhca.protocol` does not raise (`_check_scan_table`).
Done when: tests/test_dacp_mirror_mode.py, tests/test_worker_server.py, tests/test_dhca_protocol.py,
tests/test_dhca_scheduler.py pass.
Must not: let a mirror run any process; add a request kind.
Note (2026-12-02): as built, the mirror-mode config check covers the serve settings only, because the train
settings do not exist before T15. Confirmed; T15 step 2 adds the train half ("without `train_enabled` all four
must be at their defaults", and `train_enabled` needs mode `jobs`).

## T17 — Dispatcher hooks: pinned worker, stepping, `train` specs, size caps
Depends on: T13; OPEN BUGS that must be fixed first: DHCA-1, DHCA-2, DHCA-3
Files: src/hera/dhca/dispatch.py, tests/test_dacp_dispatch_hooks.py (new)
Do:
  1. `Job` gains two fields: `pin_worker: str = ""` (validated with `P.WORKER_ID` when non-empty; `"local"` is
     refused) and `expect_sizes: tuple[int, ...] = ()`, the sizes allowed for outputs beyond the first three
     (record, stdout, stderr): a positive value is an exact size, a value `-N` means "any size up to N".
  2. `run_job`: accept `spec.workload in ("command", "train")` (line 477). A `train` job requires `pin_worker`.
  3. `_pick`: when `run.job.pin_worker` is set, the candidate order is exactly `(pin_worker,)` if that worker is in
     the snapshot's ranked list, else empty; never sleep and never fall back to local: return None (BLOCKED) as soon
     as the pinned worker is excluded, tried or absent.
  4. Split `run_job` without changing its behaviour: `start(job) -> _Run` (everything before the `while True`) and
     `advance(run) -> JobOutcome | int` (one pass of the loop body: returns a `JobOutcome` when terminal or BLOCKED,
     else the number of milliseconds the caller may wait, where the current code calls `self.sleep`). `run_job`
     becomes `run = self.start(job)` then a loop calling `advance` and `self.sleep(ms / 1000)`.
  5. `_verify`: for a `train` job, before any download, require `len(reply.outputs) >= 3` (the worker always
     lists record, stdout, stderr first, repeating a hash when two are equal: T15 step 5; decided 2026-12-02, so
     `outputs[3:]` can never start one place early), `len(reply.outputs) <= 3 + len(expect_sizes)` and
     that every size in `reply.outputs[3:]` can be matched to a distinct entry of `expect_sizes` (exact entries
     first, then `-N` entries); otherwise return `"mismatch"`. (DHCA-2's fix caps the first three and the tree;
     keep that.)
  6. Add `Dispatcher.censor(run) -> None`: `self._feed(run, Event(Ev.BUDGET, self.clock_ms()))`. It ends a held
     lease as BUDGET_CENSORED and sends `release` (the existing rule-7 path, `leases.py:155-158`); the DACP round
     driver uses it when a round deadline passes.
  7. `JobOutcome` is unchanged. A caller finds a `train` job's files through the accepted record:
     `manifest.load_tree(artifacts, outcome.record["tree"])` lists `out/delta.hdt` and the other output paths with
     their hashes, and the listed ones were adopted into the store by `_verify`.
Tests (harness of `tests/test_dhca_dispatch.py`):
  - test_run_job_behaviour_unchanged: rerun three existing scenarios through the refactored `run_job` (accepted,
    worker death with local fallback, busy worker moves down the list) with identical event kinds.
  - test_pinned_job_goes_only_to_that_worker: two workers, pin the second -> the first receives no request.
  - test_pinned_job_is_blocked_not_rerouted: the pinned worker answers `busy` -> outcome `BLOCKED`, no offer to
    another worker, no local run, no sleep (assert on the injected `sleep`).
  - test_advance_never_sleeps: drive a job with `start`/`advance` only; the injected `sleep` is never called.
  - test_two_runs_interleave: `start` two pinned jobs on two workers and alternate `advance` -> both ACCEPTED.
  - test_train_output_sizes_are_checked_before_download: a `train` result whose 4th output has an unexpected size
    -> `mismatch` with zero `blob/get` requests for it.
  - test_a_train_result_must_list_the_three_leading_slots: a `train` reply cut to two outputs -> `mismatch`, no
    `blob/get`; test_equal_stdout_and_stderr_listed_twice_are_accepted.
  - test_train_job_needs_a_pin; test_local_cannot_be_pinned.
  - test_censor_ends_a_running_lease_and_releases_the_worker: state BUDGET_CENSORED, one `release` request sent, no
    reliability outcome recorded.
  - test_accepted_train_job_tree_names_the_delta: `load_tree` of the accepted record's tree has `out/delta.hdt`,
    and that hash is in the coordinator's store and indexed with origin `worker:<id>`.
Done when: tests/test_dacp_dispatch_hooks.py, tests/test_dhca_dispatch.py, tests/test_dhca_failures.py,
tests/test_dhca_conformance.py pass.
Must not: change any lease transition; let a `train` job run on `local` through the dispatcher; write a receipt or a
verdict here.

## T18 — Checkpoint chains
Depends on: T07, T08, T10, T11
Files: src/hera/dacp/checkpoints.py (new), tests/test_dacp_checkpoints.py (new)
Do:
  1. `bundle_encode(deltas_by_slot) -> tensors` (prefix every name with `s<slot>/`) and `bundle_decode(tensors) ->
     dict[int, tensors]` (refuse a name without the prefix or a slot above 7).
  2. `genesis(conn, store, gateway, manifest_hash, manifest, layout_, *, at: float | None = None) -> str` (`at`
     is the `created_at` of the row; None means `gateway.clock()`; `store` is the artifact store and the row is
     written with `dacp.store.insert_checkpoint(conn, ...)`): state = zeros, momentum = zeros (both
     via `labels.put_tensors`, kind `checkpoint`, parent the manifest); a `CheckpointManifest(round=0, lineage=0,
     steps_total=0, wire_bytes_total=0, probe_loss_e6=0, ...)` via `labels.put_record`; `store.insert_checkpoint(...,
     verified=1, origin="own")`. Note that the manifest's `genesis_state` must equal the zero state's hash; the
     caller (T21) builds the manifest after the zero state.
  3. `commit(conn, store, gateway, *, job, predecessor_hash, theta, velocity, deltas_by_slot, rejected_slots,
     eval_report_hash, probe_loss_e6, heldout, steps_total, wire_bytes_total, lineage, coordinator_id,
     momentum_reset: bool, at, delta_hashes: Mapping[int, str] | None = None) -> str`:
     put state, momentum, bundle (parents: the manifest and, for each slot in `delta_hashes`, that delta's
     `artifact:<hash>` label id), then the record; insert the row `verified=1, origin="own"`.
     `job` is the `JobManifest` record exactly as stored (the salted record that `labels.put_record` returned), so
     `records.record_hash(job)` is the manifest hash. `delta_hashes` maps a slot to the stored delta it came from
     (the worker's, or the evaluator's for a replaced slot); the round driver (T23) always passes it, so the
     bundle's label derives from the deltas; None is for tests only.
  4. `load(store, checkpoint_hash) -> CheckpointManifest`; `walk(store, head_hash) -> list[(hash,
     CheckpointManifest)]` from head back to genesis; refuse a chain longer than 100,000, a missing object, a round
     that is not predecessor + 1, or a change of `job`.
  5. `recompute(store, manifest, prev: CheckpointManifest, cur: CheckpointManifest) -> bool`: decode the previous
     state and momentum (use an all-zero momentum of the same layout when `cur.momentum_reset`) and `cur.bundle`; require the bundle's slots to equal `cur.accepted_slots`;
     `aggregate.aggregate_round`; True iff `sha256(tensorfile.encode(theta, salt=s))` equals `cur.state` for the
     salt `s` stored in the file named by `cur.state`, and likewise for momentum.
  6. `verify_chain(store, head_hash, manifest, *, evaluate: Callable[[str], Verdict] | None) -> tuple[str | None,
     int]`: steps 1 to 5 of design section 6.4; returns the newest hash that passes and the number of rounds whose
     recompute matched. `evaluate(state_hash)` is injected (None = skip step 5) and returns an object with `.ok`.
     The first round whose `recompute` is False ends the trusted prefix: later rounds are never evaluated or
     adopted. `evaluate` is asked newest first inside the prefix, genesis included. The returned count is the
     number of rounds in the prefix (design section 6.4). Only `store.get` is used. Genesis check: state all zeros and
     `a_file` bytes equal `tensorfile.encode(seeds.make_a(seed, a_layout), salt=<stored salt>)`.
  7. `move_head_pin(conn, job_id, new_hash, *, at)`: `index.unpin` the old `dacp:<job_id>:head` pin if any, then
     `index.pin(conn, new_hash, "dacp:<job_id>:head", actor="rule:dacp-head")`.
Tests (toy sizes, fake numbers, real store and index):
  - test_commit_then_recompute_is_true.
  - test_recompute_detects_a_changed_delta / a changed state / a wrong accepted list.
  - test_recompute_honours_momentum_reset: a checkpoint committed from zero momentum with `momentum_reset=True`
    recomputes True; the same record with the flag flipped recomputes False.
  - test_walk_refusals: a missing predecessor object; a round gap; a different job hash mid-chain.
  - test_verify_chain_returns_head_when_all_pass; test_verify_chain_walks_back_when_evaluate_rejects_the_head;
    test_verify_chain_stops_at_a_round_that_does_not_recompute.
  - The job manifest in these tests is stored with `labels.put_record` (scanned), never `record_public`.
  - test_genesis_must_be_zero_and_a_must_match_the_seed: includes a whole self-consistent chain whose manifest
    names an `A` built from another seed (every round recomputes, yet `verify_chain` returns `(None, 0)`).
  - test_head_pin_moves_and_gc_keeps_the_head: after `move_head_pin` the old head is unpinned, the new one pinned.
  - test_bundle_round_trip_and_refusals.
Done when: tests/test_dacp_checkpoints.py passes.
Must not: trust any number inside a foreign checkpoint record; delete a checkpoint.

## T19 — Yield and settings policy
Depends on: T03
Files: src/hera/dacp/eligibility.py (new), tests/test_dacp_eligibility.py (new)
Do (design sections 7.2 and 7.3):
  1. `@dataclass(frozen=True) class Sample: on_battery: bool | None; thermal_state: str | None; cpu_load_1m_milli:
     int | None; cores: int; mem_free_mb: int | None`.
  2. `@dataclass(frozen=True) class Policy: load_pause_milli_per_core: int = 900; mem_floor_mb: int = 1024;
     resume_after_ms: int = 180_000`.
  3. `@dataclass(frozen=True) class State: mode: str = "RUN"; eligible_since_ms: int | None = None`.
  4. `decide(sample, state, now_ms, policy=Policy()) -> State` with modes `RUN`, `THROTTLE`, `PAUSE` and the rules of
     section 7.2: any pause condition -> `PAUSE` with `eligible_since_ms=None`; otherwise if the previous mode was
     `PAUSE`: set `eligible_since_ms` to `now_ms` if it was None, stay `PAUSE` until `now_ms - eligible_since_ms >=
     resume_after_ms`; then `THROTTLE` if `thermal_state == "fair"` else `RUN`. A None field never pauses.
  5. `control_for(mode) -> str`: `RUN` -> `""`, `THROTTLE` -> `"throttle"`, `PAUSE` -> `"yield"`.
  6. `settings(batch: int, mem_free_mb: int, peak_mb_at_1: int, mb_per_extra_example: int) -> dict` =
     `{"micro_batch": mb, "accumulate": batch // mb, "grad_checkpoint": mb < 2}` with `mb` the largest of 8, 4, 2,
     1 that divides `batch` and satisfies `peak_mb_at_1 + (mb - 1) * mb_per_extra_example <= mem_free_mb * 80 //
     100`; if none fits, `mb = 1`.
Tests:
  - test_each_pause_condition; test_unknowns_never_pause; test_fair_throttles.
  - test_resume_needs_three_minutes: PAUSE at t=0, eligible samples at 10 s steps -> PAUSE until 180 s, RUN at 180
    s; an ineligible sample at 100 s restarts the wait.
  - test_settings_table: `(8, 8200, 3000, 500)` -> mb 8; `(8, 6000, 3000, 500)` -> mb 4 (3000+1500 <= 4800);
    `(8, 3000, 3000, 500)` -> mb 1 with `grad_checkpoint` True; `(6, 100000, 1, 1)` -> mb 2.
Done when: tests/test_dacp_eligibility.py passes.
Must not: read the clock or the machine; this module is pure.

## T20 — Local sandboxed runs on the coordinator
Depends on: T12, T14a
Files: src/hera/dacp/localrun.py (new), tests/test_dacp_localrun.py (new)
Do:
  1. `@dataclass(frozen=True) class LocalConfig: backend: str; gpu: str | None; model_dir: str | None;
     allow_unsandboxed: bool = False; wall_s: int = 3600`. `gpu` must be in `sandbox.GPU_MODES` (read the tuple; a
     value outside it raises `ValueError` at construction).
  2. `run_entry(store, entry: str, tree_id: str, cfg: LocalConfig, *, work_root) -> dict`: make a fresh directory
     under `work_root`; `store.materialize(tree_id, cwd)`; build argv exactly as T15 step 3 (without
     `--control-dir`); call `sandbox.run(argv, cwd=cwd, limits=Limits(wall_s=cfg.wall_s, cpu_s=min(cfg.wall_s *
     (os.cpu_count() or 1), 2**31 - 1), memory_mb=None, max_procs=512, max_file_mb=4096), read_only=[<hera package
     dir>] + ([cfg.model_dir] if cfg.model_dir else []), gpu=(None if cfg.backend == "fake" else cfg.gpu),
     allow_unsandboxed=cfg.allow_unsandboxed)`; return `{"exit": returncode, "timed_out": bool, "files": {relpath:
     bytes}}` for the files under `cwd/out/` (each at most 64 MiB, at most 16 files), then delete the directory
     (use the chmod-then-rmtree approach of `worker/runtime.py:156-182`, reimplemented here: do not import
     `hera.worker`).
  3. `evaluate(conn, store, gateway, job_hash, manifest, candidates: Sequence[str], sets: Sequence[str], cfg, *,
     work_root) -> tuple[str, EvalReport]`: build the `eval` input tree of design section 4.6 in a temp directory
     (`job.json` = stored manifest bytes, `eval.json` via `labels.put_record`, `a.hdt`, `sets.tok`, `cand/<i>.hdt`
     copied from the store), `store.put_tree`, `run_entry("eval")`, strictly decode `out/eval-report.json`, require
     `report.job == job_hash`, `report.request ==` the request hash and `len(scores) == len(candidates)`; store the
     report with `labels.record_public(kind="evaluation", parents=[manifest, each candidate])`; return its hash and
     the record. A non-zero exit, timeout or decode failure raises `LocalRunError`.
  4. `recompute_slot(conn, store, gateway, round_tree_id, cfg, *, work_root) -> bytes`: `run_entry("train")` on the
     slot's own input tree; return the bytes of `out/delta.hdt`.
Tests (backend `fake`; mechanism real where available, else `allow_unsandboxed=True`):
  - test_evaluate_returns_scores_for_each_candidate; test_report_for_another_job_is_refused (tamper `job.json`).
  - test_nonzero_exit_raises_local_run_error; test_workdir_is_removed_even_after_a_chmod_000.
  - test_recompute_slot_equals_the_worker_delta_for_the_fake_backend (byte-identical).
  - test_localrun_does_not_import_hera_worker (AST).
Done when: tests/test_dacp_localrun.py and tests/test_dacp_boundaries.py pass.
Must not: import `hera.worker`; run with mechanism `none` unless `allow_unsandboxed` is set by a test.

## T21 — Job creation
BLOCKED-ON: DR4, DR6
Depends on: T06, T11, T18
Unblocked 2026-12-02: the manifest's fields were renamed (`train_set`, `label_ids`; design section 4.2, field-name
rule), so `labels.put_record` scans a real manifest clean. Store the manifest only with `labels.put_record`.
Files: src/hera/dacp/coordinator.py (new), tests/test_dacp_job_create.py (new)
Do:
  1. `create_job(conn, store, gateway, *, base_model: str, train_set: str, eval_sets: str, heldout_list: str,
     b_layout: Sequence[tuple[str, tuple[int, int]]], a_layout: Sequence[tuple[str, tuple[int, int]]], params:
     Mapping[str, object], coordinator_id: str, participants: Sequence[str], mirrors: Sequence[str], target: str,
     code_commit: str, seed_hex: str, job_id: str, spot_key_hex: str, at: float) -> str` (returns the manifest hash).
     `seed_hex`, `job_id` and `spot_key_hex` are passed in (the CLI draws them); nothing here is random.
  2. Steps, in order: `labels.require_public(conn, [base_model, train_set, eval_sets, heldout_list])`; check the
     token file decodes and has a `train` set with at least `steps_h * batch` examples and that `eval_sets` holds
     `probe`, `canary`, `regress`, `heldout`; check the held-out list parses (`experiments.read.heldout_tasks`) and
     its length equals the `heldout` set's; build `A` with `seeds.make_a` and store it (`labels.put_tensors`, kind
     `config`, parents the four inputs); store the zero state; build `JobManifest` from `params` (every field of
     section 4.2 not derived here must be present in `params`; unknown keys raise) with `n_tensors`, `n_params` from
     `b_layout`; `labels.put_record(kind="config", parents=[the four inputs, A, zero state])`, which
     returns `(manifest_hash, manifest)`: use that returned (salted) record and hash from here on, never the
     unsalted one; `checkpoints.genesis(conn, store, gateway, manifest_hash, manifest, b_layout, at=at)`; `experiments.store.create(kind="diloco", target=target, code_commit=code_commit,
     config_hash=manifest_hash, base_model_hash=base_model, dataset_hash=train_set, heldout_hash=heldout_list)`;
     `store.insert_job(... status="created", task_id="dacp-" + job_id)`; `checkpoints.move_head_pin`.
     Parents are label ids: `index.label_id(hash)` (`artifact:<hash>`), not bare hashes. The zero state is stored
     with `labels.put_tensors(kind="checkpoint", parents=[the four inputs])`; `genesis` stores the same bytes again
     (same hash) and requires `manifest.genesis_state` to equal it.
  3. Every participant and mirror must be a row of `workers`; a name in both lists is refused.
  4. Everything after the first write runs in one transaction where SQLite allows (artifact files are written first;
     an abort leaves unreferenced objects for gc, which is acceptable).
Tests:
  - test_create_job_happy_path: toy layout (2 tensors of `[4, 2]`) -> a manifest that decodes; `genesis_state` is all
    zeros; `a_file` equals `seeds.make_a`; an experiment of kind `diloco` exists; the head pin is on the genesis
    checkpoint; `canonical_head` returns it.
  - test_non_public_input_is_refused: each of the four inputs labelled `personal` in turn -> `LabelRefused`, no job
    row, no experiment row.
  - test_unindexed_input_is_refused.
  - test_too_few_examples / missing eval set / held-out length mismatch -> `ValueError`.
  - test_unknown_param_key_raises; test_participant_must_be_a_registered_worker; test_mirror_and_participant_overlap.
  - test_manifest_is_scanned_and_clean: the manifest's index row has `scanned_at` and no findings, with
    `label_ids` of 14 five-digit ids (a realistic manifest, not only the two-id example).
Done when: tests/test_dacp_job_create.py passes.
Must not: accept a class other than `public`; draw randomness; read a clock.

## T22 — Round driver, part 1: plan, dispatch, collect
Depends on: T09, T09a, T15, T17, T21
Files: src/hera/dacp/coordinator.py, tests/test_dacp_round_dispatch.py (new)
Do:
  1. `class RoundDriver` constructed with `(conn, store, gateway, dispatcher, job_hash, *, clock_ms, wall,
     backend_for: Mapping[str, str])` (`backend_for[worker_id]` is `mlx`, `torch` or `fake`).
  2. `preflight(worker_id) -> PreflightReport | None`: build the `preflight` tree (`job.json`, `a.hdt`), a
     `train_spec(entry="preflight", backend=backend_for[w], wall_s=600)`, store and index spec and tree
     (`labels.record_public`, kind `config`; `labels.scan`), `Job(new_job_id(), task_id, spec_hash,
     uploads=(members..., tree), pin_worker=w, expect_sizes=(-4096,))`, `dispatcher.run_job`; on ACCEPTED find
     `out/preflight.json` in the accepted record's tree (`manifest.load_tree`), read it from the store (the
     dispatcher adopted it as a listed output), decode it, require `base_model` to match and `device_ok`; cache per
     worker for the life of the driver. Any failure -> None.
  3. `build_slot(round_no, slot, attempt, head: CheckpointManifest, head_hash) -> tuple[Job, str, str]`: shard =
     `tensorfile.select(train_examples, seeds.slot_window(...))` encoded as an `HTK1` file with one `train` set
     (`labels.record_public`, kind `dataset`, parents the manifest and `train_set`; salt via `encode_clean`-style
     loop on the quoted hash); `RoundSpec` via `labels.put_record`; the input tree of section 4.6 written to a temp
     directory and stored with `store.put_tree`, indexed and scanned (manifest and each member);
     `train_spec(entry="train", backend=..., wall_s=ceil(round_deadline_ms / 1000))`; `Job(..., pin_worker=w,
     expect_sizes=(expected_delta_size, -4096))` with `expected_delta_size = tensorfile.expected_size(<layout of the
     head state>, 0)` (the trainer writes the delta with salt 0). Returns the job, the round-spec hash and the tree
     id. `RoundSpec.steps_h` is always `manifest.steps_h` (the trainer refuses anything else). `expect_sizes`
     describes `outputs[3:]`, which for a `train` job are the files of design section 4.6 in that order (T15
     step 5, T17 step 5).
     If the tree manifest's scan finds a blocking finding, rebuild the `RoundSpec` with the next salt (at most 64
     tries), then raise `labels.Unsendable`.
  4. `run_training(round_no) -> rounds.Round`: create the `Round` (PLANNED -> START); loop: assign each free slot,
     in ascending slot order, to the next eligible worker in ascending `worker_id` order among participants that are
     enabled, have a passing `preflight`, hold no slot in this round and are not in the slot's `excluded`; build
     the job (`build_slot`), feed `ASSIGN` with the worker and the job's id, and on the returned `dispatch` action
     `start` the job; then call `dispatcher.advance(run)` for every LEASED slot in turn; feed `LEASE_ENDED`; on ACCEPTED
     read the accepted record's tree (`manifest.load_tree(store, outcome.record["tree"])`), take the hashes of the
     entries `out/delta.hdt` and `out/receipt.json`, require both entries to exist, both objects to be in the store
     and indexed (the dispatcher adopted them) and the delta's size to equal the expected size, write the
     `dacp_slots` row and feed `DELIVERED` (anything missing: feed `LEASE_ENDED` with status `failed` instead); on
     TICK past the deadline feed the deadline event and end the leased slots' leases with `dispatcher.censor(run)`
     (T17); sleep `min(wait)` via the injected sleep. Return when the round reaches SCREENING. Persist the round
     and slots with `store.upsert_*` after every step.
  5. Lease settings: the `Dispatcher` passed in must have been built with `LeaseConfig(max_lease_total_ms=
     manifest.round_deadline_ms, max_attempts=1)`; assert it.
Tests (two or three in-process `fake` workers through the dispatch harness):
  - test_round_with_two_honest_workers_delivers_two_slots: both `dacp_slots` rows DELIVERED with delta and receipt
    hashes; deltas are indexed `worker-output` with origin `worker:<id>` and label `public`.
  - test_slot_data_is_the_seeded_window: the shard each worker received equals `seeds.slot_window` for its slot.
  - test_worker_dies_mid_round_slot_is_reopened_for_another_worker: three workers, two slots; kill the worker
    holding slot 0 after its first poll -> lease EXPIRED -> slot 0 re-leased to the third worker -> DELIVERED;
    `reliability` has one LOST outcome for the dead worker.
  - test_deadline_drops_a_slow_slot_and_releases_its_lease: the worker receives a `release`.
  - test_worker_without_preflight_gets_no_slot; test_busy_worker_slot_goes_to_the_next_worker.
  - test_oversized_delta_is_a_mismatch_before_download.
  - test_only_public_artifacts_are_sent: every `transmissions` row for the job's `task_id` with `decision='sent'`
    names only label ids whose class is `public`.
Done when: tests/test_dacp_round_dispatch.py and tests/test_dacp_dispatch_hooks.py pass.
  - test_the_base_model_is_never_uploaded: no `blob/put` or `blob/has` request of a round or a preflight names
    the base model tree hash or one of its member hashes, and `Job.uploads` holds neither.
Must not: send a worker any artifact that derives from another worker's output; choose a worker by anything but
ascending `worker_id`; read `time` directly; put the base model tree or any member of it in `Job.uploads` (the
owner installs the model on each machine by hand; design section 6.1a).

## T23 — Round driver, part 2: screen, measure, aggregate, gate, commit
BLOCKED-ON: DR5
Depends on: T08, T18, T20, T22
Files: src/hera/dacp/coordinator.py, tests/test_dacp_round_commit.py (new)
Do:
  1. `finish_round(round_: rounds.Round, local_cfg) -> rounds.Round`, in this order:
     a. For each DELIVERED slot: `verify.screen(...)`; feed `SCREEN`; store `norm_e6`, verdict and reason.
     b. Candidates = `fl32(theta + delta_i)` for every SCREENED slot, stored with `labels.put_tensors(kind=
        "checkpoint", parents=[head state, delta_i], scan=False)` (a candidate never leaves this machine; design
        section 6.1a). The new state and momentum of step f keep the default scan. `localrun.evaluate(candidates=[head_state, *cands],
        sets=("probe", "canary"))` (index 0 is the head). `verify.probe_verdict` per slot; feed `PROBE`; store
        losses, verdict, `would_reject`.
     c. Feed `EVAL1_DONE`. If ABANDONED: persist, ledger `note`, return.
     d. Choose the momentum: if the newest earlier `dacp_rounds` row of this job and lineage is ROLLED_BACK, use
        an all-zero momentum and `momentum_reset=True`; otherwise the head's momentum and False (design DR5,
        adaptive restart). `aggregate.aggregate_round` over ACCEPTED slots; store `cos_e6` per slot.
     e. `localrun.evaluate(candidates=[head_state, new_state], sets=("probe", "canary", "regress") + (("heldout",)
        if round_no % eval_every == 0 or round_no == rounds_max else ()))`; `gate.round_gate` with
        `genesis_regress_e6` read from the genesis evaluation (measured once at round 1 and cached in the driver by
        evaluating the genesis state) and `b_norm_e6 = to_e6(norm(new_state))`; feed `GATE`.
     f. COMMITTED: `checkpoints.commit(..., momentum_reset=...)`, `move_head_pin`, ledger calls of design section
        6.3. ROLLED_BACK: ledger `note`; head, head pin and stored momentum are unchanged.
  2. Reliability: for every slot REJECTED by `screen` or (with `enforce`) by `probe`, call
     `reliability.record_outcome(..., outcome=R.FAULT)` under the job's `task_id` with the slot's lease job id and
     epoch, only when the slot's accepted lease is bound; an unbound delivery is rejected without a FAULT. The FAULT
     is an audit record. Because the epoch already has an accepted transport result,
     `reliability.outcomes_from_records` drops it, so DACP content faults do not lower the worker's `c_i`. Known M1
     limit: nothing reads `estimates` in production. Before a consumer is wired, add a separate post-acceptance
     correctness record, without loosening the epoch rule. (Architect answers 2026-12-02, sections 8 and 9.)
  3. Ledger: `records.add_contribution(role="train-shard", input_hash=<round spec>, output_hash=<delta if its index
     origin is this worker, else this worker's receipt; none when the receipt cannot be bound>, lease_id=<lease job
     id; none when the accepted lease and result tree cannot be bound>, worker_id=...)` for every DELIVERED slot
     whatever its verdict.
  4. `steps_total` = previous + sum of `steps_done` of ACCEPTED slots; `wire_bytes_total` = `SELECT
     COALESCE(SUM(bytes),0) FROM transmissions WHERE task_id=? AND decision='sent'` plus the sum of
     `dacp_slots.delta_bytes` and receipt sizes downloaded so far.
Tests (fake workers; one test-only faulty trainer wrapper that post-processes the delta inside the test harness):
  - test_honest_round_commits_and_loss_drops: the new head's `probe_loss_e6` is below the genesis value.
  - test_nan_delta_rejected_at_screen_reason_finite_even_in_calibration_mode.
  - test_flipped_x10_delta_rejected_by_probe_when_enforced_and_only_flagged_when_not (delta multiplied by -10).
  - test_label_flip_delta_rejected_with_reason_probe_or_canary.
  - test_replayed_previous_round_delta_rejected_reason_receipt.
  - test_all_slots_rejected_round_abandoned_head_unchanged.
  - test_forced_bad_aggregate_is_rolled_back: monkeypatch `aggregate.aggregate_round` to return `theta - 10 *
    delta` -> ROLLED_BACK; head, head pin and momentum unchanged; a ledger `note` exists.
  - test_round_after_a_rollback_uses_zero_momentum: after the forced rollback, the next committed checkpoint has
    `momentum_reset` True and `checkpoints.recompute` is True for it; the one after has False.
  - test_commit_writes_ledger_rows: one `checkpoint` event, `output` link, one contribution per delivered slot, the
    metric events named in section 6.3; `experiments.store.verify(conn)` is `(True, None)`.
  - test_rejected_slot_records_a_fault_outcome.
  - test_recompute_of_the_committed_round_matches (`checkpoints.recompute`).
Done when: tests/test_dacp_round_commit.py passes.
Must not: let any number from a worker's receipt decide acceptance beyond the `screen` rules; write an
`evaluations` or `decisions` row; skip the gate when `enforce` is true.

## T24 — Spot-check recompute
BLOCKED-ON: DR5, DR7
Depends on: T23
Files: src/hera/dacp/coordinator.py, tests/test_dacp_spot.py (new)
Do:
  1. In `finish_round`, between steps b and c: `slot = seeds.spot_draw(spot_key, job_id, round_no, delivered_and_
     screened_slots, spot_num, spot_den)`. If a slot is drawn: `localrun.recompute_slot` on that slot's stored input
     tree with the coordinator's `LocalConfig`; store the evaluator's delta (`labels.record_public`, kind
     `checkpoint`, parents the slot's round spec and state); `verify.spot_verdict` (it never raises; an incomparable pair is a `spot` mismatch with
     `rel_l2_e6 = verify.REL_L2_MAX_E6`); `store.insert_spot_check`; feed `SPOT`. On a rejection with `enforce`: record `R.FAULT`; write the worker's attempt row as REJECTED with reason
     `spot` (`upsert_slot` with the old `Slot`, state REJECTED); then store the round returned by `step`, whose slot
     is now ACCEPTED with `worker_id = "local"` and `attempt + 1` (T09a), with `delta_hash` = the evaluator's delta.
     Aggregation uses the evaluator's delta for every slot in `rounds.replaced(round)`; the slot is listed in the
     checkpoint's `accepted_slots`, not in `rejected_slots`.
  2. If the local recompute itself fails (`LocalRunError`), record the spot check with verdict `unavailable`, change
     nothing else, and continue.
Tests:
  - test_draw_happens_after_collection: `spot_draw` is not called before every slot is terminal or DELIVERED (spy).
  - test_honest_slot_passes_spot_check_with_rel_l2_zero (fake backend is exact).
  - test_lazy_zero_delta_is_caught_when_drawn: `spot_num=spot_den=1`, a worker returning an all-zero delta with a
    receipt claiming full steps -> the worker's attempt row is REJECTED with reason `spot`, the slot is ACCEPTED
    as `local`, the evaluator's delta is aggregated, a FAULT outcome is recorded.
  - test_lazy_zero_delta_passes_the_probe_alone: with `spot_num=0` the same slot is ACCEPTED (documents the limit).
  - test_calibration_mode_records_but_does_not_replace.
  - test_spot_key_never_leaves: after a full round no `transmissions` payload hash equals the SHA-256 of the key
    or of its hex text, and no stored artifact contains the key bytes or hex.
Done when: tests/test_dacp_spot.py passes.
Must not: send `spot_key` or the draw anywhere; accept another worker's recompute as the reference.

## T25 — Run loop, restart, lock, metrics
Depends on: T23
Files: src/hera/dacp/coordinator.py, src/hera/cli.py (the `artifact gc` branch only), tests/test_dacp_run.py (new)
Do:
  1. `run_job(conn, store, gateway, dispatcher, job_id, local_cfg, *, max_rounds=None, clock_ms, wall, sleep) ->
     str` (final status): load the job; status `running`; loop from the round after the canonical head's on the
     current lineage until `rounds_max`: `run_training`, `finish_round`; three consecutive rounds that are not
     COMMITTED -> status `stalled` and stop; at `rounds_max`: final gate (`gate.final_gate` with the newest head's
     `heldout_pass` against the genesis state's, evaluated once), ledger `link output adapter`, `note` with
     `decision.to_dict()`, `finished`; status `finished`.
  2. Restart: on entry, a `dacp_rounds` row in a non-terminal state is resumed: rebuild the `Round` with
     `store.load_round`, feed `RESTART` (it returns one `reload_lease` per LEASED slot and gives a TRAINING round a
     fresh deadline, T09a); LEASED slots are continued with `dispatcher.start` on the same `Job`
     (re-entrant, `dispatch.py:470-490`); a round in SCREENING or AGGREGATED is re-finished from stored deltas (all
     its steps are deterministic functions of stored artifacts, except the two evaluations, which are simply run
     again).
  3. Lock: `run_job` holds `compat.FileLock(paths.hera_home() / "dacp" / "run.lock")` for its whole duration. In
     `cli.py`, the `artifact gc` branch (line 1575): when `--apply` is given and that lock is held, print `error: a
     DACP run is active; artifact gc --apply is refused until it stops` and return 3. Plain `gc` (plan only) is
     unaffected.
  4. `metrics(conn, job_id) -> dict` of integers: rounds by final state; slots by final state; `steps_total`;
     `wire_bytes_total`; `bytes_per_step` (integer division, 0 when no steps); `train_wall_ms` (sum of receipt
     `wall_ms` of accepted slots); `verify_wall_ms` (sum measured around every `localrun` call, stored as a ledger
     `metric` named `verify_wall_ms` per round); `scan_wall_ms` (sum measured around every `labels.scan`,
     `labels.put_record` and scanning `labels.put_tensors` call of the round, stored the same way; design section
     6.1a) and `scan_share_milli` = `1000 * scan_wall_ms // max(1, train_wall_ms)`; `verify_share_milli` = `1000 * verify_wall_ms // max(1,
     train_wall_ms)`; `idle_ms` (for each round, sum over accepted slots of `round_wall_ms - receipt.wall_ms`).
Tests:
  - test_ten_rounds_fake_workers_finish_and_final_gate_promotes (heldout of 40 items, `rounds_max=10`).
  - test_three_abandoned_rounds_stall_the_job.
  - test_restart_mid_training_continues_the_same_leases (crash injection as `tests/test_dhca_dispatch.py:470-518`).
  - test_restart_after_delivery_before_commit_commits_once: exactly one checkpoint row for that round.
  - test_gc_apply_is_refused_while_the_lock_is_held; test_gc_plan_still_works.
  - test_metrics_are_integers_and_consistent: `bytes_per_step * steps_total <= wire_bytes_total`.
Done when: tests/test_dacp_run.py and tests/test_artifact_cli.py pass.
Must not: write a `decisions` row; stop or start any model server; delete artifacts.

## T26 — Replicate to mirrors
BLOCKED-ON: DR1
Depends on: T16, T25
Files: src/hera/dacp/mirror.py (new), src/hera/dacp/coordinator.py (one call), tests/test_dacp_mirror.py (new)
Do:
  1. `objects_for(store, checkpoint_hash, manifest_hash) -> list[str]` in upload order: the job manifest, `a_file`,
     `tokens`-free (never the token files or the base model: the importer must already hold them), then for the
     checkpoint: bundle, state, momentum, eval report, the checkpoint record.
  2. `replicate(conn, store, gateway, job_id, checkpoint_hash, *, at) -> dict[str, str]` (mirror id -> `ok` or the
     failure reason): for each mirror in `dacp_jobs.mirrors_json`: `allowed = transfer.allowed_hashes(conn,
     gateway, mirror)`; `transfer.upload` each object in order (already-present objects are skipped by `blob/has`);
     then build `HeadAnnouncement(seq=<round>, ...)` with `labels.put_record` and upload it last. Any
     `TransferError` -> stop for that mirror and report; never raise. Uploads to earlier checkpoints that a mirror
     missed are caught up first by walking back from the head until a checkpoint record the mirror already holds
     (`blob/has`).
  3. Call `replicate` from `finish_round` after a commit; record the result as a ledger `note`. A failed
     replication never fails the round.
Tests (one in-process mirror-mode worker):
  - test_commit_replicates_objects_then_head: the mirror's store holds every object of `objects_for` and one
    `dacp/head` record whose `checkpoint` is the new head; the head record was the last `blob/put`.
  - test_mirror_never_receives_a_worker_output_or_the_token_files_or_the_base_model.
  - test_unreachable_mirror_does_not_fail_the_round_and_is_caught_up_later.
  - test_a_jobs_mode_worker_listed_as_mirror_still_gets_no_offer (replicate sends only blob requests).
  - test_everything_sent_is_public_and_scanned.
Done when: tests/test_dacp_mirror.py passes.
Must not: upload an artifact whose origin starts with `worker:`; send an `offer` to a mirror.

## T27 — Import and takeover
BLOCKED-ON: DR1
Depends on: T18, T26
Files: src/hera/dacp/mirror.py, tests/test_dacp_takeover.py (new)
Do:
  1. `find_heads(mirror_store: LocalArtifactStore) -> list[HeadAnnouncement]`: iterate object files the way
     `artifacts/gc.py:78-87` does (reimplement the loop; do not import a private name), consider only files of at
     most 4096 bytes, `records.decode(kind="dacp/head")`, skip failures; sort by (`job`, `seq` descending).
  2. `import_chain(conn, store, gateway, mirror_store, head: HeadAnnouncement, *, evaluate, coordinator_id,
     declared_by: str, at) -> Handover`:
     a. Load the job manifest from `mirror_store`; `labels.require_public` on `base_model`, `train_set`,
        `eval_sets`, `heldout_list` in the **local** index (the importer must hold and have labelled them itself;
        missing -> `ImportRefused` naming the hash).
     b. `checkpoints.walk(mirror_store, head.checkpoint)`; copy every object of the chain into the local store with
        `store.put_file(path, expected=hash)` (re-hashes) and index each with `labels.record_root(...,
        declared_public_by=declared_by)` only after step c passes for it; until then keep them unindexed.
     c. `checkpoints.verify_chain(local store, head.checkpoint, manifest, evaluate=evaluate)`; None ->
        `ImportRefused("no checkpoint passes")`.
     d. Insert `dacp_checkpoints` rows `origin="imported"` for the chain up to the adopted hash, `verified=1` only
        for the adopted one and its ancestors whose recompute matched.
     e. Create the local job: `store.insert_job` with a fresh `spot_key` passed in by the caller, the importer's
        participants and mirrors (arguments), a new `diloco` experiment whose `parent` is None; `lineage` for new
        rounds = adopted lineage + 1; write and store the `Handover` record; `move_head_pin`.
  3. `ImportRefused(ValueError)`.
  4. After import, `coordinator.run_job` continues from the adopted checkpoint: its first new checkpoint has
     `predecessor = adopted`, `lineage = adopted.lineage + 1`, `coordinator_id` = the importer's.
Tests (two `conn`/store pairs in one process: coordinator A with a mirror worker whose store directory is then read
by coordinator B):
  - test_takeover_happy_path: A commits 6 rounds and replicates; B imports -> adopted = A's head, `recomputed_ok`,
    `verified_rounds == 6`; B runs 3 more rounds with its own fake worker -> B's head has round 9, lineage 1,
    B's `coordinator_id`.
  - test_tampered_state_is_refused_at_that_round: flip one byte in round 4's state object in the mirror store ->
    the object fails its hash and import is refused, or (if the object is replaced by a different valid file and
    the record edited) the walk fails; assert `ImportRefused` and that B has no job row.
  - test_poisoned_but_consistent_chain_is_walked_back: A (malicious) commits rounds 5 and 6 honestly computed from
    one fabricated slot delta each, equal to -10 times the honest delta of round 1 (large, so the damage is far
    above every tolerance), with consistent hashes -> recompute matches for all 6 rounds, B's `evaluate` rejects 6
    and 5 -> adopted = round 4.
  - test_import_needs_local_public_inputs: B lacks the base model index row -> `ImportRefused`.
  - test_forks_coexist: after B's takeover, A commits round 7 on lineage 0; in A's database `canonical_head` is A's
    round 7; in B's it is B's newest; neither database references the other's new checkpoints.
  - test_canonical_head_prefers_higher_lineage_on_equal_round.
Done when: tests/test_dacp_takeover.py passes.
Must not: mark anything `verified` that this coordinator did not recompute; index a foreign object before its
chain verified; contact A or A's workers.

## T28 — `hera dacp` commands
Depends on: T25 (T26 and T27 for their subcommands)
Files: src/hera/dacp/cli.py (new), src/hera/cli.py (two lines: import and `dacp_cli.add_parser(sub)` next to
`setup_wizard.add_parser(sub)` at line 182, plus the dispatch of `a.cmd == "dacp"`), tests/test_dacp_cli.py (new)
Do:
  1. Subcommands (argparse, each prints plain text; `--json` where noted prints one JSON object of integers,
     booleans and hex strings):
     - `hera dacp model import DIR --by human:NAME`: `store.put_tree(DIR)`; if the tree hash is blocked by
       `labels.blocked_by(gateway)` add a file `.hera-salt` holding an increasing integer to a temporary copy and
       retry (at most 64 times); `labels.record_root(kind="weights")` for the tree and each member; print the tree
       hash.
     - `hera dacp data import TOKENS.tok --kind train|eval --by human:NAME` and `hera dacp data heldout LIST.json
       --by human:NAME`: store, validate format, `record_root(kind="dataset")`, print the hash.
     - `hera dacp job create --config JOB.toml --by human:NAME`: reads integers and names from a TOML file
       (`tomllib`); draws `job_id` (`dispatch.new_job_id`), seed and spot key (`secrets.token_hex(32)`); calls
       `create_job`; prints job id and manifest hash. The B and A layouts come from `--layout LAYOUT.json`
       (a list of `[name, out, in]`), which `hera dacp preflight --emit-layout` writes (T33/T34).
     - `hera dacp preflight --emit-layout OUT.json --config JOB.toml`; `hera dacp preflight --job ID --worker W`; `hera dacp run JOB [--rounds N]`; `hera dacp status [JOB]
       [--json]` (rounds, slots, head, `metrics`); `hera dacp rollback JOB --to-round K --by human:NAME` (design
       section 6.3: move the head pin, ledger `note`, next lineage; a finished job is refused with exit 3);
       `hera dacp workers JOB --add W | --remove W`;
       `hera dacp mirrors JOB --add W | --remove W`; `hera dacp import --mirror-store PATH [--job HASH] --by
       human:NAME`; `hera dacp export-adapter JOB --out FILE` (writes the head state's `HDT1` bytes).
  2. Build the gateway and dispatcher the way the `verify --worker` branch of `cli.py` does (reuse its helper that
     builds worker destinations; do not copy credentials handling).
  3. Exit codes: 0 success, 2 usage, 3 refused or failed.
Tests (CLI through `cli.main([...])` with the worker seams monkeypatched as `tests/test_dhca_dispatch.py:791`):
  - test_model_import_prints_a_tree_hash_and_indexes_public.
  - test_job_create_then_status_json: keys `rounds`, `slots`, `head`, `steps_total`, `wire_bytes_total` present.
  - test_run_two_rounds_then_status_shows_two_committed.
  - test_rollback_moves_the_head_and_starts_a_new_lineage; test_rollback_needs_a_human.
  - test_rollback_refuses_a_finished_job: `finished` is terminal in M1, so `hera dacp rollback` on a finished job
    is refused with exit 3, and the head pin, lineage, experiment events and job status are unchanged (architect
    answer 2026-12-02, section 11; a fork from a finished job is an M2 question).
  - test_export_adapter_bytes_hash_to_the_head_state.
  - test_help_lists_every_subcommand.
Done when: tests/test_dacp_cli.py, tests/test_cli_getting_started.py pass.
Must not: print a key, a path under the home directory, or `spot_key`; add any other line to `cli.py`.

## T29 — End-to-end simulation (the CI-provable milestone)
Depends on: T06, T07, T08, T09, T09a, T12 (all done; confirmed 2026-12-02: the simulation needs no store, gateway,
sandbox, worker or dispatcher, so it does not wait for T14 to T28 and is the next ticket)
Files: src/hera/dacp/sim.py (new), src/hera/dhca/sim.py (delegate only), docs/SIM.md (one section),
tests/test_dacp_sim.py (new)
Do:
  1. `sim.py` is pure (no database, gateway, sandbox, clock or randomness). It drives the real `seeds`,
     `aggregate`, `verify`, `gate`, `rounds`, `records`, `tensorfile` and `fake_backend` code in memory.
  2. `@dataclass(frozen=True) class SimTrainWorker: worker_id: str; fault: str = "none"; fault_rounds:
     tuple[int, ...] = (); profile: tuple[tuple[int, int], ...] = ()` with `fault` in `FAULTS = ("none", "nan",
     "flip10", "scale10", "label_flip", "zero", "replay")`. `profile` has the meaning of
     `dhca.sim.SimWorker.profile` (speed 0 = asleep): a worker asleep at a round's start takes no slot; one that
     falls asleep during a round (round `r` lasts from `r * 1000` to `(r + 1) * 1000` simulated ms) loses its lease
     (`LEASE_ENDED expired`). A worker named in more than one entry is valid only if every entry has a non-empty
     `fault_rounds`, the sets are pairwise disjoint and every entry has the same `profile` (in a round no entry
     names, it is honest); anything else, or a `fault` not in `FAULTS`, raises `ValueError` in `simulate` and
     `simulate_takeover` (DACP-ARCHITECT-ANSWERS-2026-12-02.md section 13).
  3. Faults, applied to an honest fake delta: `nan` sets element 0 to NaN; `flip10` multiplies by -10 (the scaled
     sign-flip attack); `scale10` multiplies by 10; `label_flip` trains toward `-t` instead of `t`; `zero` returns
     zeros with a full-steps receipt; (`label_flip` needs no new backend code: negate the state, run the honest
     fake `train`, negate the result; float32 negation is exact, so this is training toward `-t`); `replay` returns the worker's delta and receipt of the previous round (in the
     worker's first round it behaves honestly). The receipt always names the faulty delta's own hash, except for
     `replay`.
     The outer step follows design section 5.3 including the restart rule: the round after a ROLLED_BACK round
     uses zero momentum.
  4. `@dataclass(frozen=True) class Scenario: name: str; workers: tuple[SimTrainWorker, ...]; manifest:
     JobManifest; rounds: int; layout: tuple; enforce_spot_all: bool = False`.
  5. `simulate(sc) -> Result` with `trace: tuple[str, ...]` (one line per log kind, deterministic), `losses_e6:
     tuple[int, ...]` (probe loss of the head after each round), `losses_e6_initial: int` (probe loss of the genesis
     state), `rejected: tuple[tuple[int, str, str], ...]` (round, worker, reason), `spots: tuple[tuple[int, str,
     int, int, bool], ...]` (one per spot check: round, worker, the norm of the evaluator's delta in millionths,
     `rel_l2_e6`, ok), `committed`, `rolled_back`, `abandoned` counts, `final_decision` (from `gate.final_gate`, 40
     held-out items), `state_sha256`.
     The spot draw uses a fixed test key (32 bytes of `0x11`); the "evaluator's recompute" is an honest fake run.
     Two configurations (DACP-ARCHITECT-ANSWERS-2026-12-02.md section 12). By default (`spot_draw=False`) a spot
     check runs only where `enforce_spot_all` is set (`dacp-lazy` checks every delivery, every round): this is the
     pinned baseline, and every per-scenario test below runs it unless it names `spot_draw=True`. The test flag
     `spot_draw=True` is the protocol-faithful configuration that the production coordinator always runs: the keyed
     draw with that key and the manifest's `spot_num`/`spot_den` (1/4) in every other scenario too. It is tested by
     `test_keyed_spot_draw_keeps_every_safety_property`. Nothing is tuned for it.
  6. Scenarios (function `scenarios() -> dict[str, Scenario]`), all with `records.example_job(slots=3, n_tensors=2,
     n_params=64, round_deadline_ms=1000)` (three slots for three workers; a round's deadline is its 1000 simulated
     ms; `steps_h=10` and the tolerances are the example's, which are calibrated for this toy: see T03 step 6),
     layout two tensors of `[8, 4]`, 30 rounds. Workers take slots in ascending `worker_id` order, never two slots
     at the same time; a slot nobody can take stays OPEN and is DROPPED at the deadline. Timing, as the contract
     (DACP-ARCHITECT-ANSWERS-2026-12-02.md section 14): a lease starts at round start or at a re-assignment. The
     holder delivers at `end - 1` and TICK comes at `end`. A worker that falls asleep during its lease loses it at
     that moment (`LEASE_ENDED expired`), and that worker is excluded from that slot only. Free slots are offered at
     round start and right after each expiry, in ascending `worker_id` order, to awake workers that hold no slot at
     that moment and are not excluded from the slot. A slot still OPEN at TICK is DROPPED. The probe, canary and
     regress sets are any 8 examples (the fake backend scores the state itself); the held-out set has 40.
     - `dacp-honest`: 3 honest workers.
     - `dacp-corrupt`: 2 honest + 1 worker with `flip10` every round.
     - `dacp-mixed`: 2 honest + 1 worker cycling `nan`, `scale10`, `label_flip`, `replay` over rounds 1..30.
     - `dacp-lazy`: 2 honest + 1 `zero` worker, `enforce_spot_all=True` (spot check every round).
     - `dacp-churn`: 3 honest workers; worker 2 asleep during rounds 5-9; worker 3 falls asleep mid-round in rounds
       12 and 20.
     - `dacp-calibration`: as `dacp-corrupt` with `enforce=False`.
  7. `main(argv)` prints the trace summary for `--scenario NAME` or lists names. In `dhca/sim.py::main`, when the
     scenario name starts with `dacp-`, import `hera.dacp.sim` lazily and return its `main`. Add a short section to
     `docs/SIM.md` saying these numbers are simulated.
Tests:
  Checked by the architect on 2026-12-02 with a throwaway loop over the real `aggregate`, `verify`, `gate` and
  `fake_backend` code (probe loss in millionths; start 321,816): honest: 1 round rolled back (round 2, reason
  `probe`), losses 127, 127, 0, 22, 20, 4, 0, ... and 0 at round 30, no slot rejected, none abandoned; corrupt: the
  `flip10` worker rejected with `probe` in rounds 1, 2, 3, 5 and 6 and accepted afterwards, when its clipped delta
  is too small to move the probe loss by the tolerance, final loss 2; `scale10` every round: rejected with `probe`
  in rounds 1 to 3 and with `canary` in rounds 5 and 6; `label_flip` every round: rejected with `probe` in all 30;
  `zero` with a spot check every round: `spot` in all 30; calibration mode and verification bypassed: final loss
  equal to the start; restart rule off: 29 rounds rolled back. The assertions below leave room around those
  numbers. If your results fall outside them, write a question; do not tune the gate or a tolerance.
  - test_honest_converges: `losses_e6[-1] * 1000 <= losses_e6_initial` (the probe loss of the genesis state);
    no slot rejection; `rolled_back <= 3`; `abandoned == 0`; `final_decision.action == "promote"`.
  - test_corrupted_worker_is_rejected_and_run_still_converges (default configuration, no spot draw): every entry
    of `rejected` names the corrupt worker; it is rejected in rounds 1, 2 and 3; every rejection reason is `probe`
    or `norm_cap`; the convergence bound of the honest test holds; `final_decision.action == "promote"`.
  - test_keyed_spot_draw_keeps_every_safety_property (the `spot_draw=True` configuration): honest and churn: no
    slot rejection, the convergence bound, `promote`. Corrupt: only the corrupt worker is rejected; every reason is
    `probe`, `canary`, `norm_cap` or `spot` (the draw can replace a poisoned delta that passed the probe); the
    convergence bound; `promote`; its `state_sha256` is pinned as a second constant. Mixed: the per-layer
    assertions of the mixed test hold unchanged (the run is identical to the default one). Calibration: no
    `slot_rejected` or `slot_replaced` entry for `spot`, at least one `slot_replaced_would`, and the final loss
    above the initial loss / 10. The `example_job` tolerances, `spot_num`/`spot_den`, the honest pinned hash and
    the default `spot_draw=False` stay unchanged.
  - test_mixed_faults_are_caught_by_the_expected_layer: every `nan` delivery is rejected with `finite`; every
    `replay` delivery after the worker's first round with `receipt`; every `label_flip` delivery with `probe` or
    `canary`; a rejected `scale10` delivery has reason `norm_cap`, `probe` or `canary`; no honest worker is ever
    rejected;
    the convergence bound holds.
  - test_lazy_worker_is_caught_by_spot_checks: in rounds 1 to 5 every delivery of the `zero` worker is rejected with
    reason `spot`; in every later round where the evaluator's own delta has a norm above 10⁻⁶ it is rejected too.
  - test_churn_reassigns_and_commits: the mid-round sleeps appear as `slot_reopened` or `slot_dropped` in the
    trace; `abandoned == 0`; `rolled_back <= 3`; the convergence bound holds.
  - test_calibration_mode_applies_nothing_but_records: at least 3 `slot_rejected_would` entries and no
    `slot_rejected` entry for reasons `probe`, `canary` or `spot`; the final loss is above the initial loss / 10
    (the clipped poison cancels the honest updates).
  - test_restart_rule_is_needed: the honest scenario with the restart rule switched off (a test-only flag) rolls
    back more than 20 rounds. This pins the reason the rule exists.
  - test_determinism: two `simulate` calls give equal `trace` and `state_sha256`; the hash equals a constant pasted
    into the test (CI on macOS and Linux proves cross-platform equality).
  - test_without_verification_the_corrupt_run_does_not_converge: the `dacp-corrupt` workers with screening, probe
    and gate bypassed (a test-only flag on `simulate`; clipping stays on) end with a final loss above the initial
    loss / 10. This shows the verification layers, not luck, produce the result.
  - test_dhca_sim_delegates: `hera.dhca.sim.main(["--scenario", "dacp-honest"])` returns 0.
Done when: tests/test_dacp_sim.py and tests/test_dhca_sim.py pass.
Must not: import `sqlite3`, `hera.privacy.gateway` or `hera.sandbox`; call any random generator.

## T30 — Simulated coordinator takeover
BLOCKED-ON: DR1
Depends on: T18, T29
Files: src/hera/dacp/sim.py, tests/test_dacp_sim.py
Do:
  1. Add `simulate_takeover(sc, *, takeover_round: int, tamper: str = "none") -> Result2`: run `sc` to
     `takeover_round` as coordinator A keeping every state, momentum and bundle in a dict keyed by SHA-256 (an
     in-memory object store with `get`, `has`, `put`); then, as coordinator B, run the pure core of
     `checkpoints.verify_chain` on that dict (refactor `verify_chain` so its store argument only needs `get` and
     `has`), with `evaluate` = the fake evaluator and gate; then continue `sc.rounds - takeover_round` rounds with
     B's own two honest workers on `lineage = 1`.
  2. `tamper`: `"state"` replaces one mid-chain state object by a different valid file (keeping the record);
     `"poison"` makes A's last two rounds consistent (hashes and recompute match) but each built from one
     fabricated slot delta, equal to -10 times the honest delta of round 1, that A accepted without checking.
Tests:
  - test_takeover_recomputes_every_round_and_continues: `verified_rounds == takeover_round`; the final loss meets
    the convergence bound.
  - test_tampered_state_is_detected: verify returns no head newer than the round before the tampered one.
  - test_poisoned_tail_is_walked_back_two_rounds.
Done when: tests/test_dacp_sim.py and tests/test_dacp_checkpoints.py pass.
Must not: give B access to A's `spot_key`.

## T31 — Capability additions and the worker's yield monitor
Depends on: T15, T19
Files: src/hera/capability.py, src/hera/dacp/yieldmon.py (new), src/hera/worker/server.py,
docs/CAPABILITY.md, tests/test_dacp_yield.py (new)
Do:
  1. `capability.py`: add `parse_pmset_therm(text: str) -> str | None` mapping the `CPU_Speed_Limit` value of
     `pmset -g therm` output: 100 -> `"nominal"`, 80..99 -> `"fair"`, 50..79 -> `"serious"`, below 50 ->
     `"critical"`; no such line -> None. Add `"pmset"` therm call to the macOS probe with the fixed-argv rules of
     the module; add fields `thermal_state: str | None` and `gpu_temp_c: int | None` to `CapabilityRecord` (from
     `nvidia-smi --query-gpu=temperature.gpu --format=csv,noheader,nounits`, `N/A` -> None); record a reason in
     `unknown` when null. `SCHEMA_VERSION` of the capability record becomes 2. Add
     `LocalCapabilityProvider.sample_load() -> dict` returning only `on_battery`, `thermal_state`, `cpu_load_1m`,
     `cores_logical`, `ram_available_gb` without running the other detectors.
  2. Start a sibling process with `python -m hera.dacp.yieldmon --control-dir DIR`. Every 10 s it applies
     `eligibility.decide` to `sample_load()`, updates the yield/throttle flags, and publishes a `monitor`
     heartbeat. Sampling exceptions give an all-unknown sample. Train offers are eligible only if the
     heartbeat is within 30 s and neither flag exists. Keep the listener's import allowlist intact.
  3. Document the two fields and the unverified thermal mapping in `docs/CAPABILITY.md`.
Tests:
  - test_parse_pmset_therm_samples: three invented sample texts (limit 100, 70, absent) -> `nominal`, `serious`,
    None.
  - test_capability_json_has_the_new_fields_and_schema_2 (recorded-sample host as in `tests/test_capability.py`).
  - test_monitor_sets_yield_on_battery_and_clears_after_three_minutes (injected sampler and clock; no real thread:
    call the monitor's step function directly).
  - test_monitor_exception_never_pauses.
  - test_offer_is_busy_while_paused_and_accepted_after.
Done when: tests/test_dacp_yield.py, tests/test_capability.py, tests/test_hunt7_capability.py pass.
Must not: need root (`powermetrics` is not used); open a socket; let the monitor stop a job other than by the
control files.
Live-device check (opt-in, Mac): `pmset -g therm` output pasted in full, so the mapping can be confirmed or
corrected. Live-device check (opt-in, PC): the `nvidia-smi` temperature query output inside WSL2.

## T32 — Dataset preparation
Depends on: T20, T28
Files: src/hera/dacp/cli.py, src/hera/dacp/coordinator.py, tests/test_dacp_data.py (new)
Do:
  1. `hera dacp data build --source DATA.jsonl --template TEMPLATE.txt --labels LABELS.txt --model TREE --backend B
     --heldout-n N --probe-n P --canary-n C --regress-source OTHER.jsonl --regress-n R --seed HEX --by
     human:NAME`. Input lines are `{"id": int, "text": str, "label": str}`; `LABELS.txt` has one class name per line
     (2 to 64). The template contains `{text}` once.
  2. Split deterministically with `seeds.order(seed, 0, n)`: the first `N` positions -> `heldout`, next `P` ->
     `probe`, next `C` -> `canary`, the rest -> `train`. Canary labels are replaced by `(label + 1) % n_classes`.
     `regress` = the first `R` of `seeds.order(seed, 1, m)` over `OTHER.jsonl`, label index 0, same template.
  3. Write `texts.jsonl` (id, set, rendered text, label index) plus a second request for the label names (set
     `labels`: each class name rendered alone, to obtain its first token id); build an input tree; run the
     `tokenize` entry through `localrun.run_entry`; decode `out/tokens.tok`.
  4. From the result write two `HTK1` files (train; eval sets) and the `hera-heldout/1` list (ids as decimal
     strings, sorted); `record_root(kind="dataset")` each; print the three hashes and the `label_ids` list.
     Refuse if two classes share a first token.
  5. Extend `core.py` entry `tokenize` if needed so that a `labels` pseudo-set is accepted and returned in a
     separate file `out/label-tokens.json` (a JSON list of ints); keep `HTK1` limited to the five real sets.
Tests (backend `fake`):
  - test_split_is_deterministic_and_disjoint; test_canary_labels_are_wrong_by_one.
  - test_heldout_list_matches_the_heldout_set_ids; test_duplicate_first_token_is_refused.
  - test_same_inputs_same_hashes.
Done when: tests/test_dacp_data.py passes.
Must not: store raw text as an artifact (`texts.jsonl` lives only in the temporary tree and is public by the
owner's declaration; it is never uploaded to a worker); tokenize outside the sandbox.

## T33 — MLX backend
BLOCKED-ON: DR2, DR4, DR7, DR8
Depends on: T12, T15 (code and the non-sandboxed opt-in tests); T14b for the live-device check through the sandbox
Files: src/hera/dacp/trainer/mlx_backend.py (new), pyproject.toml (extra `dacp-mlx`), tests/test_dacp_mlx_backend.py
(new, every test skipped unless `HERA_TEST_REAL_GPU=1` and `mlx` imports)
Do:
  1. `pyproject.toml`: `dacp-mlx = ["mlx", "mlx-lm"]`. Do not pin versions in this ticket: after the first passing
     live check, write the installed versions (`pip freeze | grep -i mlx`) under "Live results" and open a question
     asking the owner to approve them as pins.
  2. `class Backend: name = "mlx"`. All `mlx` / `mlx_lm` imports inside methods.
  3. Model: `mlx_lm.load(model_dir)` (weights as stored: fp16). Freeze every parameter.
  4. LoRA by hand, not through `mlx_lm.tuner`: for every layer index in `[layer_from, layer_to]` and every module
     in `targets` (the attention projections `q_proj`, `k_proj`, `v_proj`, `o_proj`; MLP `gate_proj`, `up_proj`,
     `down_proj`), wrap the linear layer `W` so that `y = W(x) + (scale_milli / 1000) * ((x @ A.T) @ B.T)` with `A
     = a["l<i>.<module>.a"]` shape `[r, in]` (frozen, float32) and `B` shape `[out, r]` (trainable, float32,
     initialised from `b`). Names and orientation exactly as design section 4.3 (PEFT orientation; note mlx-lm's own
     layout is the transpose and is not used).
  5. `train`: AdamW on `B` only with `lr_e9/1e9`, betas, eps, weight decay from the manifest, linear warmup over
     `warmup_steps`; effective batch `job.batch` reached with micro-batch and accumulation from
     `eligibility.settings` (peak figures from this process's own first step); loss = cross-entropy of
     `label_ids[label]` at the position after the last prompt token, mean over the batch; examples consumed in
     shard order; after each step call `control()`: `"yield"` and `steps >= min_steps` -> stop; `"throttle"` ->
     sleep the last step's duration. Return `B` as float32 arrays (`array.array("f", tensor.tolist())` flattened
     row-major), integer losses `round(x * 1e6)`, `peak_mem_mb` from `mx.get_peak_memory()` or the nearest
     available call (record which in the code comment).
  6. `evaluate`: for each candidate load its `B`, forward the requested sets with no gradient; `probe_loss_e6`,
     `canary_loss_e6`, `regress_loss_e6` as mean cross-entropy × 1e6; correct = argmax over the logits restricted
     to `label_ids` equals the label; `heldout_pass` per item in set order.
  7. `preflight`: a 512×512 matmul on the GPU; load the model; time 3 training steps at micro-batch 1 and 1 at
     micro-batch 2 on a synthetic prompt of `seq_cap` tokens; fill every `PreflightReport` field;
     `vocab_probe` = SHA-256 of the little-endian u32 token ids of the fixed text `"HERA dacp probe: 0123
     abc."`. Implement header-only `layout(...)` separately (architect answers, section 2).
  8. `tokenize`: the model's tokenizer, no special tokens added beyond what the template contains.
Tests (all opt-in):
  - test_preflight_reports_device_ok.
  - test_frozen_a_is_not_changed_and_only_b_trains.
  - test_zero_b_reproduces_base_logits: with `B = 0` the logits equal the unwrapped model's within 1e-5.
  - test_ten_steps_reduce_loss_on_a_tiny_shard.
  - test_two_identical_runs_rel_l2: run the same round twice; print the relative L2 of the two deltas (recorded,
    not asserted: this is the same-backend noise floor for DR7).
Done when: with the extra absent, tests/test_dacp_boundaries.py and tests/test_dacp_trainer.py pass and the new
test file is fully skipped; with it present on the Mac, the live tests pass.
Must not: import mlx at module level; use quantized weights; write anywhere but `cwd/out`; download anything (the
sandbox has no network; `HF_HUB_OFFLINE` need not be set because there is no route).
Live-device check (opt-in, Mac): `HERA_TEST_REAL_GPU=1 .venv/bin/python -m pytest -q
tests/test_dacp_mlx_backend.py`, then `hera dacp preflight --job ID --worker local-mac` through the sandbox;
record `steps_per_ks`, `peak_mem_mb` and whether shader compilation dominates the first step.

## T34 — PyTorch CUDA backend
BLOCKED-ON: DR2, DR4, DR7, DR8
Depends on: T12, T15
Files: src/hera/dacp/trainer/torch_backend.py (new), pyproject.toml (extra `dacp-cuda`),
tests/test_dacp_torch_backend.py (new, opt-in as T33; the CPU-only tests run when `torch` imports, whatever the
environment variable)
Do:
  1. `dacp-cuda = ["torch", "transformers", "safetensors"]`; versions handled as in T33 step 1.
  2. `class Backend: name = "torch-cuda"` when `torch.cuda.is_available()` else `"torch-cpu"`. Imports inside
     methods. Model: `transformers.AutoModelForCausalLM.from_pretrained(model_dir, torch_dtype=torch.float16,
     local_files_only=True)` on the device; on CPU use float32.
  3. The same hand-written LoRA wrapper, loss, optimiser, accumulation, control handling, evaluation, preflight
     and tokenizer rules as T33 steps 4 to 8, with the same names and orientation. `torch.manual_seed(int(seed[:8],
     16))`; no determinism flags. `peak_mem_mb` from `torch.cuda.max_memory_allocated`.
  4. `mem_free_mb` from `torch.cuda.mem_get_info()`.
Tests:
  - (CPU, runs wherever torch is installed, with a 2-layer random tiny model built in the test and saved with
    `save_pretrained`) test_only_b_trains; test_zero_b_reproduces_base_logits; test_delta_layout_matches_state.
  - (opt-in GPU) test_preflight_reports_cuda; test_ten_steps_reduce_loss; test_two_identical_runs_rel_l2 (printed).
Done when: as T33, on the WSL2 PC.
Must not: import torch at module level; call `bitsandbytes` or load a quantized base; enable network access.
Live-device check (opt-in, WSL2 PC): the opt-in test file, then `hera dacp preflight --job ID --worker <pc>`
through bwrap with `train_gpu = "wsl-cuda"`; record the report and any missing-library error in full.

## T35 — Real-hardware runner and calibration
BLOCKED-ON: DR3, DR5, DR7, DR8
Depends on: T14b, T28, T31, T32, T33, T34
Files: scripts/dacp_live.py (new), docs/dev-notes/DACP-LIVE.md (new), tests/test_dacp_live.py (new, all opt-in)
Do:
  1. `scripts/dacp_live.py` (stdlib; calls `hera.cli.main` and reads the database): subcommands
     - `calibrate JOB`: requires the job's `enforce` to be false; runs 10 rounds; prints, per slot: `norm_e6`,
       `probe_loss_e6 - head`, `canary_loss_e6 - head`, and per round the gate margins; then one extra pass that
       assigns the *same* slot to both the Mac and the PC for 5 rounds (a `--pair-slot` mode that builds one slot
       tree and offers it to both workers) and prints the relative L2 and cosine of the two deltas. Ends with
       suggested tolerances: `max observed honest value × 2` for each, labelled as suggestions.
     - `baseline JOB`: one worker, `slots = 1`, the same total steps.
     - `faults JOB`: runs the five corruption trials of design M5 using a wrapper backend name `fake-fault` that is
       available only when `HERA_DACP_FAULT` is set in the *worker's* environment (the wrapper post-processes the
       real backend's delta); 5 trials each; spot-check rate forced to 1/1 for the zero-delta trials.
     - `report JOB`: prints design section 8's table M2 to M10 with measured values and PASS or FAIL, and
       `scan_share_milli` (reported, no pass mark: design section 6.1a).
  2. `DACP-LIVE.md`: the step-by-step runbook for the owner: install extras on each machine, import the model on
     each machine, pair, preflight, calibrate, create the enforced job from the suggested tolerances, main run,
     kill tests (which process to kill and when), takeover with member B, where to paste results.
  3. The `fake-fault` wrapper lives in `scripts/`, not in `src/`.
Tests (opt-in; they only check the script's parsing and its report arithmetic on a recorded metrics fixture):
  - test_report_marks_pass_and_fail_from_fixture_numbers; test_calibrate_refuses_an_enforced_job.
Done when: the two tests pass in CI as skipped-or-pure; the owner has run the runbook once and pasted results.
Must not: lower a tolerance automatically; start an enforced job from the script; stop the owner's model server.
Live-device check (opt-in): the whole runbook. Expected end state: `report` prints PASS for M2 to M10, or the
failing rows with their numbers.

## T36 — Documentation
BLOCKED-ON: DR1
Depends on: T28
Files: docs/DACP.md (new), README.md (rule 10 sentence, module table rows, CLI row), docs/TWO-MACHINES.md (a short
"training" section), docs/dev-notes/OPEN-BUGS.md (add DACP-F1 to F3 from the design's appendix A)
Do:
  1. `docs/DACP.md`: user-facing spec distilled from the design: what it does, the commands, the records, the
     verification layers, what is unverified. No decision records.
  2. README rule 10: add "A mirror is a worker that stores checkpoints for another member's coordinator and runs
     no job." Add the `src/hera/dacp/` row to the module table and `hera dacp ...` to the `cli.py` row.
  3. Copy the three appendix A rows into `OPEN-BUGS.md` under a new heading "Found while designing DACP", each
     marked "no test yet".
Tests: no new test. tests/test_docs_paths.py (which checks only the setup docs) must still pass.
Done when: that test passes and every `src/` and `tests/` path named in `docs/DACP.md` exists (check by hand with
`ls`).
Must not: describe anything unmeasured as measured.

---

## Questions

(Codex writes here.)

## Live results

(The owner pastes opt-in live-device output here, with the date and the machine.)
