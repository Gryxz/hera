# DACP architect answers, 2026-12-02

Date: 2026-12-02. Audience: Alex's Codex stream (`origin/integration`) and the owners. This file is a decision
record. It contains no code.

**Authority.** Owner decision D-DACP-ARCH (`OWNER-DECISIONS-2026-12-02.md`): the blocked DACP architect questions
are answered by a Fable architect pass. **Connor may override any answer.** Each answer was written, then checked
by a separate skeptic pass, then finalized here. Where a check was overruled, the section says so.

**What this session did and did not do.**
- It read `origin/integration` and `origin/loop/20261202` with `git show` and `git log` only (D-BRANCHES). It did
  not check out, edit, commit to or push those branches.
- The ledger with the questions is `origin/integration:docs/dev-notes/DACP-LEDGER.md`. Ledger edits named below
  are for whoever owns that branch.
- Edits to `DACP-MILESTONE-1.md` and `DACP-TASKS.md` named below are **not applied by this commit**. This file is
  the source; the doc edits follow when a ticket lands.
- Line numbers refer to `origin/integration` at cb8e88a unless a branch is named.
- "Checked" means the skeptic pass read the code or ran the named tests on an exported copy of
  `origin/integration`. Nothing was run on Alex's branches themselves.

**Rules that bind every answer.** AGENTS.md hard rules 1, 3 and 7: no safety, privacy, tamper, sandbox or budget
check is weakened; the import allow-list tests are not edited to make room for imports; no model is in the
verdict or privacy path.

Short refs: DM1 = `docs/dev-notes/DACP-MILESTONE-1.md`; TASKS = `docs/dev-notes/DACP-TASKS.md`;
LEDGER = `origin/integration:docs/dev-notes/DACP-LEDGER.md`.

---

## 1. T31: how the yield monitor reaches the sampler and the policy

**Question.** The worker import allow-list permits neither `hera.capability` nor `hera.dacp.eligibility`. What
dependency path does the yield monitor use? And how does the production worker
(`python -m hera.worker.server`) get a real monitor?

**Decision.** The monitor is a **sibling process**. It talks to the worker only through files in the worker's
control directory. The worker listener gains **no import**. No allow-list entry is added. Hard rule 3 needs no
exception. A train-enabled worker **fails closed**: without a live monitor it answers train offers `busy`.

1. New module `src/hera/dacp/yieldmon.py`, run as `python -m hera.dacp.yieldmon --control-dir DIR`. It samples
   every 10 s, applies `eligibility.decide`, and writes `yield` / `throttle` in `DIR`. It also touches a heartbeat
   file `DIR/monitor` on every tick.
2. `worker/server.py` reads the directory with `os` and `time` only (both already allowed). A train offer is
   eligible only when `monitor` is fresh (changed within 30 s) and neither `yield` nor `throttle` exists.
3. No daemon thread is added to the listener. This replaces T31 step 2's thread.

**Reasoning.**
- The blocking check is right and stays. `tests/test_worker_runtime.py::test_worker_imports_only_named_stdlib_
  and_hera_modules` allows `server.py` only the base sets plus a reviewed `extra`.
  `test_the_allow_list_check_catches_a_planted_import` keeps `subprocess` out of `hera/worker/`. Codex was right
  to stop (commit 15ac087; the ledger cites ef6fddd, which does not exist in this repository).
- Injection alone does not work. The first draft injected a monitor into `WorkerServer`. The check showed that
  nothing can build it in production: `main()` is in `hera/worker/` (under the allow-list), `hera/dacp` may not
  import `hera.worker` (`tests/test_dacp_boundaries.py`), and no other module may import `hera.worker`
  (`tests/test_worker_server.py::test_no_coordinator_module_imports_hera_worker`, which also walks function
  bodies and string imports). The result would be a monitor that only tests build.
- The control directory is already the designed channel. `WorkerService.set_control` (`server.py:400`) writes
  `yield` / `throttle` there, the sandbox sees it read-only, and `trainer/core.py:46-53` reads exactly those two
  names. T31's "Must not" says the monitor may stop a job only through the control files. Nothing else calls
  `set_control` after start-up, so the monitor is the only writer at run time.
- DM1 7.2 asks that sampling happen "outside the sandbox" every 10 s. A sibling process does that.
  `control_for(RUN)` is empty, so "neither file exists" equals `mode == "RUN"`, hysteresis included.
- The mTLS listener process stays small. `hera.capability` carries `subprocess`; it is never loaded into the
  listener.
- Fail closed. The first check required it; the second check's design did not have it. A heartbeat adds it
  without an import. DM1 7.2 says "an unknown field never pauses"; that covers a missing *sample field*. A
  missing *monitor* is a different case: the owner asked for yielding and nothing is doing it.

**Checks.** Check 1 (no production wiring, no fail-closed rule) is accepted in full. Check 2 (the sibling
process avoids any test edit) is accepted and is the design. Check 1's proposal to ask the owner for one
allow-list entry is **overruled**: the sibling process makes the exception unnecessary, so nothing waits on an
owner approval. It is kept as the override path below.

**Exact changes (ticket T31, one ticket, buildable now).**
- `src/hera/capability.py`, `docs/CAPABILITY.md`: T31 steps 1 and 3 as written.
- New `src/hera/dacp/yieldmon.py` (stdlib only, not in `PURE`):
  - Hera imports are exactly `hera.capability` and `hera.dacp.eligibility`. Never `hera.worker`.
  - `step(sample_fn, state, now_ms) -> (state, control)`. It builds `eligibility.Sample` from `sample_fn()` and
    returns `decide(...)` and `control_for(mode)`. It never raises: an exception or a non-dict gives an all-None
    sample.
  - Conversion: `cpu_load_1m_milli = int(cpu_load_1m * 1000)`; `mem_free_mb = int(ram_available_gb * 1024)`;
    `cores = cores_logical`. If `cores_logical` is None or below 1, use `cores = 1` and
    `cpu_load_1m_milli = None`. A wrong-typed value becomes None.
  - `write_control(control_dir, control)`: create or unlink `yield` / `throttle` (same logic as `set_control`),
    then touch `monitor`.
  - `main(argv)`: `--control-dir` (required, must exist). Loop every 10 s on `time.monotonic_ns`. Rewrite the
    files on every tick, so the worker clearing them at start does no harm. An `OSError` in one tick is retried
    on the next; the loop does not exit.
- `src/hera/worker/server.py` (no new import statement):
  - Module-level `_train_eligible(control_dir, now_s) -> bool`: true only when `os.stat(control_dir/monitor)`
    succeeds, `abs(now_s - st_mtime) <= 30`, and neither `yield` nor `throttle` exists. Any `OSError` is false.
  - In `WorkerServer.__init__`, when `cfg.train_enabled`: pass
    `eligible=lambda: _train_eligible(cfg.control_dir, time.time())` to `WorkerService`.
  - `WorkerService`'s own default stays `lambda: True` (tests build the service directly).
  - `set_control("")` at start is unchanged; it does not touch `monitor`.
