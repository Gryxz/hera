# Pilot candidates: 12 gold tasks (pick 8)

**Read this first.**

- **No hidden checks are written here.** A person writes them (`examples/pilot/GOLD_TASK_GUIDE.md`, section 3). The
  requirements below are drafts for you to read and approve; they are not tests.
- **Checked:** each repository exists, is public, is not archived (as of 2026-11-23, by reading its GitHub page) and
  shows the licence listed. I could not open the code or the issue list, so **no base commit and no upstream fix is
  named**. Each task is a size and an area, not a confirmed bug.
- **Your job per task (about 20 minutes):** open the repository, find a small merged fix or feature in the named area
  (look in closed pull requests for 5 to 60 changed lines, one or two files, tests already included). Use the commit
  BEFORE it as the base (full 40 characters). Then change the requirement wording below so it matches that real change.
  If you cannot find one in 20 minutes, drop the candidate; there are 12 so you can drop four.
- Pick tasks whose upstream tests need only Python and pytest (no network, no extra installs). Check that on the base.
- A 9B local model should manage tasks of this size; if a change is bigger than about 60 lines, choose another.
- Task ids: use `gold-NN-bare` and `gold-NN-hera` for the two arms (see the guide, section 5).
- Each SUMMARY text below follows `examples/pilot/SUMMARY.template.toml`. Requirement ids and texts must be copied
  into `SPEC.toml` exactly. Every text is one line of at most 200 characters.

| # | Repository | Licence | Source folder | Tests |
|---|---|---|---|---|
| 1 | python-slugify | MIT | `slugify/` | `tests/` |
| 2 | python-semver | BSD-3-Clause | `src/semver/` | `tests/` |
| 3 | parse | MIT | `parse/` | `tests/` |
| 4 | toolz | BSD-3-Clause | `toolz/` | `toolz/tests/ (confirm on base commit)` |
| 5 | cachetools | MIT | `src/cachetools/` | `tests/` |
| 6 | humanize | MIT | `src/humanize/` | `tests/` |
| 7 | pathvalidate | MIT | `pathvalidate/` | `test/` |
| 8 | boltons | BSD-3-Clause (confirm on base commit; the page said BSD) | `boltons/` | `tests/` |
| 9 | more-itertools | MIT | `more_itertools/` | `tests/` |
| 10 | tomli-w | MIT | `src/tomli_w/` | `tests/` |
| 11 | tabulate | MIT | `tabulate/` | `test/` |
| 12 | python-dotenv | BSD-3-Clause | `src/dotenv/` | `tests/` |

## 1. python-slugify  (gold-01)

