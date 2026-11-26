# Workspaces and sandbox (S6)

Code: `src/hera/workspace.py`, `src/hera/sandbox.py`. Tests: `tests/test_workspace.py`, `tests/test_sandbox.py`.

## The two guarantees

1. **Nothing from the implementer's workspace reaches verification except the commit.** A verification
   checkout is a new directory under `<HERA_HOME>/work/<task>/verify/`, built from the commit's tree
   objects fetched by full commit hash from the task's bare repository. It has no `.git`, so
   candidate-controlled git config and hooks cannot run there. Untracked files, ignored files,
   virtualenvs and caches are absent. Commits that are not descendants of the task's base commit,
   short hashes, unknown hashes, `.git` entries and symlinks that resolve outside the checkout are
   rejected. Submodules are never initialised (a gitlink becomes an empty directory).
2. **Candidate code runs with no network, limited resources, and no view of the check store, other
   worktrees, the home directory or credentials.**

Git itself is also hardened: every call uses `core.hooksPath=/dev/null`, `core.fsmonitor=false`,
`protocol.file.allow=user`, a scrubbed environment (no system or global config) and an explicit
`--git-dir`/`--work-tree` (the `.git` file inside a worktree is never trusted). Config keys that can
run programs (filters, diff/merge drivers, aliases, `core.sshCommand`, …) are removed from the shared
repository config before each operation on a candidate worktree.

## What each mechanism enforces

| | sandbox-exec (macOS) | bwrap (Linux) | none |
|---|---|---|---|
| Network | all `network*` denied | all namespaces unshared | **not isolated** |
| File writes | only cwd, private temp dir, `writable` | only cwd, private temp dir, `writable` (everything else is read-only or absent) | **not isolated** |
| File reads | contents unreadable under the home directory, HERA_HOME and temp roots, except cwd, `read_only`, `writable` and the Python installation; deny list applied last | allow-list: system directories, Python prefix, binds you pass; everything else does not exist; home and `/tmp` are empty tmpfs | **not isolated** |
| Deny list | `~/.ssh ~/.aws ~/.config ~/.gnupg ~/.netrc ~/.hera/policy ~/.hera/checks`, the HERA policy and checks directories, plus `deny_read` | same, hidden by tmpfs or `/dev/null` binds | not applied |
| Environment, rlimits, wall timeout, output cap | yes | yes | yes |

`none` means exactly that: it **isolates nothing**. The child can open sockets and read or write
anything the user can. It is available only with `allow_unsandboxed=True`, for tests and development.
The verifier must not use it for real runs.

Common to all mechanisms: only `PATH`, `HOME` (a private temp dir), `TMPDIR`, `LANG`/`LC_ALL`,
`PYTHONDONTWRITEBYTECODE`, `PYTHONHASHSEED` and keys passed in `env` reach the child. Limits are
CPU seconds, file size, process count, address space (Linux only), wall-clock time (the whole
process group is killed with SIGKILL) and a per-stream output cap.

## Known limits

- There is no sandbox mechanism on native Windows: HERA refuses to run candidate code there and says to use WSL2 (`bubblewrap` is used inside WSL2). `hera doctor` reports the mechanism found and the fix when there is none; the platform matrix is in [COMPATIBILITY.md](COMPATIBILITY.md).

- `run(..., stdin_data=bytes)` feeds the child's stdin (used by contract checks); by default stdin is /dev/null. A process that escapes the process group (setsid) can hold the output pipes open: the run stops waiting for the readers after five seconds in total and returns. Under `none` such a process keeps running; under `bwrap` the pid namespace ends it with the run. Under `sandbox-exec` the profile carries two marker files (one readable, one denied) that only this run's processes have; after the run every process still under that profile is found with `sandbox_check` and killed, so a setsid straggler does not outlive the run. If those system calls are missing nothing is killed (as before).

- `sandbox-exec` is deprecated by Apple but present on current macOS. The profile uses
  `file-read-data` denies, so file metadata (existence, size) remains visible; broad temp roots are
  denied rather than every possible location. The macOS path has not been run by its author (see the
  pull request); CI is the first real test.
- Unprivileged user namespaces are disabled on some Linux systems (and restricted by default on
  recent Ubuntu releases), so `bwrap` can be installed yet unusable. `detect_mechanism()` probes it
  and returns `none` then; tests that need isolation skip.
- Resource limits are not a memory guarantee on macOS: `RLIMIT_AS` is skipped there. CPU and file
  limits are per process, so many children can add up; the wall-clock kill is the backstop.
  `max_procs` is relative to the processes the user already runs.
- Signals: the macOS profile does not restrict signalling other processes of the same user.
- A kernel or sandbox escape is out of scope.
- `commit_all` and diff helpers run git in the coordinator against a repository the implementer can
  write to. The hardening above removes the known execution paths, but a new git feature could open
  another one.
- For milestone 0.2 the verifier should move to a per-run VM or container.

## Verified in CI

Both real mechanisms run in CI on every push: `sandbox-exec` on the macOS runners and `bwrap` on the Ubuntu runners (after lifting the runner's restriction on unprivileged user namespaces). The isolation tests — no network, no writes outside the working directory, no reads of denied paths, sibling worktrees or the check store — pass under both.

One macOS limit found while getting there: for path resolution to work, the directories above an allowed path are readable as directories. A sandboxed process on macOS can therefore list the names of sibling entries in those ancestor directories; it still cannot read their contents.