- `tests/test_dacp_yield.py`:
  - The ticket's pmset and capability tests.
  - `test_monitor_sets_yield_on_battery_and_clears_after_three_minutes` and
    `test_monitor_exception_never_pauses`: call `yieldmon.step` with an injected sampler and clock. No thread, no
    real sampler.
  - `test_offer_is_busy_while_paused_and_accepted_after`: fresh heartbeat; `yield` present gives `busy`; removed
    gives accepted. Same for `throttle`.
  - `test_train_worker_without_a_live_monitor_refuses_train_offers`: no `monitor` file, and a 31 s old one, both
    give `busy`.
  - `test_yieldmon_imports_only_capability_and_eligibility` (AST).
  - Subprocess checks: `import hera.dacp.yieldmon` loads no `hera.worker*`, `hera.privacy.gateway`, `hera.agent*`,
    `hera.dacp.coordinator` or `urllib.request`; `import hera.worker.server` still loads no `hera.capability`
    and no `hera.dacp*`.
- Docs: DM1 7.2 "the worker program samples" becomes "the worker's monitor process samples", plus the heartbeat
  rule. TASKS T31: add `yieldmon.py` to Files; step 2 becomes the above. `docs/DACP.md` and the T35 runbook: a
  training worker is started together with the monitor, same user, same `control_dir` (launchd or systemd
  unit). Without it the worker takes no training.
- Ledger: T31 from SKIPPED-UNCLEAR to ready; commit reference 15ac087.

**Must not change.** `tests/test_worker_runtime.py` (`extra`, `STDLIB_ALLOWED`, `HERA_ALLOWED`, `NETWORK`);
`tests/test_network_isolation.py`; the `tests/test_worker_server.py` import tests; `tests/test_dacp_boundaries.py`;
`eligibility.py` purity. No `importlib` or string import in the worker. No re-export of the sampler or policy
through `hera.dhca` or `hera.inference`. No `subprocess` in `hera/worker/`. No launcher outside `hera/worker/`
that imports `hera.worker`.

**Override path (Connor only).** If the monitor must live in the listener process: one function-level
`from ..dacp.yieldmon import build_monitor` behind `cfg.train_enabled`, plus exactly `"hera.dacp.yieldmon"`
(never `"hera.dacp"`) in the `server.py` `extra` set with an owner-approved comment, like the `serve.py` entry.
That is an exception to hard rule 3 and needs his recorded approval. No agent makes that edit without it.

**Confidence.** High on the import analysis (checked twice). Medium on the heartbeat details (30 s window,
wall-clock `mtime`); they are new in this answer and not yet run.

---

## 2. T33: how the backend returns the A/B layouts

**Question.** `trainer/core.py::_entry_preflight` unpacks the whole backend dictionary into the strict
`PreflightReport`. Where do the layouts for `hera dacp preflight --emit-layout` go?

**Decision.** Neither the record nor the `preflight()` return value changes. The layout comes from a new backend
method, run as a coordinator-local sandboxed trainer call that needs no job and no worker.

1. `dacp/preflight` stays byte-identical. `backend.preflight(model_dir, job)` returns exactly the nine
   measurement keys. An extra key still fails closed (exit 4).
2. New Protocol method `TrainerBackend.layout(model_dir, layer_from, layer_to, targets) -> list` of
   `[name, out, in]`, `name = "l<i>.<module>"`, PEFT orientation. It reads stored weight shapes only. It does
   not use the GPU, train or write.
3. A trainer **flag**, not a new entry: `python -m hera.dacp.trainer --entry preflight --emit-layout` reads
   `layout-request.json` and writes only `out/layout.json`. The worker never passes the flag.
4. CLI: `hera dacp preflight --emit-layout OUT.json --config JOB.toml`, exclusive with `--job/--worker`. It runs
   through `localrun.run_entry`, sandboxed, network off, `gpu=None`, after `labels.require_public`.
5. The layout is never taken from a worker.
6. `hera dacp job create --layout` validates the layout against the config with the same validator.

**Reasoning.**
- The strict record is the design: DM1 4.x (lines 474, 517-519) fixes the fields and the 4 KiB cap;
  `records.py:266-280` is that list; `core.py:192-199` passes `**info`. Widening it would loosen a
  worker-written, strictly validated record (hard rule 1).
- The job-bound path cannot produce the layout. `cli._preflight` (`cli.py:300-312`) needs a job; `create_job`
  (`coordinator.py:200-239`) needs the layout first.
- A worker-origin layout would let a worker choose `n_params` and the A matrices. DM1 6.1 labels preflight
  records `worker-output`.
- Precedent: `build_dataset` (`coordinator.py:114-169`) runs the trainer locally with `--dataset-build`.
- A flag keeps the job-spec enum closed (DM1 4.6: `train eval preflight tokenize`). The worker builds argv from
  the spec's entry and backend only (`server.py:476`).
- `tensorfile` needs strictly ascending ASCII names (`tensorfile.py:62-67`), so the validator pins order and the
  exact name set.

**Checks.** The check found the answer sound. Its four amendments are all adopted: validate in `job create`; an
explicit 4096-byte check; refuse quantized models; state the torch rule (section 3).

**Exact changes (ticket T33; T34 reuses the shared parts).**
- `src/hera/interfaces.py`: add `layout(...)` to `TrainerBackend`.
- `src/hera/dacp/records.py`: pure `validate_layout(obj, layer_from, layer_to, targets) -> list`. Exactly
  `(layer_to - layer_from + 1) * len(targets)` entries; each a 3-item list `[str, int, int]` by `type() is`;
  `1 <= out, in <= 2**31 - 1`; names equal exactly the set `l<i>.<module>` for the request, strictly ascending by
  ASCII bytes. Anything else raises. (It lives in `records.py` so both the CLI and the trainer import it without
  a new dependency edge.)
- `src/hera/dacp/trainer/core.py`:
  - `_entry_emit_layout(backend, cwd, model_dir)`. Read `layout-request.json`; **check `len(raw) <= 4096`
    itself** (`_read` caps only at `tensorfile.MAX_BYTES`). It is a JSON object with exactly `layer_from`,
    `layer_to`, `targets`; ints in the `SMALL` range, `layer_from <= layer_to`; `targets` non-empty, distinct,
    sorted, from the seven `_TARGET` names. A bad request is exit 2. Call `backend.layout` through
    `_backend_call`, validate, write `out/layout.json` as canonical ASCII JSON. A validation failure is exit 4.
  - `run(..., emit_layout: bool = False)`: exit 2 if `emit_layout and entry != "preflight"`.
- `src/hera/dacp/trainer/__main__.py`: `--emit-layout` (store_true).
- `src/hera/dacp/trainer/fake_backend.py`: `layout()` returns `[name, 4, 2]` per requested name, sorted.
- `src/hera/dacp/localrun.py`: `run_entry(..., emit_layout: bool = False)` appends the flag.
- `src/hera/dacp/cli.py`:
  - `preflight`: `--job` and `--worker` no longer argparse-required; add `--emit-layout OUT` and
    `--config JOB.toml`. Exactly one mode; anything else is exit 3.
  - Emit mode: network off; read `inputs.base_model`, `params.layer_from`, `params.layer_to`, `params.targets`;
    `labels.require_public` on the model tree and members; materialise the model to a temporary directory; run
    with `gpu=None` and the backend from `[dacp].backend`; refuse `allow_unsandboxed`.
  - Require exit 0, no timeout, file set exactly `{"out/layout.json"}`, size `<= 65536`. Re-run
    `validate_layout` in the CLI process. Write OUT. Print the entry count.
  - `job create`: run `validate_layout(layout, params.layer_from, params.layer_to, params.targets)` before
    `create_job`. A mismatch is exit 3.
