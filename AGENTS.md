# AGENTS.md: standing rules for coding agents (Codex CLI and others)

Read `docs/dev-notes/FULL-HANDOVER.md` once for the context. What to do on each run is in
`docs/dev-notes/CODEX-LOOP.md`.

## Hard rules (a change that breaks one is wrong even if every test passes)
1. **Never weaken a safety, privacy, tamper, sandbox or budget check** to make a test pass. If a check looks wrong,
   write it up in `docs/dev-notes/CODEX-PROGRESS.md` under "Questions" and move on.
2. **The core is standard library only.** `pyproject.toml` keeps `dependencies = []`. Any third-party package goes in
   an optional extra, behind a `Protocol` in `src/hera/interfaces.py`, and is imported lazily.
3. **Network isolation.** Only `src/hera/privacy/gateway.py` opens connections. `modelhost.py` talks only to
   127.0.0.1, and `worker/server.py` is the only listener. Never edit `tests/test_network_isolation.py` or the import
   allow-list tests to make room for new imports.
4. **Tests never touch the real `~/.hera`.** Use `tmp_path` and the `conn` fixture. `tests/conftest.py` sets
   `HERA_HOME`.
5. **Nothing private in the repo:** no keys, tokens, emails, `hera.toml`, policy files or real repository content.
   Commit as `Codex <codex@users.noreply.github.com>`, or as `Claude <noreply@anthropic.com>` if you are Claude.
6. **Schema changes** bump `SCHEMA_VERSION` in `src/hera/store/db.py` and add a migration. Never edit an existing
   version.
7. **No model in the verdict or privacy path.** Those stay deterministic code.
8. Don't stop or restart any local model server (port 8080), don't expose port 11434, and don't print secrets.
9. Don't push to `main`. Work on the branch named in CODEX-LOOP.md and push only that branch.

## Testing
```
.venv/bin/python -m pytest -q -p no:cacheprovider <files>      # targeted
.venv/bin/python -m pytest -q -p no:cacheprovider               # full suite (~28 min)
```
- An open bug's test is marked `@pytest.mark.xfail(strict=True, reason="OPEN BUG <ID>: ...")`.
- Once the fix works, that test XPASSes and therefore fails. Remove the marker in the same commit.
- Before committing, run the changed module's tests: `grep -l "hera.<module>" tests/*.py`.

## Style
- Python 3.11+, type hints, dataclasses for data, small pure functions.
- Use the smallest change that fixes the bug. No drive-by refactors; those go in `docs/dev-notes/CLEANUP-LATER.md`.
- Commit messages say what changed and why, in plain sentences, and include the bug or ticket ID.
