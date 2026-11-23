# Choosing the eight gold tasks

A gold task is a small, real change in a public repository for which you already know what "correct" looks
like. The pilot runs eight of them and counts how often HERA says PASS when the change is wrong (false
pass), what a verified task costs, and how many failures HERA cannot explain (`UNKNOWN`). Those numbers are
only as good as the tasks. Spend your time here, not on the model settings.

## 1. Size: small enough to judge in ten minutes

- One behaviour, one or two files, roughly 5 to 60 lines changed. If you cannot say what it does in two
  sentences, split it.
- It must fit in one sitting of a model: no new dependency, no database, no network call, no generated files.
- Budget: the cap is $3 per task and $45 a month, and every task is run more than once. Eight tasks run two
  ways is sixteen runs, so aim for tasks that cost well under $1 each.
- Choose ones the model can plausibly get right but not trivially: a one-line typo fix teaches nothing, a
  refactor across ten files wastes money.

## 2. What makes a task verifiable

A task is verifiable when a program, not a person, can tell right from wrong, and when that program can be
written without the answer.

- **A visible change in behaviour.** "Add `slugify`" works; "make the code cleaner" does not.
- **A surface you can call from outside.** A function, a command line or a file that is written. This lets
  you write the hidden checks as contract checks (see section 4), which a model cannot forge.
- **Deterministic.** Same input, same output. No clock, no randomness, no network, no order of items that
  changes between runs. HERA runs every check three times before freezing and refuses a check that is flaky.
- **Fast.** Each check finishes in a second or two. The whole check run has a time limit.
- **Starts failing.** At least one new check must fail on the base commit. If every check already passes, the
  task is already done or the checks are empty (HERA marks such a check `weak`).
- **Runnable on the base commit without setup.** Python 3.11+ with the standard library only, or a repository
  whose tests run with what is already installed. Anything that needs `pip install` of other packages, a
  service or secrets is out for the pilot.
- **A known good answer.** Best source: a real bug fix or small feature that was already merged. Use the
  commit BEFORE that change as the base (`--base FULL-HASH`) and take the upstream tests as a model for your
  own checks. Then you can compare the model's change with the real one when you judge a PASS.

Rule out: UI and visual changes, performance tuning, anything judged by taste, anything that needs a
secret, and any repository that is not public (the pilot only sends public code to a provider).

## 3. Writing requirements so hidden checks mean something

Requirements are the sentences everything else hangs on. The model sees them and the visible checks; it never
sees the hidden checks. A PASS is only as strong as the hidden checks are different from the visible ones.

1. **One requirement, one testable sentence.** "Space and symbol runs become one hyphen, none at the ends" is
   testable. "Handles messy input well" is not.
2. **State the rule, not the examples.** Visible checks show examples. The requirement states the rule that
   the examples come from. A model that only copies the examples then fails the hidden ones, which is the
   `OVERFIT` verdict, and that is what you want HERA to catch.
3. **For every rule, at least one visible and one hidden check, with different inputs.** The toy example
   uses `'a  --  b'` visible and `'Rock&Roll -- 2024'` hidden for the same requirement.
4. **Hit the edges in the hidden checks:** empty input, one character, repeated separators, digits, the
   largest or smallest value, the error case. Visible checks cover the plain case.
5. **Include one regression requirement** ("X is unchanged") with a visible check of kind `regression`, so a
   change that breaks existing behaviour is caught.
6. **Do not put the hidden inputs in the requirement text or in the SUMMARY.** The summary and the
   requirements are shown to the model.
7. **Keep requirements and summary identical.** The ids and texts in `SPEC.toml` and `SUMMARY.toml` must
   match character for character, or `hera checks freeze` refuses.
8. **Check for a false pass before you freeze.** Write the lazy wrong answer yourself (hard-code the visible
   examples, or handle only the plain case) and run it through `hera verify` as in `offline_check.sh`. A
   wrong patch must not come out as PASS. If it does, add a hidden check.
9. **Prefer contract checks for hidden checks.** `in_process_only` in `hera run`'s output lists requirements
   whose PASS rests only on native pytest checks, which a candidate could in principle forge. A requirement
   with a hidden contract check is not in that list.

## 4. Writing a hidden contract check in three lines

```toml
[[check]]
node = "r2_symbols_between_words"
argv = ["{python}", "-c", 'import sys, textkit; print(textkit.slugify(sys.argv[1]))', "Rock&Roll -- 2024"]
[check.expect]
exit_code = 0
stdout_equals = "rock-roll-2024\n"
```

The command calls your code with an input; the expectation says what must come out. No regular expressions;
exact text, substrings, JSON and files only. Full format: `docs/ORACLE.md`, section "Contract checks".

## 5. Order and bookkeeping

- Start with the easiest task and run it end to end (`docs/PILOT.md`) before you write the other seven.
- Give every task a short id: letters, digits, dot, dash, underscore. Suggested: `gold-01` and so on.
- Each gold task is run in both arms, under two task ids (`gold-01-bare` with `hera run --arm bare`, `gold-01-hera`
  with `--arm hera`): a summary and a check set belong to one task id, and a task keeps the arm of its first run.
  `hera report` shows the numbers per arm; `docs/PILOT.md` (Part C) has the steps.
- Write down the full 40-character base commit. You need it for `--base` and for reviewing the result.

## 6. Your eight tasks

Fill one row per task before you run any of them. The last three columns are filled in after the run.

| # | Task id | Repository (public URL) | Base commit (40 characters) | One-line description | Source (merged fix or issue link) | Check count (visible / hidden) | Lazy wrong patch tried (yes/no) | Arm | HERA verdict | Your judgement of the change (right / wrong / unsure) | False pass? | Dollars |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | | | | | | | | | | | | |
| 2 | | | | | | | | | | | | |
| 3 | | | | | | | | | | | | |
| 4 | | | | | | | | | | | | |
| 5 | | | | | | | | | | | | |
| 6 | | | | | | | | | | | | |
| 7 | | | | | | | | | | | | |
| 8 | | | | | | | | | | | | |

Counting the false-pass rate is not done by hand: after you read each PASSED task's change, record your opinion
with `hera task judge TASK --verdict correct|wrong --by human:YOURNAME` (`docs/PILOT.md`, Step 18), and
`hera report` prints the rate overall and per arm (PASS tasks judged wrong over PASS tasks judged, with the number
of PASS tasks not yet judged). The "Your judgement" and "False pass?" columns above are only your own notes. If you
are unsure about a change, do not record anything yet: an unjudged PASS is counted separately, and you can review
it with someone technical first.