- `mlx_backend.py`: `layout` from safetensors headers; no Metal; imports inside the method. It raises (exit 4)
  on a quantized model: `config.json` has a `quantization` key, or `.scales` / `.biases` tensors sit next to a
  targeted weight. `preflight` returns only the nine keys.
- Tests, `tests/test_dacp_trainer.py`: `test_emit_layout_writes_sorted_validated_layout` (includes `l10` before
  `l2`); `test_emit_layout_rejects_bad_request`; `test_emit_layout_only_with_preflight_entry`;
  `test_backend_layout_with_wrong_names_or_dims_is_backend_error`;
  `test_preflight_extra_key_still_fails_closed`.
- Tests, `tests/test_dacp_cli.py`: `test_preflight_emit_layout_then_job_create_round_trip`;
  `test_emit_layout_refuses_a_non_public_model`; `test_preflight_mode_flags_are_exclusive`;
  `test_job_create_refuses_a_layout_that_does_not_match_the_config`. The existing
  `test_preflight_uses_configured_backend_and_selected_worker` stays green unchanged.
- Opt-in `tests/test_dacp_mlx_backend.py`: `test_layout_matches_wrapped_module_shapes`;
  `test_layout_refuses_a_quantized_model`.
- Docs: TASKS T33 step 7's last sentence becomes "Implement `layout(...)` (see this file, section 2)". The T28
  line gains the `--emit-layout OUT --config JOB.toml` form.

**Must not change.** `records.PreflightReport`, its cap, the `dacp/preflight` kind; `ENTRIES`,
`inference.TRAIN_ENTRIES`, job-spec validation; `worker/server.py`, `worker/runtime.py`, the worker's output path
list; `RoundDriver.preflight`, `layout_for`, `create_job`'s signature; any allow-list or isolation test. No
schema bump. `pyproject` dependencies stay `[]`.

**Confidence.** High. Not run; decided from reading the code. The ledger's commits 52b2d96 and 2132855 are not
reachable in this clone.

---

## 3. T34: the same contract for CUDA and CPU

**Question.** T34 step 3 inherits T33's layout requirement. Does one preflight contract cover CUDA and CPU?

**Decision.** Yes. One contract covers `mlx`, `torch-cuda` and `torch-cpu`. It is section 2, with the shared
plumbing landing once. T34's code is unblocked; its live check still waits for the WSL2 PC.

1. `preflight` returns only the nine `PreflightReport` keys on CUDA and on CPU.
2. The torch backend implements `layout(...)` with the same names, orientation and order as MLX.
3. `layout` is device-independent and header-only. The result is the same for `torch-cuda` and `torch-cpu`.
4. Whichever of T33 and T34 lands first adds the shared parts of section 2 exactly as written there. The other
   adds only its `Backend.layout`.

**Reasoning.**
- TASKS T34 step 3 says "the same ... preflight ... rules as T33 steps 4 to 8, with the same names and
  orientation".
- The layout belongs to the base model and the job parameters. `create_job` (`coordinator.py:231-239`) derives
  `a_file`, `genesis_state`, `n_tensors` and `n_params` from it. Workers on different backends train the same
  job; `layout_for` (`core.py:59-73`) checks it. A device-dependent layout would make deltas incomparable.
- The record's `backend` field already tells CUDA from CPU.

**Checks.** Accepted: the CPU preflight values were undefined; a full float32 load to read shapes is too
expensive (about 32 GB for an 8B model); the emitted list must be checked by the CLI, not trusted. **Overruled:**
the check's alternative plumbing (auto-detect `layout-request.json` without `job.json`; `--backend NAME
--model-dir DIR` on the CLI). It conflicts with section 2. One mechanism is kept: the explicit `--emit-layout`
flag and `--config JOB.toml`. An explicit flag cannot be triggered by a stray file in a tree, and the model comes
from the store after `require_public`, not from a path on the command line.

**Exact changes (ticket T34).**
- `src/hera/dacp/trainer/torch_backend.py`:
  - `layout(...)`: read shapes from safetensors headers only (`safetensors.safe_open`, `get_slice(k).get_shape()`),
    following `model.safetensors.index.json` for sharded checkpoints. Map
    `model.layers.{i}.self_attn.{q,k,v,o}_proj.weight` and `model.layers.{i}.mlp.{gate,up,down}_proj.weight` to
    `l<i>.<module>`, `[out, in]`. No model load, no device API, no dtype dependence. A missing or non-2-D weight
    raises. Imports inside the method.
  - `preflight()` on CUDA: `device_ok` from a 512x512 matmul on `cuda:0`; `mem_total_mb`, `mem_free_mb` from
    `torch.cuda.mem_get_info()`; `peak_mem_mb` from `torch.cuda.max_memory_allocated()`; `compute_dtype` `fp16`.
  - `preflight()` on CPU (`name == "torch-cpu"`): no `torch.cuda` call of any kind. `device_ok` from a 512x512
    CPU matmul. `mem_total_mb`, `mem_free_mb` from `os.sysconf("SC_PHYS_PAGES")` and `"SC_AVPHYS_PAGES"` times
    the page size. `peak_mem_mb` from `resource.getrusage(RUSAGE_SELF).ru_maxrss // 1024`. `compute_dtype`
    `fp32`. Where a `sysconf` name does not exist the call raises, which is a backend error (exit 4). So
    `torch-cpu` preflight is Linux and WSL2 only in M1. That is a stated limit, not a silent default.
- Tests, `tests/test_dacp_torch_backend.py`, CPU, on the tiny 2-layer `save_pretrained` model:
  `test_layout_matches_wrapped_module_shapes`; `test_layout_is_sorted_and_reads_no_weights`;
  `test_cpu_preflight_returns_nine_keys_without_cuda` (the `torch.cuda` functions are patched to raise;
  `compute_dtype == "fp32"`); `test_delta_layout_matches_state` (B is `(out, rank)`, A is `(rank, in)`).
  Opt-in GPU: `test_preflight_reports_cuda` (exactly nine keys).
- Ledger: record under T33 and T34 that this file resolves the question.

**Must not change.** Everything in section 2's list. No module-level torch import. No `bitsandbytes` or
quantized load. No network.

**Confidence.** High on the contract. Medium on the CPU value sources (`ru_maxrss` units and the `sysconf` names
were not run here) and on `fp16` for CUDA where the T34 ticket text says otherwise; the ticket wins on that
point.

---

## 4. T19 Q1: the `settings` example versus the formula

**Question.** `settings(8, 8000, 3000, 500) -> mb 8` contradicts the formula (budget 6400, peak 6500 gives 4).
Which is wrong?

**Decision.** The example was wrong. The rule stands. The corrected example `(8, 8200, 3000, 500) -> mb 8`
(budget 6560) is the contract. Nothing to implement.

