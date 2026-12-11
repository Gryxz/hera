# DACP live-device preparation

The first live job requires an approved device and a working sandbox. Complete the Mac SANDBOX-1 check before treating the live DACP gate as met. Use the [live-device runbook](CODEX-LIVE-DEVICE-LOOP.md) for device setup and [record each result](LIVE-DEVICE-LEDGER.md) with the checkout, OS and sandbox. Dot approval belongs to its separate handover.

## Equipment and readiness

1. Record the commit on the coordinator and worker. Use the supported MLX or CUDA extra on the matching device. Record the installed versions with the preflight result.
2. Use an owner-approved public base and dataset. Import the model locally on each participating device and confirm the model tree hash. Start the training worker and its yield monitor under the same account.
3. Confirm that pairing and sandboxed preflight pass for each worker. Record timings and the idle baseline before selecting the device for the first run.

## Check a calibration manifest offline

Run this against a created job before the live-device session.

```sh
.venv/bin/python scripts/dacp_live.py calibrate JOB --check-only
```

The command checks the stored manifest belongs to the job, has `enforce = false`, and allows at least ten rounds. It prints the verified manifest hash for the live log. It reads the state store without starting a round or contacting a worker. A passing result confirms the manifest is ready for the live calibration step.

## Qualification report

The report reads existing HERA job records. Use the environment that owns the job's state store.

```sh
.venv/bin/python scripts/dacp_live.py report JOB
.venv/bin/python scripts/dacp_live.py report JOB --evidence EVIDENCE.json
```

The report prints M2–M10 and the scanner share. M2 comes from the recorded final gate. M7 and M8 use the coordinator's wire and timing measurements. Missing evidence is shown as `NOT RUN`. A measured failure gives exit 1, an incomplete report with no measured failure gives exit 3, and a complete passing report gives exit 0. Invalid or unreadable records give exit 2.

Optional evidence is a local JSON object bound to the exact job and checkpoint printed by the report. Omit any field that lacks evidence. The additional fields are operator observations. Each key must appear only once. The report rejects malformed final gate records and requires each recorded timing to be a nonnegative integer in milliseconds.

| Field | Accepted value and meaning |
|---|---|
| `job`, `head` | Exact job ID and checkpoint hash |
| `single_machine_gap_pp` | Single-machine accuracy minus DACP accuracy in percentage points. Compare the same held-out set and total training steps. |
| `wire_budget_per_step` | Positive design estimate in bytes per accepted step. Derive it from state, delta, shard and tree-record sizes divided by H. M7 allows at most twice the estimate. |
| `churn_passed` | Boolean. All M4 lease expiry, round completion and worker recovery criteria passed. |
| `delivery_checks_passed` | Boolean. The recorded M5 validation checks meet the rejection and honest-slot criteria. |
| `rollback_hash_matches` | Boolean. M6 restored the exact recorded state hash. |
| `takeover_passed` | Boolean. The M9 chain match, continued rounds and held-out accuracy criteria all passed. |
| `privacy_passed` | Boolean. The M10 transmission audit and non-public input refusal both passed. |

Use the [DACP acceptance criteria](DACP-MILESTONE-1.md#8-measurements-and-acceptance-criteria) for measurement definitions. Collect calibration measurements and have the operator review tolerances before creating an enforced job. Record the single-machine baseline against the same step count before comparing quality. Live calibration and backend execution remain pending.
