# DACP: local multi-machine adapter training

DACP lets one member coordinate a LoRA training job across that member's registered HERA workers. Workers send
their updates to their coordinator through the existing DHCA protocol. The coordinator checks each update,
evaluates candidates locally, aggregates acceptable updates, and saves a linked checkpoint. A mirror is an ordinary
worker in mirror mode: it stores another member's public checkpoints and runs no job.

Each member controls a separate coordinator, keys, workers, policy, and job. A mirror does not make coordinators
share authority. If a coordinator is unavailable, its owner can import a mirrored chain into their own coordinator;
the importer checks the chain and evaluates it locally before adopting it.

## Current command-line workflow

Commands below are implemented by `hera dacp`. Human declarations use `--by human:NAME`. Model trees and datasets
are stored as public, content-addressed artifacts; job creation refuses inputs without public labels. Install the
base model separately on every participant and verify that the installed tree hash matches the imported model hash.
The coordinator sends workers the model hash and training inputs, not the base-model bytes.

Import a model tree and existing token or held-out artifacts:

```text
hera dacp model import MODEL_DIR --by human:NAME
hera dacp data import TRAIN.tok --kind train --by human:NAME
hera dacp data import EVAL.tok --kind eval --by human:NAME
hera dacp data heldout HELDOUT.json --by human:NAME
```

`data build` prepares those three dataset artifacts from invented or otherwise public source data. The source and
regression files are JSON Lines with one `{"id": int, "text": str, "label": str}` object per line. The labels file
has 2–64 class names, one per line; the template must contain `{text}` exactly once. The tokenizer runs in the local
sandbox, and raw rendered text exists only in its temporary input tree.

```text
hera dacp data build --source DATA.jsonl --template TEMPLATE.txt --labels LABELS.txt \
  --model MODEL_HASH --backend fake --heldout-n N --probe-n P --canary-n C \
  --regress-source OTHER.jsonl --regress-n R --seed HEX --by human:NAME
```