**Reasoning.** DM1 7.3 fixes the rule: the largest of 8, 4, 2, 1 that divides `batch` and whose predicted peak
fits in 80% of `mem_free_mb`. `8000 * 80 // 100 = 6400`; `3000 + 7 * 500 = 6500`. Changing the rule to fit an
example would weaken a budget check (hard rule 1). Commit c8f3209 fixed the example; `eligibility.py:56-63`
implements the rule; `tests/test_dacp_eligibility.py::test_settings_table` asserts it. Checked by running five
rows against the integration module: all match.

**Checks.** Sound. One note kept for later: when nothing fits, `settings()` still returns `mb 1` (the ticket's
fallback). Memory protection in that case rests on `decide()`'s `mem_floor_mb` pause, not on `settings()`.

**Exact changes.** None. LEDGER:171 already records it.

**Must not change.** The 80% factor, the `<=` comparison, the integer floor division, the candidate order.

**Confidence.** High.

---

## 5. T19 Q2: the anchor of the resume wait

**Question.** Is `eligible_since_ms` anchored at the first eligible sample after a PAUSE?

**Decision.** Yes. The 180 s wait counts from the first eligible sample, not from the pausing sample. Pausing
sample at 0 and first eligible sample at 10 s gives RUN at 190 s.

**Reasoning.** DM1 7.2 requires "continuous eligibility". The pausing sample is ineligible by definition.
Anchoring there would shorten the anti-flapping delay. `eligibility.py:41-49` does this: any pause condition
returns `State("PAUSE", None)`. This is the stricter reading. Checked by running the 190 s case.

**Checks.** Sound, no problems. Caveat: "continuous" means "every 10 s sample was eligible".

**Exact changes.** No code change. Optional: reword the T19 test line in TASKS ("the wait counts from the first
eligible sample"); add an assertion to `tests/test_dacp_eligibility.py`: from `State("PAUSE", None)` with the
first eligible sample at 10_000, PAUSE at 180_000 and RUN at 190_000.

**Must not change.** `resume_after_ms = 180_000`; the reset to None on any pause condition; the `>=` comparison;
the rule that a None field never pauses.

**Confidence.** High.

---

## 6. T17: the three leading output slots

**Question.** `_on_result` drops duplicate output hashes, so equal stdout and stderr shift `outputs[3:]`. Three
fixed slots, or skip by hash in `_verify`?

**Decision.** Three fixed slots for a `train` job. `_verify` does not skip by hash. This confirms the answer of
2026-12-02 already in the ledger (LEDGER:240-245). It is implemented. No change.

- A `train` reply lists record, stdout, stderr, always all three, an equal hash listed twice. Output files
  follow in the DM1 4.6 order, each listed even if its hash repeats.
- `_verify` reads `outputs[3:]` by position against `Job.expect_sizes`. Fewer than three outputs is a `mismatch`
  before any download.
- `command` jobs keep the de-duplicated listing.
- `Job.expect_sizes` refuses 0 and non-integers.

**Reasoning.** The stream hashes are named only inside the record, which the coordinator has not downloaded
when it checks sizes. Skip-by-hash would mean downloading first or guessing, and an unsized extra object could
pass as a stream. Positional slots keep the size check in front of every download. Code: `server.py:611-617`;
`dispatch.py:939-954` and `:321-335`. Tests: `tests/test_dacp_worker.py:50,64`;
`tests/test_dacp_dispatch_hooks.py:242` and the following test.

**Checks.** Sound. Nothing else reads `reply.outputs` by position.

**Exact changes.** None. Ledger: T17 row to "done", pointing at LEDGER:240.

**Must not change.** The `len(reply.outputs) < 3` guard; the size match before download; the consistent-size-
per-hash check; `RECORD_CAP_BYTES`, `MAX_RESULT_OBJECT_BYTES`, `MAX_RESULT_TOTAL_BYTES`; the wire format. Any
future worker output file is appended after slot 3.

**Confidence.** High.

---

## 7. T13: `train` and the inference router

**Question.** Does `router.PREFERENCE` get a `train` entry?

**Decision.** No. `train` bypasses the inference router. `route` refuses a `train` spec with `no_adapter`
whatever a snapshot claims. The round driver picks the worker and pins the job through `Job.pin_worker`.
Already implemented. No change.

**Reasoning.** DM1 4.6 (lines 582-584), TASKS T13 step 3 and LEDGER:165-167 say the same. The router chooses
from snapshots that workers report themselves; a `train` entry would let a snapshot claim influence where
training runs. No inference adapter implements `train`. Code: `router.py:87-88` (refusal before any snapshot
read); `dispatch.py:526-529` (unpinned `train` refused), `:253-264` (never pinned to `local`). Tests:
`tests/test_inference_router.py:110-112,579`. Checked: `test_inference_router.py` and `test_dacp_jobspec.py`,
96 passed on an export.

**Checks.** Sound. Nit: the ledger's T13 note (LEDGER:115) says the refusal is "at step 2"; it is now at the
pre-snapshot guard.

**Exact changes.** None. Later tickets never call `inference.router.route` for a `train` spec. Ledger: mark
LEDGER:115 answered and fix "at step 2".

**Must not change.** No `train` key in `PREFERENCE`; the guard at `router.py:87-88` stays ahead of the snapshot
read; no adapter declares `train`; the three dispatch rules above.

**Confidence.** High.

---

## 8. T23: what a contribution records for byte-identical deltas

**Question.** Two honest workers deliver the same delta bytes. The artifact has one immutable origin, and
`add_contribution` requires the output's origin to match the worker. What is recorded?

**Decision.** The rule implemented in 4b60d15 is confirmed. Attribution is per delivery, through the accepted
lease and that worker's own receipt.

- `output_hash` is the delta hash when the indexed delta is a `worker-output` with origin `worker:<this worker>`.
  Otherwise it is this worker's receipt hash. Receipts of different slots are always distinct bytes (the receipt
  names the round spec and slot; the spec names slot, attempt and salt).
- `dacp_slots.delta_hash` always holds the delivered delta.
- Edge cases, as the code does them:
  - (a) Lease, result tree or round spec cannot be bound: `output_hash=None`, `lease_id=None`, slot rejected
    (reason `receipt` unless the screen already gave a structural reason), **no FAULT** (no lease is bound).
  - (b) Lease bound, receipt not this worker's or not matching: `output_hash=None`, `lease_id` kept, slot
    rejected, FAULT under that lease.
  - (c) Receipt bound, screen or probe rejects: the output is still attributed by the rule above.
- Screen rejections apply in calibration mode too.

**Reasoning.** `experiments/records.py:80-83` refuses an output whose origin is not `worker:<id>`;
`artifacts/index.py:111-113` keeps the first origin for ever. DM1 6.3's `output_hash=<delta>` cannot hold for the
second deliverer without weakening one of those (hard rule 1). `coordinator.py:683-743` binds lease, epoch, tree,
spec and receipt before attributing. Contributions are "data, never evidence" (DM1 6.3). Checked:
`test_dacp_round_commit.py`, `test_experiments_records.py`, `test_dacp_round_dispatch.py`, 60 passed on an
export.