- Repository: https://github.com/un33k/python-slugify
- Licence: MIT
- Objective: Make slugify's length limit cut at a whole word and never leave a trailing separator.
- Requirements a person can check (draft):
  - With max_length set and word_boundary on, the slug is cut only between words
  - The slug never starts or ends with the separator, whatever max_length is
  - A max_length of 0 or less means no limit
  - Output for text shorter than max_length is unchanged
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-01-hera"
outcomes = ["A short text becomes a slug no longer than the limit, cut cleanly between words"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "With max_length set and word_boundary on, the slug is cut only between words"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "The slug never starts or ends with the separator, whatever max_length is"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A max_length of 0 or less means no limit"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Output for text shorter than max_length is unchanged"
confidence = "high"
outcome = 1
```

## 2. python-semver  (gold-02)

- Repository: https://github.com/python-semver/python-semver
- Licence: BSD-3-Clause
- Objective: Version parsing refuses a numeric part with a leading zero and says which part is wrong.
- Requirements a person can check (draft):
  - Version.parse('01.2.3') raises ValueError that names the major part
  - Version.parse('1.2.3') and '0.0.0' still parse
  - A prerelease part with a leading zero in a numeric identifier is refused
  - Version.parse of a valid string gives the same fields as before
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-02-hera"
outcomes = ["Badly numbered versions are refused with a clear message; good ones still parse"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "Version.parse('01.2.3') raises ValueError that names the major part"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "Version.parse('1.2.3') and '0.0.0' still parse"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A prerelease part with a leading zero in a numeric identifier is refused"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Version.parse of a valid string gives the same fields as before"
confidence = "high"
outcome = 1
```

## 3. parse  (gold-03)

- Repository: https://github.com/r1chardj0n3s/parse
- Licence: MIT
- Objective: A '{:d}' field accepts a leading minus or plus sign and returns the right integer.
- Requirements a person can check (draft):
  - parse('{:d}', '-12') returns the integer -12
  - parse('{:d}', '+7') returns the integer 7
  - parse('{:d}', 'abc') returns None
  - Existing results for unsigned numbers are unchanged
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-03-hera"
outcomes = ["Signed whole numbers are read correctly from text"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "parse('{:d}', '-12') returns the integer -12"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "parse('{:d}', '+7') returns the integer 7"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "parse('{:d}', 'abc') returns None"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Existing results for unsigned numbers are unchanged"
confidence = "high"
outcome = 1
```

## 4. toolz  (gold-04)

- Repository: https://github.com/pytoolz/toolz
- Licence: BSD-3-Clause
- Objective: A small helper in itertoolz or dicttoolz gets one missing edge case fixed (empty input, one item, or a default value).
- Requirements a person can check (draft):
  - The function returns the documented value for an empty input
  - The function returns the documented value for a single item
  - The function does not change its input
  - Results for ordinary inputs are unchanged
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-04-hera"
outcomes = ["A helper behaves sensibly for empty and one-item input"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "The function returns the documented value for an empty input"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "The function returns the documented value for a single item"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "The function does not change its input"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Results for ordinary inputs are unchanged"
confidence = "high"
outcome = 1
```

## 5. cachetools  (gold-05)

- Repository: https://github.com/tkem/cachetools
- Licence: MIT
- Objective: A cache class handles a size of zero or an item bigger than the cache without raising or growing.
- Requirements a person can check (draft):
  - Storing an item larger than maxsize raises ValueError and stores nothing, as documented
  - A cache with maxsize 1 keeps only the newest item
  - currsize never goes above maxsize after any sequence of sets
  - Reading an existing key still works as before
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-05-hera"
outcomes = ["Caches never hold more than their size limit"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "Storing an item larger than maxsize raises ValueError and stores nothing, as documented"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "A cache with maxsize 1 keeps only the newest item"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "currsize never goes above maxsize after any sequence of sets"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Reading an existing key still works as before"
confidence = "high"
outcome = 1
```

## 6. humanize  (gold-06)

- Repository: https://github.com/jmoiron/humanize (moved to https://github.com/python-humanize/humanize; use the second)
- Licence: MIT
- Objective: naturalsize or intcomma gives the right text for a boundary value (zero, one unit step, a negative number).
- Requirements a person can check (draft):
  - naturalsize(0) returns '0 Bytes'
  - A negative size keeps its minus sign and the right unit
  - A value exactly on a unit step (1000 or 1024 bytes) picks the next unit
  - Results for ordinary sizes are unchanged
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-06-hera"
outcomes = ["File sizes and numbers read correctly at the edges"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "naturalsize(0) returns '0 Bytes'"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "A negative size keeps its minus sign and the right unit"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A value exactly on a unit step (1000 or 1024 bytes) picks the next unit"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Results for ordinary sizes are unchanged"
confidence = "high"
outcome = 1
```

## 7. pathvalidate  (gold-07)

- Repository: https://github.com/thombashi/pathvalidate
- Licence: MIT
- Objective: sanitize_filename handles one more bad case (a reserved name, a trailing dot or a too-long name) for a chosen platform.
- Requirements a person can check (draft):
  - A reserved name for the chosen platform is changed so it is no longer reserved
  - A name with a trailing dot or space is cleaned for the chosen platform
  - A name already valid is returned unchanged
  - The result never exceeds the platform name limit
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-07-hera"
outcomes = ["Unsafe file names are turned into safe ones; safe names are left alone"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "A reserved name for the chosen platform is changed so it is no longer reserved"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "A name with a trailing dot or space is cleaned for the chosen platform"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A name already valid is returned unchanged"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "The result never exceeds the platform name limit"
confidence = "high"
outcome = 1
```

## 8. boltons  (gold-08)

- Repository: https://github.com/mahmoud/boltons
- Licence: BSD-3-Clause (confirm on base commit; the page said BSD)
- Objective: One helper in strutils, iterutils or dictutils gets a documented edge case fixed.
- Requirements a person can check (draft):
  - The helper returns the documented value for empty input
  - The helper handles one item the way its doc says
  - Invalid input raises the exception its doc names
  - Ordinary inputs give the same result as before
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-08-hera"
outcomes = ["A utility behaves as its own documentation says at the edges"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "The helper returns the documented value for empty input"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "The helper handles one item the way its doc says"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "Invalid input raises the exception its doc names"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Ordinary inputs give the same result as before"
confidence = "high"
outcome = 1
```

## 9. more-itertools  (gold-09)

- Repository: https://github.com/more-itertools/more-itertools
- Licence: MIT
- Objective: One function gets a missing edge case fixed: empty input, a size of zero, or a one-item input.
- Requirements a person can check (draft):
  - The function returns the documented result for empty input
  - A size or count of 0 raises the error its doc names, or returns nothing as documented
  - A one-item input is handled as the doc says
  - Ordinary inputs give the same result as before
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-09-hera"
outcomes = ["An iterable helper behaves correctly at the edges"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "The function returns the documented result for empty input"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "A size or count of 0 raises the error its doc names, or returns nothing as documented"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A one-item input is handled as the doc says"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Ordinary inputs give the same result as before"
confidence = "high"
outcome = 1
```

## 10. tomli-w  (gold-10)

- Repository: https://github.com/hukkin/tomli-w
- Licence: MIT
- Objective: dumps writes one more kind of value correctly (a string with a control character, a nested empty table, or a key needing quotes).
- Requirements a person can check (draft):
  - The output text reads back with tomllib to the same data
  - A key with a space or dot is written in quotes
  - A string with a quote or backslash is escaped
  - Output for plain data is unchanged
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-10-hera"
outcomes = ["Data written to TOML text reads back unchanged"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "The output text reads back with tomllib to the same data"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "A key with a space or dot is written in quotes"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A string with a quote or backslash is escaped"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Output for plain data is unchanged"
confidence = "high"
outcome = 1
```

## 11. tabulate  (gold-11)

- Repository: https://github.com/astanin/python-tabulate
- Licence: MIT
- Objective: tabulate lines up one more input kind correctly (empty rows, a missing cell, or wide characters) for the plain format.
- Requirements a person can check (draft):
  - An empty table gives an empty string or only the headers, as before for the chosen case
  - A missing cell is shown as the missval text
  - Columns line up for every row
  - Output for ordinary tables is unchanged
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-11-hera"
outcomes = ["Tables line up for the odd cases and are unchanged for normal ones"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "An empty table gives an empty string or only the headers, as before for the chosen case"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "A missing cell is shown as the missval text"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "Columns line up for every row"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Output for ordinary tables is unchanged"
confidence = "high"
outcome = 1
```

## 12. python-dotenv  (gold-12)

- Repository: https://github.com/theskumar/python-dotenv
- Licence: BSD-3-Clause
- Objective: The .env parser handles one more line style correctly (export prefix, an empty value, or a quoted value with a hash inside).
- Requirements a person can check (draft):
  - A line 'export NAME=value' gives NAME=value
  - An empty value gives an empty string, not None, where the doc says so
  - A hash inside quotes is kept; a hash after an unquoted space starts a comment
  - Lines that parsed before still parse the same
- Base commit: you fill in (40 characters). Upstream fix: you fill in (link).

Draft `SUMMARY.toml`:

```toml
task = "gold-12-hera"
outcomes = ["A .env file is read the way its docs say"]
constraints = ["Behaviour for ordinary inputs stays exactly as before"]
assumptions = ["The area and edge case are as found on the base commit; adjust after you read it"]
not_verifiable = ["Whether the code style matches the project"]
out_of_scope = ["Documentation, packaging and unrelated files"]

[[requirements]]
id = "R-1"
text = "A line 'export NAME=value' gives NAME=value"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-2"
text = "An empty value gives an empty string, not None, where the doc says so"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-3"
text = "A hash inside quotes is kept; a hash after an unquoted space starts a comment"
confidence = "medium"
outcome = 1

[[requirements]]
id = "R-4"
text = "Lines that parsed before still parse the same"
confidence = "high"
outcome = 1
```
