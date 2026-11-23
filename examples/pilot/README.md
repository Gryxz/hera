# Pilot example: a toy task that needs no model and no network

The runbook is `docs/PILOT.md`. This folder is its worked example and the templates for your own tasks.

The toy project is `textkit`, a three-file Python repository that `make_toy_repo.py` builds in a folder of
your choice: `textkit.py` (one finished function, `word_count`), `tests/test_textkit.py` (its own test) and a
`README.md`. The task, id `toy-slugify`, is to add `slugify(text)`.

| File | What it is |
|---|---|
| `make_toy_repo.py` | creates the toy repository with one commit on `main` |
| `SUMMARY.toml`, `SPEC.toml` | the filled-in summary and spec, every field explained in comments |
| `SUMMARY.template.toml`, `SPEC.template.toml` | the same, blank |
| `test_slugify_visible.py`, `test_word_count_unchanged.py` | visible checks (native pytest) |
| `slugify_hidden.contract.toml` | hidden checks, written as contract checks |
| `candidates/correct/textkit.py` | a right answer; `hera verify` says PASS |
| `candidates/overfit/textkit.py` | a plausible wrong answer; `hera verify` says OVERFIT |
| `offline_check.sh` | runs the whole offline rehearsal in a scratch HERA home |
| `GOLD_TASK_GUIDE.md` | how to choose the eight gold tasks |

Rehearsal (needs only the hera venv, Python and git): `. .venv/bin/activate && bash examples/pilot/offline_check.sh`.
On a machine with no sandbox, such as a root container, add `UNSANDBOXED=1` in front; never do that for the
real pilot. The summary hash and the check-set hash it prints are always the same
(`3d20c0429aa4...` and `2298aaed14c5...`); commit hashes differ per run.

The rehearsal needs no model, so it never calls `hera run`. To see the two pilot arms (`--arm bare`: one attempt;
`--arm hera`: the whole ladder) work without a key, `docs/PILOT.md` Step 17 shows `hera run` on the toy task
against a scripted stand-in model, once per arm, each under its own task id.