**Checks.** The ruling was confirmed. Accepted corrections: the first draft's doc fix was incomplete (unbound
deliveries also have `lease_id=None` and no FAULT), and it misstated the reason (the screen's structural reason
wins over `receipt`). Both are in the decision above.

**Exact changes.** No code change. Docs, for the design branch's next doc pass:
- DM1 6.3, row "Slot accepted or rejected": `output_hash=<delta if its index origin is this worker, else this
  worker's receipt; none when the receipt cannot be bound>`, `lease_id=<lease job id; none when the accepted
  lease and result tree cannot be bound>`.
- TASKS T23 step 3: the same. Step 2: add "only when the slot's accepted lease is bound; an unbound delivery is
  rejected without a FAULT".
- Ledger: nothing; 4b60d15 already closed the question.

**Must not change.** `add_contribution`'s origin check; `index.record`'s first-origin rule; the binding in
`coordinator._screen_delivery`. No artifact is relabelled. No second origin is recorded.

**Accepted residual risk.** A worker that uploads another worker's exact receipt bytes first makes the victim's
slot fail closed with a FAULT. Receipts carry `wall_ms` and loss values, so this is impractical, and it fails
closed.

**Confidence.** High.

---

## 9. T23: screening FAULTs and the reliability estimator

**Question.** A screening FAULT under an epoch that already has an accepted transport result is dropped by
`reliability.outcomes_from_records`. Is that acceptable?

**Decision.** Acceptable for M1 **as a documented known limit, not as "by design"**. `dhca/reliability.py` is
not changed.

- Nothing in production reads the estimator: `scheduler.load_reliability` and `reliability.estimates` are
  called only from tests, and `src/hera/dacp` only writes FAULT events. No M1 dispatch, exclusion or verdict
  depends on it.
- The cost, stated plainly: the estimator's `c_i` axis is a correctness reputation (the R8 audit-rate input).
  DACP content faults, spot-check mismatches in particular, never reach it. A worker can fail DACP audits and
  keep a high `c_i`.
- The count of DACP content faults is the FAULT `worker_outcome` events under DACP task ids (deduplicated by
  `_fault`), or equally `dacp_slots` rows with `state='REJECTED'` and a non-null `lease_job_id`.
- **Before** any consumer of `estimates` / `load_reliability` is wired for workers that run DACP jobs, a
  separate post-acceptance correctness record is added. The epoch rule is not loosened to get there.

**Reasoning.** `reliability.py:153-155` drops a non-ACCEPTED outcome whose `(job_id, epoch)` has an accepted
result. That protects every DHCA workload from late or forged faults. Loosening it would weaken a check.

**Checks.** Accepted in full, and the first draft is revised. It was wrong that the estimator measures
"transport and lease outcomes only" (`reliability.py:1-52` defines the correctness posterior, `FAULT_WEIGHT=25`).
DM1 lines 632-635 map rejects to `count_worker_fault`, so the design meant these faults to count. The first
draft's "authoritative count" was also wrong: `verdict='reject'` includes calibration-mode flags
(`coordinator.py:984-989`), and the per-round `rejected` metric misses spot-replaced attempts.

**Exact changes.** No code change.
- TASKS T23 step 2 gains: "The FAULT is an audit record. Because the epoch already has an accepted transport
  result, `reliability.outcomes_from_records` drops it, so DACP content faults do not lower the worker's `c_i`.
  Known M1 limit: nothing reads `estimates` in production. Before a consumer is wired, add a separate
  post-acceptance correctness record, without loosening the epoch rule."
- The same item goes in `docs/dev-notes/CLEANUP-LATER.md`.
- `test_screen_fault_is_recorded_under_the_accepted_lease` keeps asserting the `task_events` row.

**Must not change.** `dhca/reliability.py`.

**Confidence.** High.

---

## 10. T26 and T27: byte-identical artifacts and worker ancestry (new ticket T37, OPEN BUG DACP-F4)

**Question.** Round-one Nesterov momentum can be byte-identical to a worker delta, so the committed round cannot
be replicated (T26). Zero SGD momentum is byte-identical to the genesis state and gains predecessor ancestry;
the lineage check then refuses round-three preflight (T27). How are byte-identical artifacts handled?

**Decision.** Both refusals are correct and stay. The coordinator stops writing onto an existing hash, using
the salt HDT1 already has. New ticket **T37, "no-alias rule"**. New bug **DACP-F4** (a denial of service, below).

1. **Derived files take a fresh salt.** A tensor file the coordinator derives from worker data (evaluation
   candidates, the pre-gate new state, and the state, momentum and bundle of `checkpoints.commit`) takes the
   first salt whose hash is neither scanner-blocked nor already indexed. One exception: an existing row with
   origin `local:dacp` whose label already lists every requested parent is reused (idempotent re-put after a
   restart; the label does not change).
2. **Unchanged tensors reuse the predecessor.** In `commit`, a state or momentum whose tensors equal the
   predecessor's (same bytes at the predecessor file's salt) reuses the predecessor's hash and writes no label.
   This is the SGD case (`aggregate.py:118-121` returns the velocity unchanged).
3. **Each job gets its own genesis object.** `create_job` writes `genesis_state` at the first salt whose hash is
   not indexed at all (no reuse exception). `checkpoints.genesis` stops re-putting zeros at salt 0: it checks
   that the stored `manifest.genesis_state` is the zero encoding at its stored salt, and records only the local
   parent on it. The genesis momentum is written the same way.
4. No label or `derived_from` entry is ever removed or edited. The three origin checks stay exactly as they are.

**Reasoning.**
- Checks that stay: `mirror.py:30-38` refuses any object with a `worker:` origin (T26 "Must not");
  `coordinator.py:307-339` refuses worker origin anywhere in the genesis-input lineage (DR6).
- Cause: `labels.put_tensors` always starts at salt 0; `index.record` keeps the first origin while the label
  gains the new parents. A coincidental byte match silently merges two provenances.
- Why salt works: `checkpoints.recompute` and `_genesis_ok` read the salt from the stored file, so any salt
  verifies locally and on an importer (DM1 6.4 step 4 unchanged). `create_job` puts whatever hash `put_tensors`
  returns into the manifest, so genesis does not need salt 0.
- **DACP-F4, reproduced** on an export with the `test_dacp_round_commit` fixtures: round 1 honest; in round 2 a
  worker returns `delta = -state`. The slot is correctly rejected (`probe`) and the round commits. But the
  evaluation candidate `fl32(theta + delta)` (`coordinator.py:978-980`) is all zeros, hashes to `genesis_state`,
  and adds the worker's delta to the genesis label. `_check_job_provenance` then raises and rounds 3 and 4 end
  ABANDONED. One rejected delivery stops the job for good.
- **The impact is wider than one job.** The zero genesis at salt 0 depends only on the B layout. Every job on
  that base model and layout shares that object and its label. Once the label has worker ancestry, every later
  job on that layout is refused at preflight on that machine.

