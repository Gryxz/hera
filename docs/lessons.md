# Lessons (stage A harness learning)

Format borrowed from ChiefGyk3D/scrum-around-and-find-out's `docs/lessons.md` (Apache-2.0): what
happened, evidence, rule now, test. Code: `src/hera/lessons.py` (store only; the CLI is a later unit).

## Fields (strict; unknown fields are refused)

| Field | Rule |
|---|---|
| `title` | non-empty, at most 120 characters |
| `what_happened` | non-empty text |
| `evidence` | at least one id; every id must exist in `receipts` or `attempts` of the store |
| `rule_now` | the rule to apply from now on |
| `test` | how the rule is checked |
| `created_by` | `human:<name>` or `rule:<id>` |
| `supersedes` | optional: identifier of an earlier lesson this one replaces |

## Storage

A lesson is canonical JSON (sorted keys, evidence sorted and de-duplicated) stored as an artifact:
kind `config`, origin `local:lesson`, label left unset so the index makes it sensitive. The
identifier is the artifact hash, so the same content gives the same identifier and adding it again
changes nothing. Each lesson is pinned (`lesson`) so gc keeps it. No schema change.

Listing is a query over the artifacts index filtered by origin `local:lesson`, sorted by
identifier. There is no manifest artifact to keep in step.

Lessons are never edited. A newer lesson that sets `supersedes` replaces an older one (it must cite
its own evidence); the older one stays listed, and `list_lessons(include_superseded=False)` hides it.
An already superseded lesson cannot be superseded a second time.

## Authority

None. Lessons are data for later stage-A units (measured routing, prompt additions), which still
go through the experiment ledger (`docs/EXPERIMENTS.md`). Nothing in `oracle/`, `privacy/` or
`experiments/promotion.py` may import `hera.lessons`; a test enforces it.

## Example (invented)

```json
{
  "title": "Retry the flaky install step once before blaming the patch",
  "what_happened": "Attempt a-demo-1 failed on a network timeout in the install step, not on the change.",
  "evidence": ["a-demo-1", "r-demo-1"],
  "rule_now": "Rerun a failed install step once before the ladder counts the attempt as failed.",
  "test": "A scripted install that times out once then succeeds ends PASSED.",
  "created_by": "human:alex"
}
```
