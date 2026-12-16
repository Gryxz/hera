# HERA: later (not now)

## Rust? No.
HERA's time goes to model inference, sandboxed test runs, git and SQLite. Python is not the bottleneck,
so Rust would add a build toolchain and a second language for almost no speed. Revisit only if profiling a
real run shows one of these as a hot spot:
- the privacy scanners (regex plus Unicode normalisation on every outgoing payload);
- translog.verify, which rehashes the whole chain on every `hera status` (fix: checkpoint the verified head
  instead of rewriting it in Rust);
- the sandbox escapee sweep (one pass over every pid per run).

## Cleanup worth doing
- Test layout: fold tests/test_session{a,b,c}_*.py, test_final_review_*.py, test_cheap_*.py and
  test_sweep_*.py into the module test files they belong to (named after the code, not the session).
- cli.py (~2800 lines): split into a cli/ package (run, checks, pair, status, setup).
- doctor.py (~1000 lines): one module per check group.
- One shared "case-insensitive same path" helper (workspace, checkstore and toolpacks each have their own).
- One shared force-remove helper for sandbox.py (_remove_private), worker/runtime.py (_open_up) and
  workspace.py (_rm_tree). oracle/contract_runner.py _force_rm's own repair loop is redundant since
  WORKSPACE-2: _rm_tree opens locked folders itself.
- Remove dead flags and comments that cite "bug NN" numbers that only make sense with the local change log.
- Run ruff and vulture once, and fix what they find.
- doctor: check the alias in the rc file of the shell in use (not any of .zshrc, .bash_profile, .bashrc).
- `doctor.check_gateway` finds the test-seams hint by substring; a `test_build` key in `native.describe()` would be sturdier.
  Today it looks for `native.TEST_SEAMS` in the reason text (RUST-SESSION-HANDOVER.md, builders' questions, R7).

## Known limits (fix before they matter)
- DACP faults and the reliability estimator (T23; DACP-ARCHITECT-ANSWERS-2026-12-02.md section 9). The FAULT the
  round driver records for a DACP content fault is an audit record. Because its epoch already has an accepted
  transport result, `reliability.outcomes_from_records` drops it, so DACP content faults (spot-check mismatches
  included) do not lower the worker's `c_i`. Known M1 limit: nothing reads `estimates` or `load_reliability` in
  production. Before a consumer is wired for workers that run DACP jobs, add a separate post-acceptance correctness
  record, without loosening the epoch rule (`dhca/reliability.py` stays unchanged).
- T37 salt budget (review of C21, 2026-12-08): an all-zero evaluation candidate (the DACP-F4 shape, delta = -state)
  is written with `fresh=True` and parents that differ each round, so each one takes the next free salt of the
  layout's shared zero file. These candidates are unrooted and only `gc` frees them. Once the 4096 salts are used,
  both `create_job` on that layout and the candidate put in `finish_round` fail closed with "no clean salt", and each
  fresh put scans every used salt. It fails closed, so nothing becomes unsafe. Possible follow-up: a separate salt
  range for candidates, or exclude unrooted `scan=False` candidates.
