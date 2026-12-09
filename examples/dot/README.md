# Run a HERA workflow with Dot

See the [Alex handover](HANDOVER-ALEX.md) for the first real model task.

Start with the sandboxed coding workflow below. It exercises HERA’s normal CLI from requirements approval and
frozen checks through a model-shaped implementation, a verifier verdict, task status, and a report. The rehearsal
uses an invented repository and a scripted loopback provider. It accepts the correct implementation and rejects
the incorrect one.

## Run the rehearsal

From a HERA checkout with `.[dev]` installed in `.venv`, run:

```sh
bash examples/dot/rehearse.sh
```

Exit 0 and **2 passed** are the acceptance evidence. The script checks for Seatbelt or Bubblewrap first.
The two cases prove that HERA refuses to freeze a specification before summary approval, runs one implementation
attempt against the frozen check set, and records a sandboxed verdict in the report. Test approvals belong to the
invented fixture. The scripted provider proves the plumbing. A separate live run is needed to measure model quality.

## Turn a request into a runnable task

1. Pin the repository, base commit, task ID, required inputs, allowed changes, and observable success conditions.
   Pick a task with one small diff that fits a single model attempt. Write the draft summary and check plan using
   the [pilot templates](../pilot/README.md). A person supplies or independently authors the hidden checks.
2. Ask the task owner to approve the exact summary and outbound policy. Record the approved summary hash.
   The owner performs the approval. Wait at this step until HERA records it.
3. Freeze the checks against that summary and the pinned checkout. Record the check-set hash and any weak or
   in-process-only checks. A missing approval, unsafe sandbox configuration, or refused check set stops the task.
4. Run one HERA attempt with the approved provider configuration and `--arm bare`. Work in a dedicated checkout
   and approved HERA home. Keep the existing privacy policy, budget, scanner, and sandbox settings in force.
5. Collect `hera task status TASK` and `hera report --json`. Report the task ID, base and candidate refs,
   approved hashes, terminal status, test evidence, and who needs to act. Send a passing candidate to the owner
   for diff review and judgment.

The exact CLI sequence, once the owner has supplied the approval and the operator has configured HERA, is:

```sh
hera checks freeze --task TASK --repo APPROVED_CHECKOUT --spec SPEC.toml --summary APPROVED_SUMMARY_HASH
hera run --task TASK --checkset FROZEN_CHECKSET_HASH --arm bare --objective "APPROVED_OBJECTIVE"
hera task status TASK
hera report --json
```

Use the existing [local setup](../../START-HERE.md) for a real provider. An owner must supply a verified, authorized
endpoint before Dot sends any real model work. Missing provider configuration, budget exhaustion, or a privacy
refusal is a stopping condition. Preserve the recorded outcome for the owner’s review.

## Acceptance record for a workflow Dot proposes

Include the entry command, input and approval prerequisites, expected verdict or artifact, observed result and
evidence location, and any external dependency still to verify. Run the smallest sandboxed rehearsal that can
disprove the claim. Use the status `verified` for the path actually exercised, `blocked` when an input or approval
is missing, or `failed` when the observed result differs from the acceptance case.
