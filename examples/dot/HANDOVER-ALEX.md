# Dot and HERA handover for Alex

Start from `codex/dot-workflows`. It is based on the convergence work in
[PR #20](https://github.com/Gryxz/hera/pull/20). The [Dot runbook](README.md) explains the workflow and the
owner approvals it requires.

## What has been verified

`bash examples/dot/rehearse.sh` passed both cases under the macOS sandbox. HERA refused to freeze checks before
summary approval, accepted a correct implementation from a scripted loopback provider, and rejected an incorrect
one. The broader targeted run passed 87 tests. The scripted provider verifies the workflow plumbing.

## First real model task

Use the separately shared task bundle for `dot-dacp-sim-cli`. On `9caee6a`, two checks reproduce the CLI
refusal of valid DACP simulation scenarios, and the scheduler JSON regression check passes. The task allows
a change in `src/hera/cli.py` only and keeps the output explicitly labeled as simulated. Keep the hidden check
in the verifier's inputs and outside the model's checkout.

1. Import the bundle's `SUMMARY.toml` into an isolated HERA home. Have the owner review and approve that
   exact summary in HERA with `--may-leave-machine no`.
2. Configure a local model endpoint that the owner has authorized for the run. Use the local setup in
   [START-HERE.md](../../START-HERE.md) and the hardware boundaries in the
   [live-device loop](../../docs/dev-notes/CODEX-LIVE-DEVICE-LOOP.md).
3. Freeze the supplied `SPEC.toml` against the approved summary. Run `hera run --arm bare` with the frozen
   check-set hash and the approved objective. Use Seatbelt or Bubblewrap.
4. Inspect the model-generated diff and confirm that it stays within scope. Record the base and candidate refs,
   frozen check-set hash, and the verifier verdict. A real model-generated patch plus a sandboxed HERA PASS
   is the acceptance condition.

The live attempt is pending. No model-generated candidate is recorded for this task.