**Checks.** Accepted in full; the first draft is revised. Its advice "start a new job" recovered nothing,
because a new job got the same poisoned genesis object; point 3 fixes that. Its claim that genesis must keep
salt 0 was wrong. It broke `test_worker_owned_checkpoint_object_refuses_replication_after_commit` without saying
so; that test is handled below. The line "the gate evaluates the bytes that are committed" is corrected: when
the state is unchanged the gate evaluates the same tensors, at a different salt.

**Exact changes (ticket T37; first a strict xfail test for DACP-F4, per AGENTS.md).**
- `docs/dev-notes/OPEN-BUGS.md`: row DACP-F4. Impact: every job on the layout created before the fix.
- `src/hera/dacp/labels.py`: `put_tensors(..., fresh: bool = False, reuse: bool = True)`. With `fresh=True` the
  `is_blocked` predicate given to `tensorfile.encode_clean` also returns True when `index.get(conn, h)` exists,
  unless `reuse` is true, the origin is `local:dacp` and the label's `derived_from` contains every requested
  parent.
- `src/hera/dacp/checkpoints.py`:
  - `commit`: `fresh=True` for state, momentum and bundle. Before writing, if
    `sha256(encode(velocity, salt=<salt of pred.momentum>)) == pred.momentum`, use `pred.momentum` and skip the
    put. The same test for the state against `pred.state`.
  - `genesis`: no re-put at salt 0; verify and label the manifest's stored object as in point 3. Momentum with
    `fresh=True, reuse=False`.
- `src/hera/dacp/coordinator.py`:
  - `create_job`: `genesis_state` with `fresh=True, reuse=False`.
  - `:978` (candidates) and `:1047` (new state): `fresh=True`. The `:1047` parents become
    `[manifest, head checkpoint, head.state, *deltas]` so `commit` reuses that exact file.
- Tests:
  - `test_negating_delta_cannot_poison_genesis_lineage`: the reproduction. Rounds 3 and 4 lease slots; the
    genesis label has no worker ancestor; **a second job created afterwards on the same layout passes
    preflight**.
  - `test_two_jobs_on_one_layout_have_distinct_genesis_states`: both verify with `_genesis_ok`.
  - `test_identical_deltas_under_nesterov_replicate`: the T26 fixture with default Nesterov returns `ok`; the
    momentum hash differs from the delta hash; the delta row keeps its `worker:` origin; the mirror holds no
    worker-origin object.
  - `test_sgd_momentum_is_reused_and_round_three_preflights`.
  - `test_recompute_accepts_a_salted_state`.
  - **Rewrite** `tests/test_dacp_mirror.py::test_worker_owned_checkpoint_object_refuses_replication_after_commit`.
    Today it gets its worker-origin object through the alias. It must build that object directly (index a
    worker-origin object and put it among the checkpoint objects) and keep every refusal assertion. It is not
    deleted, xfailed or loosened.
- Docs: one paragraph in DM1 4.3 / 6.1; the T26 and T27 ledger notes point to T37.

**Recovery, stated honestly.** Labels are never repaired. A job whose genesis label has worker ancestry stays
refused, and so does an aliased committed round's replication. A new job helps **only after T37**, because only
then does it get its own genesis object.

**Known limit.** Salts are capped at 4095. Per-job genesis uses one salt per job per layout per store. At the
cap `create_job` fails closed. This is recorded, not solved, in M1.

**Must not change.** `mirror._prepare`, `_public_local_label`, `_check_job_provenance`, `index.record`'s origin
rule, anything under `privacy/`. No schema change.

**Confidence.** Medium. The diagnosis and the reproduction were checked. The fix is specified, not built; the
genesis part in particular has not been run.

---

## 11. T28: rollback after finish

**Question.** Manual rollback refuses a finished job. Should rollback after finish be supported?

**Decision.** Not in M1. `finished` is terminal. `hera dacp rollback` on a finished job is refused with exit 3,
as built. **No fork mechanism is pinned now**; it is an M2 open question with constraints.

- M2 constraints: the finished experiment, its adapter link and its `finished` event are never edited; a fork is
  a new job and a new `diloco` experiment; every inherited checkpoint is re-verified locally.
- Recorded fact: `mirror.import_chain` does **not** support a local fork today. It refuses a job id already
  registered locally (`mirror.py:210`), refuses the same coordinator id (`mirror.py:206-207`), adopts only the
  newest passing checkpoint, and sets no experiment `parent`. A fork needs new code. Those refusals are
  provenance and tamper checks and are not loosened to make a fork fit.
- Rollback of `running` and `stalled` jobs stays as built. A `created` job has no verified checkpoint; its
  rollback is already refused.
- Rollback of a `stopped` job sets the status to `running`, as built. Ruling: keep it for M1 and document it. A
  manual rollback is an explicit owner action that resumes the job. Connor may override.

**Reasoning.** `_finish_job` (`coordinator.py:1101-1120`) writes the adapter link, the `final_gate` note, the
`finished` event and the job status in one atomic block. `experiments/store.py:298-311` refuses any output link
after `finished`. Moving the head would leave a link and a gate result that no longer describe the head.
`cli.py:356-357` raises; `run()` maps it to exit 3.

**Checks.** The M1 part was confirmed. Accepted: the first draft's M2 contract ("the existing import path
against the local store") contradicts the code, so it is withdrawn and replaced by constraints. The check asked
for the `stopped` case to go to Connor as a question; it is decided here instead (keep as built, documented),
because the owners asked for decisions now and the behaviour is unchanged.

**Exact changes.** Docs and one test only.
- DM1 6.3 "Manual" bullet: "A finished job cannot be rolled back. Continuing from an earlier round of a finished
  job is an M2 fork and needs its own design. Rolling back a stopped job resumes it."
- TASKS T28: the refusal and `test_rollback_refuses_a_finished_job` in `tests/test_dacp_cli.py` (exit 3; head
  pin, lineage, experiment events and job status unchanged). Add it if it is not already there.

**Must not change.** `_finish_job`; the experiment ledger's append-only and finished-output guards;
`import_chain`'s refusals.

**Confidence.** High on M1. The fork is deliberately left open.

---

## 12. T29 Q1: the spot draw in the simulation

**Question.** Is no spot check meant outside `dacp-lazy`, or the keyed draw everywhere?