The command prints one JSON object with these keys: `train_set`, `eval_sets`, `heldout_list` (artifact hashes), and
`label_ids` (the tokenizer's first token ID for each label, in label-file order). It refuses duplicate first-token
IDs. Splits are deterministic for the supplied seed. Canary labels are deliberately shifted by one class; regress
examples use label index zero. Held-out IDs are saved separately so workers do not receive the held-out list.

Create a job with a TOML file containing `[inputs]`, `[job]`, and `[params]` tables, plus a JSON layout file. The
inputs table supplies `base_model`, `train_set`, `eval_sets`, and `heldout_list` hashes. The job table supplies
`coordinator_id`, `target`, `code_commit`, registered `participants`, and optional registered `mirrors`. The params
table supplies every non-derived `JobManifest` field, including `created_ms`, `rank`, `targets`, optimizer settings,
round limits and gates. The layout is a list of `[name, out, in]`; HERA derives B tensors of shape `[out, rank]` and
A tensors of shape `[rank, in]`.

```text
hera dacp preflight --emit-layout LAYOUT.json --config JOB.toml
hera dacp job create --config JOB.toml --layout LAYOUT.json --by human:NAME
hera dacp preflight --job JOB_ID --worker WORKER_ID
hera dacp run JOB_ID [--rounds N]
hera dacp status [JOB_ID] [--json]
hera dacp rollback JOB_ID --to-round K --by human:NAME
hera dacp workers JOB_ID --add WORKER_ID
hera dacp workers JOB_ID --remove WORKER_ID
hera dacp mirrors JOB_ID --add WORKER_ID
hera dacp mirrors JOB_ID --remove WORKER_ID
hera dacp export-adapter JOB_ID --out ADAPTER.hdt
hera dacp import --mirror-store MIRROR_STORE [--job MANIFEST_HASH] --by human:NAME
```

Layout preflight reads the public model tree locally in a CPU-only sandbox. The layout must match the exact
layer range and targets in the job config. Worker preflight reports device measurements for an existing job.

`status --json` prints a JSON object. For one job it includes `job`, `head`, `rounds`, `slots`, and metric values at
the top level, including `steps_total`, `wire_bytes_total`, `bytes_per_step`, timing totals, and verification/scan
shares. With no job ID it prints `{"jobs": [...]}`. Exit status is 0 for success, 2 for command-line usage errors,
and 3 for a refused or failed operation.

Mirror import uses `[dacp]` settings in `hera.toml` for the importing `coordinator_id`, `participants`, `mirrors`,
`target`, `code_commit`, and local evaluation `backend`. The importing coordinator ID must differ from the source
coordinator. The command selects the latest announcement for the chosen manifest hash, verifies and recomputes the
chain locally, evaluates it with the local sandbox, and records a Handover. It does not contact the source member or
its workers.

## What the artifacts and checks mean

The typed DACP records in `src/hera/dacp/records.py` are `dacp/job`, `dacp/round`, `dacp/receipt`, `dacp/preflight`,
`dacp/eval`, `dacp/eval-report`, `dacp/checkpoint`, `dacp/head`, and `dacp/handover`. They are canonical,
size-capped artifacts carried over DHCA; DACP adds no network listener or wire message kind. `HTK1` stores tokenized
examples and `HDT1` stores tensors. Checkpoints name their predecessor and retain the aggregate state, optimizer
state, round evidence, and evaluation report. The experiment ledger records job lifecycle events and measurements.

The coordinator applies several deterministic checks:

1. It requires public labels for job inputs and validates formats, sizes, worker registration, and held-out counts.
   Outbound objects pass the existing scanner and gateway rules.
2. A worker update must match the round's expected tensor names and shapes, finite-value and value/norm limits, and
   a receipt bound to the job, round specification, state, slot, and lease. Step counts must meet the job limits.
3. The coordinator evaluates each candidate on its local probe and canary sets. Sampled spot checks compare a
   worker update with local recomputation. The coordinator aggregates accepted deltas and applies probe, canary,
   regression, and drift gates before committing a checkpoint.
4. The final gate compares the candidate and base model on the held-out IDs. On takeover, the importing coordinator
   verifies the predecessor chain and recomputes checkpoint updates before adopting a prefix.

These checks are implemented in `src/hera/dacp/verify.py`, `aggregate.py`, `gate.py`, `checkpoints.py`, and
`mirror.py`; the coordinator and sandbox evaluation are in `coordinator.py` and `localrun.py`. Related tests include
`tests/test_dacp_cli.py`, `tests/test_dacp_data.py`, `tests/test_dacp_round_dispatch.py`,
`tests/test_dacp_round_commit.py`, `tests/test_dacp_mirror.py`, `tests/test_dacp_records.py`,
`tests/test_dacp_labels.py`, `tests/test_dacp_checkpoints.py`, and `tests/test_network_isolation.py`.

## What remains unverified or unavailable

The fake backend is the CI-tested path. MLX requires the `dacp-mlx` extra and a supported Apple device.
The `dacp-cuda` extra supplies PyTorch, whose float32 CPU reference path was checked on Linux with a locally
generated model. No live
Mac/Seatbelt/Metal or Windows/WSL2/bwrap/CUDA training check has been run. Cross-device numerical agreement,
throughput, memory use, and training quality are not measured by the fake backend.

Training workers need a sibling monitor running as the same user. Start the worker to initialize its
control directory with owner-only write access, then run `python -m hera.dacp.yieldmon --control-dir DIR` with the same
configured `control_dir`. Supervise both processes with launchd or systemd. Train offers return `busy` when
the heartbeat is missing or stale, or a yield or throttle flag is present. Publishing a new control
state briefly withdraws the heartbeat. Restarting the worker preserves the monitor’s control flags.

T35's real-device calibration and tolerance setting are also still open. Until those items are resolved and the live
checks run, treat hardware use and cross-backend results as unverified. See `docs/dev-notes/CODEX-HANDOVER.md`,
`docs/dev-notes/DACP-LEDGER.md`, and `docs/dev-notes/LIVE-DEVICE-LEDGER.md` for current status.