**Decision.** Both, with clear roles. The six named scenarios stay without the random draw (`dacp-lazy` checks
every delivery). That is the pinned baseline. The protocol-faithful configuration (`spot_draw=True`, the
manifest's 1/4, key 32 bytes of 0x11) becomes a **tested** configuration with assertions for every scenario.
Nothing is tuned.

**Reasoning.** Every scenario was run both ways on an export. Without draw: honest and churn 29 committed, 1
rolled back, no rejection, final loss 0; corrupt: w3 rejected `probe` 5 times (the ticket's numbers). With draw:
honest and churn identical, 9 spot checks, none failing; corrupt: only w3 rejected; mixed identical to the
no-draw run; calibration: `hold`, one failed spot recorded and not applied. No honest worker is ever rejected.
The production coordinator (`coordinator.py:997`) always runs the keyed draw, so CI must prove that
configuration too (DR5).

**Checks.** Sound. Corrections taken: the only existing pinned hash is for `dacp-honest` and the draw does not
change it; `docs/SIM.md` already states the limit; the mixed scenario gets the strict per-layer assertions.

**Exact changes.** `tests/test_dacp_sim.py`: add `test_keyed_spot_draw_keeps_every_safety_property`, with
`spot_draw=True`:
- honest and churn: `rejected == ()`, the convergence bound, `promote`.
- corrupt: only w3 rejected; reasons within {probe, canary, norm_cap, spot}; the convergence bound; `promote`.
  Pin its `state_sha256` as a second constant.
- mixed: the existing per-layer assertions, unchanged (the run is identical).
- calibration: no `slot_rejected` or `slot_replaced` for spot; at least one `slot_replaced_would`; final loss
  above initial / 10.

Keep `test_the_keyed_spot_draw_is_wired_but_off_by_default`. TASKS T29 step 5 and the corrupt-test text say
which configuration each assertion belongs to. No `docs/SIM.md` change.

**Must not change.** `example_job` tolerances; `spot_num` / `spot_den`; the honest pinned hash; the default
`spot_draw=False`.

**Confidence.** High.

---

## 13. T29 Q2: the per-round fault in `dacp-mixed`

**Question.** `SimTrainWorker` has one `fault`; `dacp-mixed` uses four entries with the same `worker_id` and
disjoint `fault_rounds`. Confirm, or give a field.

**Decision.** Confirmed. No new field. A worker named in more than one entry is valid only if every entry has a
non-empty `fault_rounds`, the sets are pairwise disjoint, and every entry has the same `profile`. Anything else
raises `ValueError`. In a round no entry names, the worker is honest. An override entry placed before a default
entry with empty `fault_rounds` is now forbidden; nothing uses that pattern.

**Reasoning.** `sim.py:163-165` picks the first matching entry, so an entry with empty `fault_rounds` silently
shadows later ones. `sim.py:113` takes the first entry's profile. The ticket's dataclass stays byte-for-byte.

**Checks.** Sound. Taken: the check goes in `_Run.__init__`, because `simulate_takeover` (`sim.py:361-433`)
builds `_Run` directly; the module docstring must be updated.

**Exact changes.**
- `src/hera/dacp/sim.py`: the check in `_Run.__init__`. Update the docstring (lines 10-12). In the same check,
  reject a `fault` that is not in `FAULTS` (today a misspelt fault is silently honest).
- `tests/test_dacp_sim.py`: `test_duplicate_worker_entries_must_be_disjoint` (overlap, empty `fault_rounds`,
  differing profile each raise; `simulate_takeover` raises too); `test_unknown_fault_is_refused`.
- TASKS T29 step 2: one sentence with the rule.

**Must not change.** The `SimTrainWorker` fields; the `dacp-mixed` construction; any gate or tolerance.

**Confidence.** High.

---

## 14. T29 Q3 and Q4: extra `Result` fields and the timing model

**Question.** `Result` also has `losses_e6_initial` and `spots`. Timing: is the implemented model the contract?

**Decision.** Both confirmed as implemented. Docs only.

**Timing, as the contract.** A lease starts at round start or at a re-assignment. The holder delivers at
`end - 1` and TICK comes at `end`. A worker that falls asleep during its lease loses it at that moment
(`LEASE_ENDED expired`), and that worker is excluded from that slot only. Free slots are offered at round start
and right after each expiry, in ascending `worker_id` order, to awake workers that hold no slot at that moment
and are not excluded from the slot. A slot still OPEN at TICK is DROPPED.

**Reasoning.** The ticket's tests use `losses_e6_initial` by name; the lazy-worker assertion needs the
evaluator's norm per round. Checked: `dacp-churn` gives committed 29, rolled back 1, abandoned 0, final loss 0;
`tests/test_dacp_sim.py` and `tests/test_dhca_sim.py`, 45 passed on an export.

**Checks.** Sound. Taken: DM1 4.7 says a worker never holds two slots "at the same time"; TASKS step 6's "one
slot per worker per round" is the outlier and is corrected. Note for trace readers: `slot_dropped` for a
reopened slot names the last lease holder, not a current one.

**Exact changes.** TASKS T29 step 5 lists the two fields. Step 6 takes the timing paragraph above and changes
"one slot per worker per round" to "never two slots at the same time". No code change.

**Must not change.** Nothing in `sim.py` for this answer.

**Confidence.** High.

---

## 15. T25 follow-up: rooting job inputs against GC

**Question.** The eval-set hash is named only inside the manifest, which GC does not traverse. How are job
inputs rooted across long idle periods?

**Decision.** With **append-only experiment input links**, the way the import path already does it. Not with
pins.

**Reasoning.**
- `mirror._publish` (`mirror.py:304-308`) already links `("eval-sets", manifest.eval_sets)` and
  `("lora-a", manifest.a_file)` as experiment inputs. `experiment_artifacts.hash` is in `REFERENCING_TABLES`, so
  GC keeps them. The gap is only in `coordinator.create_job`.
- `base_model`, `train_set` and `heldout_list` are rooted through the `experiments` columns; `genesis_state`
  through `dacp_checkpoints.state_hash`.
- Links are the stronger root. `experiment_artifacts` has no-delete and no-update triggers. A pin row can be
  removed with a plain `index.unpin`. These are verdict inputs: losing the eval set makes the round gate and
  final gate impossible; losing `a_file` breaks `verify_chain` step 3.

**Checks.** Accepted in full; the first draft (permanent `rule:dacp-input` pins) is withdrawn. It started from a
wrong picture of the import path, added a second and weaker rooting mechanism, and proposed an import test that
already passes.

**Exact changes.**
- `src/hera/dacp/coordinator.py::create_job`: inside the existing `dstore._atomic` block, after
  `experiment_store.create(...)`: `experiment_store.link(conn, experiment_id, "input", "eval-sets", eval_sets)`
  and `(..., "lora-a", a_file)`. Same names as `mirror._publish`.
- `run_job`, for jobs created before the fix: at start, inside the run lock and an `_atomic` block, add each of
  the two links only if `experiment_store.links(conn, experiment_id, "input")` lacks it. If an input's index row
  or object is already gone, refuse with a `ValueError` that names the hash, before any round work. Do not
  re-create it.
- `mirror.py`: no change.
- DM1 6.1 "Roots" gains: "Job inputs that are not table columns (`eval_sets`, `a_file`) are experiment `input`
  links (`eval-sets`, `lora-a`), written in the job-creating transaction by both `create_job` and the takeover
  import; gc keeps them through `experiment_artifacts.hash`."
- Tests: `test_job_inputs_survive_gc_past_grace` in `tests/test_dacp_job_create.py` (after `create_job`, a gc
  plan with zero grace lists none of the six manifest inputs); `test_run_refuses_when_an_input_was_collected`;
  `test_run_links_inputs_of_a_pre_fix_job`. The takeover assertion stays as a regression test.

**Must not change.** `REFERENCING_TABLES`; gc; the head pin name and the "sole head pin" check; the append-only
triggers. No schema change.

**Confidence.** High.

---

## 16. T09: the four round-machine questions

**Question.** TRAINING to SCREENING while a slot is DELIVERED; `reload_lease` on RESTART and the deadline;
calibration log kinds; one `release` per dropped LEASED slot.

**Decision.** All were answered in the ledger ("Architect answers", 2026-12-01) and implemented by T09a
(83e6312, ok in review 2). Re-confirmed. No change.

1. The early move TRAINING to SCREENING is intended: TRAINING ends once no slot is OPEN or LEASED. `EVAL1_DONE`
   while a slot is DELIVERED or SCREENED raises `RoundError`.
2. RESTART emits one `reload_lease` per LEASED slot and skips the time-backward check. On a TRAINING round it
   sets `deadline_ms = now + round_deadline_ms`; other states keep their deadline.
3. Calibration (`enforce=False`): PROBE logs `slot_rejected_would, slot_accepted`; GATE logs
   `round_rolled_back_would, round_committed`; SPOT logs `slot_replaced_would` and keeps only the reason. No
   `count_worker_fault`. SCREENING to AGGREGATED and `LEASE_ENDED accepted` log nothing.
4. TICK at the deadline emits one `release` per dropped LEASED slot.
5. An enforced spot mismatch makes the slot ACCEPTED as attempt + 1 with `worker_id = "local"`, the worker added
   to `excluded`, and `count_worker_fault`. Exclusion is per slot.

**Reasoning.** `rounds.py` matches every rule; DM1 lines 635-664 agree. Evidence for RESTART is
`tests/test_dacp_rounds.py` (49 passed on an export) and the coordinator's restart path
(`coordinator.py:613-617`). The T29 simulation does **not** cover the RESTART event: its "restart rule" is the
zero-momentum restart after a rollback, a different thing.

**Checks.** Sound. Taken: the corrected evidence above, and the ledger bullets.

**Exact changes.** None in code. Ledger: T09 row to "done"; mark the four T09 bullets (LEDGER:104-107) answered
("see Architect answers 2026-12-01; T09a 83e6312").

**Must not change.** `rounds.py`.

**Confidence.** High.

---

## 17. The remaining "with questions" rows

**Question.** T08, T11, T12, T18, T17, T16, T13, T03, T10, T05, T19.

**Decision.** All were answered in the ledger (reviews 1 and 2) and fixed in code. Re-confirmed without change.

| Ticket | Contract, as confirmed |
|---|---|
| T08 | `round_gate` uses `round_tol_e6` for `probe` and `canary_tol_e6` for `canary`. Caps are compared exactly with `Fraction`. `norm_e6` is reported on a `receipt` failure. `spot_verdict` fails closed. |
| T11 | Fields renamed (`train_set`, `label_ids`, `tok_count`, `tok_per_s`, `vocab_probe`). `records.register` refuses credential words. The scanner is untouched. `record_public` is never used to dodge a finding. |
| T12 | `layout_for(job, state_layout)`. |
| T18 | `genesis(..., *, at=None)`, `commit(..., delta_hashes=None)`. The first round that fails recompute ends the trusted prefix. The evaluator is asked newest first. The count is the prefix length. T37 (section 10) changes what `commit` and `genesis` write, not their signatures. |
| T17 | Section 6. |
| T16 | A mirror worker refuses serve settings and, since T15, train settings (`train_enabled` requires `jobs` mode). |
| T13 | Section 7. |
| T03 | `n_candidates` is `int_kind(1, 9)` (`records.py:288`). The design wins over the ticket. |
| T10 | The four schema choices are accepted. |
| T05 | `select` refuses negative positions. |
| T19 | Sections 4 and 5. |

**Checks.** Sound. Taken: the T16 line now states the train half; the stale T03 row note is corrected.

**Exact changes.** None in code. Ledger: drop "with a question/questions" from T08, T11, T12, T17, T18; change
the T03 note from "followed the ticket" to "design wins, 1..9".

**Confidence.** High.

---

## 18. Housekeeping notes (not architecture questions)

- **`test_ld_library_path_is_set_only_with_wsl_cuda` on macOS.** Nothing new for the bug loop. The fix exists in
  commit 658089a (it stubs `sandbox._count_user_procs`; assertions unchanged). It is on `origin/main`,
  `origin/loop/20261202`, `claude/happy-maxwell-l62nng` and `origin/integration-1202`. It is missing only from
  `origin/integration`. It arrives through the convergence merge (D-MERGE). Do not write a second fix.
- **T07 hash on macOS.** In practice confirmed: `test_bytes_are_stable` is not skipped and passed in several
  full macOS runs on integration (7fb6a3b, cf6ca8a, the UX-T05 run). Close the note.
- **Live checks.** T15, T14a, T14b (SANDBOX-1 on a real Mac), the live halves of T33 and T34, and T35 wait on
  hardware. They are not architecture questions.

The first draft of this note declined to rule on T31, T33 and T34 "to avoid conflicting answers". The check was
right that this could leave them blocked. They are decided in sections 1 to 3.

---

## 19. Summary table

| Ticket | Now unblocked? | Next step |
|---|---|---|
| T31 | Yes | Build as one ticket: `dacp/yieldmon.py` sibling process, heartbeat, fail-closed `eligible` in `server.py`. No allow-list edit. |
| T33 | Yes (code); live check waits on a Mac | Land the shared layout plumbing (`TrainerBackend.layout`, `--emit-layout`, `validate_layout`, `job create` check), then the MLX `layout`. |
| T34 | Yes (code); live check waits on the WSL2 PC | Torch `layout` (header-only) and the CPU preflight values. Shared plumbing lands once, with whichever of T33/T34 goes first. |
| T35 | Not yet | Needs T31 built and the hardware. The runbook starts the monitor with the worker. |
| T19 | Was not blocked; closed | Nothing. Optional: 190 s test assertion and one ticket sentence. |
| T17 | Was not blocked; closed | Ledger row to "done". |
| T13 | Was not blocked; closed | Ledger note LEDGER:115 marked answered. |
| T23 | Closed (4b60d15 confirmed) | Doc wording in DM1 6.3 and TASKS T23 steps 2 and 3. Reliability limit recorded in CLEANUP-LATER. |
| T26, T27 | Root cause decided; fix is new work | New ticket T37 (no-alias rule, per-job genesis). OPEN BUG DACP-F4 with a strict xfail test first. |
| T37 (new) | Ready to build | As section 10. Rewrite, do not loosen, the mirror worker-origin test. |
| T28 | Closed for M1 | `test_rollback_refuses_a_finished_job`; DM1 6.3 sentence. Fork is an M2 design. |
| T29 | Closed | Add the keyed-draw test, the duplicate-entry and unknown-fault checks in `_Run.__init__`, the timing sentence. |
| T25 | Follow-up decided | Two input links in `create_job`; `run_job` back-fill and refusal; three tests. |
| T09 | Closed | Ledger: row to "done", four bullets marked answered. |
| T08, T11, T12, T18, T16, T03, T10, T05 | Closed | Ledger wording only. |
| T07, T14a, T14b, T15 | Not architecture questions | Hardware or merge: 658089a reaches integration through D-MERGE; live checks wait on devices. |

**Open for Connor (override points, none blocking).**
1. T31: sibling-process monitor instead of an allow-list entry. The in-process alternative needs his recorded
   approval (section 1).
2. T28: rollback of a `stopped` job resumes it (kept as built).
3. T37: aliased jobs created before the fix are not repaired.
