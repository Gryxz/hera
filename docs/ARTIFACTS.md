# Content-addressed artifact store

Spec for workstream W1 (units W1.1 to W1.5); later W1 units cite its sections.
The owner approved the fixed decisions on 2026-11-22; anything marked **Decision (W1.0)** was
chosen while writing this spec. **Coordinator review applied 2026-11-22 (W1.0-fix, owner-approved):**
`StreamingArtifactStore`, the tree-root kind rows, only-stricter labels and the case/NFC refusal are
approved as written; `adopt_part` (section 5), kind conflicts and the label mirror (section 6) and
the gc grace clock (section 8) were changed.

## 1. Purpose and non-goals

**Purpose.** Store every weight file, checkpoint, dataset, evaluation output, config snapshot and
worker output under the SHA-256 of its content, so that:
- the same bytes always get the same identifier, on any machine;
- a changed or damaged file is detected by re-hashing it;
- the experiment ledger (W2) and DHCA transfer (W4) can refer to an artifact by identifier only;
- files too large for memory (weights) are stored by streaming, never as one `bytes` value.

**Non-goals.**
- No chunk-level deduplication. Dedup is per whole file only. Content-defined chunking is W6.
- No versioning tool, no branches, no names that move. A name is a pin (section 8), nothing more.
- No network code. W1 adds no way for an artifact to leave the machine; DHCA (W4) does that through
  the egress gateway (section 9).
- No third-party package (README rule 1): `hashlib`, `json`, `os`, `tempfile`, `sqlite3` only.

## 2. Identifier

- An identifier is `hashlib.sha256(content).hexdigest()`: 64 lower-case hexadecimal characters.
  It is the same function as `privacy.labels.content_hash`, so for a single file the artifact
  identifier equals the label's `content_hash`.
- Every public function that takes an identifier checks it against `^[0-9a-f]{64}$` first and
  raises `ValueError` otherwise. This also stops a crafted identifier from naming a path.
- A single-file artifact's identifier is the hash of the file's bytes.
- A multi-file (tree) artifact's identifier is the hash of its canonical manifest bytes
  (section 3). The manifest is itself stored as an object under that identifier.

## 3. Canonical manifest

A tree artifact is described by one JSON object:

```json
{"entries":[{"path":"adapter/config.json","sha256":"<64 hex>","size":812},
            {"path":"adapter/weights.safetensors","sha256":"<64 hex>","size":41943040}],
 "format":"hera-tree/1"}
```

**Canonicalisation rules** (the stored bytes must be exactly this; a manifest that does not
re-encode to identical bytes is refused on read):
1. Top-level keys are exactly `entries` and `format`. `format` is the string `"hera-tree/1"`.
2. Each entry has exactly the keys `path`, `sha256`, `size`. `size` is a non-negative JSON integer
   (no sign, no exponent, no leading zeros); `sha256` is 64 lower-case hex characters.
3. Entries are sorted by `path` encoded as UTF-8, comparing bytes. No two entries share a path.
4. Encoding is `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`
   then `.encode("utf-8")`. No whitespace, no trailing newline, no byte-order mark.
5. An empty tree (`"entries":[]`) is allowed.

**Path rules** (checked by `put_tree` and again on every read of a manifest):
- Relative, separator `/`, valid UTF-8 (a name that does not decode is refused).
- No empty component, no `.` or `..` component, no leading `/`, no `\`, no NUL, no control
  characters (U+0000 to U+001F, U+007F).
- **Decision (W1.0):** two paths that are equal after Unicode NFC normalisation and `casefold()`
  are refused, because macOS file systems would merge them on `materialize`. Paths are stored as
  given, not normalised.

**What is recorded and what is not.** Only regular files are listed, with relative path, size and
SHA-256. Walk order, modification times, owners, permissions (including the executable bit) and
empty directories do not appear and do not change the identifier. Symlinks, device files, FIFOs
and sockets anywhere under the root, and a root that is itself a symlink, are refused with an
error; nothing is followed. Hard links are read as ordinary files.

## 4. On-disk layout and algorithms

```
<HERA_HOME>/artifacts/                 created by paths.ensure_layout (exists today)
    sha256/ab/cdef…                    object: first 2 hex characters are the directory,
                                       the remaining 62 are the file name; mode 0444
    tmp/                               temp files (*.tmp) and DHCA partial transfers (<hash>.part)
```

W1.1 adds `paths.artifacts_dir()` and creates `sha256/` and `tmp/` in `ensure_layout`. No other
path is used (README rule 2). `tmp/` is inside `artifacts/` so that the final rename never crosses
a file system.

**Write (`put`, `put_file`).**
1. Refuse a source path that is a symlink or not a regular file (checked with `lstat`).
2. Create a temp file in `tmp/` with `tempfile.mkstemp(suffix=".tmp")`.
3. Copy in 1 MiB blocks, updating one `hashlib.sha256` and a byte count with each block written.
   The hash is of the bytes actually written, so a source that changes while being read cannot
   produce an object whose name disagrees with its content.
4. `flush`, `os.fsync`, close.
5. If the caller passed `expected` and the hash differs, delete the temp file and raise
   `ArtifactCorrupt`.
6. If the object already exists, delete the temp file and return the identifier (dedup).
7. Otherwise `chmod 0444`, create the fan-out directory, `os.replace` the temp file onto the
   object path, then `fsync` the fan-out directory. Two writers racing on the same identifier
   both succeed: the content is identical.
8. Return the identifier.

An interrupted write leaves only a `*.tmp` file, never an object. Memory use is one block,
whatever the file size.

**Read (`get`, `open`).** `get` reads the whole object, re-hashes it and raises `ArtifactCorrupt`
on mismatch; a missing object raises `ArtifactNotFound` (a `KeyError`). `open` returns a read-only
binary stream that hashes as it is read and raises `ArtifactCorrupt` when it reaches the end with
a wrong hash. A caller that must not act on bad bytes calls `verify` first.

**Verify.** Re-hash the object file and compare with its name; if the object is indexed, also
compare its size with the index row. For a tree with `deep=True`, also parse the manifest
(canonical form and path rules), and verify every member. `verify` never deletes or repairs; a
corrupt object is reported and must be fetched again or re-created.

**Materialize (W1.2, `artifacts.manifest.materialize(store, tree_id, dest)`).** `dest` must not
exist or must be an empty directory. Each member is copied (never hard-linked, so editing the copy
cannot touch the store) to `dest/<path>` with mode 0644, hashed while copied, and the whole call
fails if any member is missing or corrupt. No path outside `dest` is ever written.

## 5. Protocol additions

`ArtifactStore.put` and `ArtifactStore.get` in `src/hera/interfaces.py` stay exactly as they are.
**Decision (W1.0):** the extended protocol is named `StreamingArtifactStore`.

```python
class StreamingArtifactStore(ArtifactStore, Protocol):
    def put_file(self, path: str | os.PathLike, *, expected: str | None = None) -> str: ...
    def open(self, content_hash: str) -> BinaryIO: ...          # verifying reader
    def has(self, content_hash: str) -> bool: ...               # object file exists; no re-hash
    def verify(self, content_hash: str, *, deep: bool = False) -> bool: ...
    def put_tree(self, root: str | os.PathLike) -> str: ...     # returns the manifest identifier
```

`verify` returns `False` for a corrupt object and raises `ArtifactNotFound` for a missing one.
`put_tree` stores every member first and the manifest last, so a present manifest means its
members were present when it was written. The in-process implementation is
`LocalArtifactStore(root: Path)` in `src/hera/artifacts/store.py`; errors `ArtifactNotFound` and
`ArtifactCorrupt` live there too. `LocalArtifactStore` also gets one method outside the protocol,
`adopt_part(expected, size) -> str`, used by DHCA (section 9). It takes no path: the caller cannot
point it at an arbitrary file.
1. Check `expected` against the identifier pattern (section 2); derive the path
   `tmp/<expected>.part` itself.
2. `lstat` it; refuse (raise, change nothing) if it is missing, a symlink, or not a regular file.
3. Create a private name with `tempfile.mkstemp(dir=tmp, suffix=".tmp")` and `os.replace` the
   `.part` onto it **before hashing**. From then on a concurrent `blob/put` for the same hash finds
   no `.part` (committed size 0), so it cannot append to the file being hashed.
4. Open the private file with `O_NOFOLLOW`, re-check `S_ISREG` and the size with `fstat`; size
   differs from `size` → delete, raise `ArtifactCorrupt`.
5. Hash it in 1 MiB blocks; `fstat` again and refuse if the size changed while hashing (a writer
   that already held the file open). Hash differs from `expected` → delete, raise `ArtifactCorrupt`.
6. Finish as `put` steps 6 to 8 (dedup, `chmod 0444`, `os.replace` into `sha256/ab/…`, `fsync` the
   fan-out directory), without copying.

The private name ends in `.tmp`, so an interrupted adoption is cleaned up by `gc` like any temp
file. The store knows nothing about the database; indexing is a separate step (section 6).

## 6. Index: schema v8

Schema v7 is reserved for trajectory records (W3a.1) and is not written yet. W1.3 adds the
`version < 8` step to `db.migrate` after the v7 step and sets `SCHEMA_VERSION = 8`; it cannot land
before v7 does, and it never edits an earlier step.

```sql
CREATE TABLE artifacts (
  hash    TEXT PRIMARY KEY CHECK (length(hash) = 64 AND hash NOT GLOB '*[^0-9a-f]*'),
  kind    TEXT NOT NULL CHECK (kind IN ('weights','checkpoint','dataset','manifest',
                                        'evaluation','config','worker-output')),
  size    INTEGER NOT NULL CHECK (size >= 0),   -- bytes of the stored object
  created REAL NOT NULL,                        -- Unix time of first indexing
  label   TEXT NOT NULL DEFAULT 'sensitive'
          CHECK (label IN ('public','personal','proprietary','sensitive')),
  origin  TEXT NOT NULL CHECK (origin GLOB 'local:?*' OR origin GLOB 'worker:?*'),
  scanned_at REAL);                             -- NULL until the whole artifact is scanned
CREATE INDEX artifacts_kind ON artifacts(kind, created);

CREATE TABLE artifact_pins (
  hash      TEXT NOT NULL REFERENCES artifacts(hash) ON DELETE RESTRICT,
  name      TEXT NOT NULL CHECK (length(name) > 0),
  actor     TEXT NOT NULL CHECK (actor GLOB 'human:?*' OR actor GLOB 'rule:?*'),
  pinned_at REAL NOT NULL,
  note      TEXT,
  PRIMARY KEY (hash, name));
```

**Triggers.**
- `artifacts_identity_immutable`: `BEFORE UPDATE OF hash, kind, size, created, origin` raises
  "artifact identity is immutable".
- `artifacts_label_only_stricter`: `BEFORE UPDATE OF label`, raises when the new class ranks lower
  than the old (public 0 < personal 1 < proprietary 2 < sensitive 3, written as a `CASE`).
- `artifacts_no_delete_pinned`: `BEFORE DELETE`, raises "artifact is pinned" when a pin exists
  (the foreign key also refuses; the trigger gives a clear message).
- `labels_artifact_mirror` (on the existing `labels` table): `BEFORE INSERT`, for a row whose
  `artefact_id` starts with `artifact:`, raises "artifact label differs from index" unless an
  `artifacts` row exists with `hash = substr(NEW.artefact_id, 10)` and `label = NEW.repo_class`.
  `BEFORE INSERT` triggers also fire for `INSERT OR REPLACE`, which is how `LabelStore.put`
  writes, so no caller (`label_bytes`, `derive`, `label_builtin`, `label_control`) can overwrite
  `artifact:<hash>` with a weaker class than the index.

**Why the mirror.** The gateway reads only the `labels` table (`LabelStore.get` in
`Gateway._decide`); it never reads `artifacts`. `labels` is written with `INSERT OR REPLACE` and
has no strictness guard of its own. So the `artifact:<hash>` row must always equal the index row:
`record()` writes both, the trigger refuses any other writer that disagrees.

**Column meanings.**
- `kind` says what the artifact is for. For a tree, the row of the manifest identifier carries the
  purpose (`weights`, `dataset`, …) and each member gets its own row with the same kind and
  label when it is first indexed; a member already indexed keeps its kind (indexing rules below).
  **Decision (W1.0):** `manifest` is the kind for a tree with no more specific purpose
  (for example a mixed bundle); a tree is recognised by its content (`"format":"hera-tree/1"`),
  not by its kind.
- `size` is the byte length of the stored object, so a tree row holds the manifest's length;
  the total tree size is the sum of its entries.
- `origin` is `local:<producer>` (`local:cli`, `local:config`, `local:report`, `local:train`) or
  `worker:<worker_id>` for anything received from a worker.
- `scanned_at` is the Unix time at which the whole artifact (not a slice) was scanned with the
  gateway's scanners and the findings were written into its `artifact:<hash>` labels row, in the
  same transaction. `NULL` means never scanned; DHCA refuses to transfer such an artifact
  (DHCA v2 section 5). How a large file is scanned in windows is settled in W4.5.

**Indexing rules** (`src/hera/artifacts/index.py`, `record(conn, store, hash, *, kind, label,
origin)`): the object must already be in the store (size is read from it, never from the caller).
A label of `None` is written as `sensitive`.
- **One transaction.** `record()` writes the `artifacts` row (insert, or the label raise) and then
  the `artifact:<hash>` row of `labels` (class = the index label, `content_hash = hash`, existing
  findings and `derived_from` kept) inside one `BEGIN IMMEDIATE` transaction. If either write fails
  both are rolled back. The `artifacts` row is written first, so `labels_artifact_mirror` sees the
  new class.
- **Already indexed.** Recording an identifier that is already indexed keeps `created`, `origin`
  and **kind**, and raises the label (in both tables) if the new one is stricter; a weaker label is
  ignored.
- **Kind conflict: keep the existing kind, no error.** Shared files (`README.md`, `config.json`, a
  licence, an empty file) appear in both weights and dataset trees, and one set of bytes has one
  row. A tree's own row still says its purpose; a member's kind is only the purpose it was first
  indexed for and must not be used to decide what a tree is.
- Findings and derivation stay in the existing `labels` table under
  `artefact_id = "artifact:<hash>"` (**Decision (W1.0)**).

## 7. Privacy labels: what may leave the machine

- Every artifact is treated as `sensitive` unless its index row says otherwise. An object on disk
  with no index row is unlabelled and is treated as sensitive (README rule 4).
- Labels come from policy (`label_bytes` with the repository's class), from derivation (`derive`:
  strictest input class, union of findings), or from an explicit `--label` given by a person on
  `hera artifact put`. No model sets or changes a label. Checkpoints and adapters derive from
  their base weights and dataset; worker outputs derive from the job's inputs.
- A label can only move to a stricter class (trigger above). Lowering it is not supported in v8.
- An artifact may leave the machine only when the privacy gate permits the destination for the
  `Label` read from its `artifact:<hash>` labels row, which the gateway reads and which mirrors the
  index row (section 6). A missing row of either kind blocks. A tree may leave only if its manifest
  and every member are permitted.
- For a blocked artifact nothing is sent, not even its identifier (a hash can confirm that a
  known file exists).
- W1 sends nothing. How control messages and binary slices are labelled and scanned in transit is
  settled in DHCA v2 section 5 (`label_control`, `label_slice`, `scanned_at`).

## 8. Pinning and garbage collection

A pin is a named reason to keep an artifact: `(hash, name, actor, pinned_at, note)`, where actor is
`human:<name>` or `rule:<id>`. Unpinning deletes the pin row. W1.5 pins config snapshots
(`config-snapshot`) and report outputs (`report`) with `rule:` actors.

**Roots** (never removed): pinned artifacts; artifacts referenced from ledger tables (W2: a fixed
list `REFERENCING_TABLES` of `(table, column)` pairs in `index.py`, which W2.1 extends, backed by
`REFERENCES artifacts(hash) ON DELETE RESTRICT`); every member of a root tree, recursively through
any member that is itself a manifest; and any object or `*.tmp` younger than the grace period
(**Decision (W1.0):** 24 hours, so a write in progress before its index row is not collected).
Age is measured by the file's modification time (`st_mtime` from `lstat`) against the current
time, never by the index's `created` column. A `.part` that is still receiving slices keeps a
fresh mtime, because every appended slice updates it.

**`gc` algorithm.** Compute roots; candidates are indexed artifacts that are not roots, plus object
files with no index row, plus `*.tmp` and `.part` files older than the grace period. By default
print the candidates and total bytes and change nothing. With `--apply`, for each candidate delete
the index row in its own transaction (a foreign-key or trigger refusal skips it), then delete the
file. A crash between the two leaves an unindexed file that the next `gc` removes.

## 9. How DHCA transfer and the experiment ledger use the store

**DHCA transfer v1** (DHCA v2 draft, section 5, with the coordinator's fixes in its section 13):
- `blob/has {hash}` → `store.has(hash)`, or the size of `tmp/<hash>.part` as the committed offset.
- Before any byte is sent, the gate checks the artifact's label permits the worker (section 7),
  and the transfer is refused unless the artifact's `scanned_at` is set (section 6).
- Slices are about 1 MiB (a policy constant below the gateway's `max_payload_bytes` default of
  2,000,000), not 8 MiB.
- `blob/put {hash, offset, bytes}` appends to `tmp/<hash>.part` only when `offset` equals the
  current `.part` size; any other offset is refused.
- `blob/get {hash, offset, length}` responses longer than the requested `length` (itself capped at
  the slice size) are refused by the receiver.
- At the end the receiver calls `adopt_part(expected, size)` (section 5): the store finds
  `tmp/<expected>.part` itself, moves it to a private name, checks size, then SHA-256, then renames
  into `sha256/ab/…`. On mismatch the file is deleted and the transfer refused.
- The expected hash and size come from the sender's manifest and label record, never from the
  transfer channel. Trees: send and verify the manifest first, then each missing member.
- Received worker outputs are indexed with kind `worker-output`, origin `worker:<worker_id>` and
  the label from `derive` over the job's inputs.

**Experiment ledger (W2, schema v9).** The ledger stores identifiers, never bytes. `experiments`
columns for config hash, base-model hash and dataset hash, and the input/output link table,
reference `artifacts(hash)` with `ON DELETE RESTRICT`, which makes them gc roots. Evaluation
outputs are artifacts of kind `evaluation`; the W2 row that cites one must also point at an oracle
`receipts` row (W2.2). `hera exp lineage` follows these references back to base model, dataset,
config and commit.

## 10. Acceptance list (test-checkable)

**W1.1 `LocalArtifactStore`** (`tests/test_artifacts.py`)
1. `put` of the same bytes twice returns the same identifier and leaves exactly one object file.
2. The identifier equals `labels.content_hash(data)` and the object path is `sha256/ab/<62 hex>`.
3. Flipping one byte of an object makes `verify` return `False` and `get` raise `ArtifactCorrupt`;
   reading `open` to the end raises too.
4. A write interrupted after step 3 (simulated by an exception) leaves no object and only a `.tmp`.
5. A 1 GB sparse file is stored with `put_file` while peak memory growth stays under 64 MiB.
6. `put_file(..., expected=wrong)` raises and stores nothing. A malformed identifier raises
   `ValueError` in every method. A symlink source is refused. Objects are mode 0444.
7. `StreamingArtifactStore` is in `interfaces.py`; `ArtifactStore` is unchanged.
7a. `adopt_part(expected, size)` takes no path; a malformed `expected` raises `ValueError`. With
    `tmp/<expected>.part` missing, a symlink (to a regular file), or a directory, it raises and
    changes nothing on disk.
7b. `adopt_part` with a wrong `size` or wrong content deletes the file, raises `ArtifactCorrupt`
    and creates no object; with the right ones the object exists, has mode 0444, and no `.part`
    or `.tmp` remains.
7c. Concurrent append: a test hook that runs during hashing appends a slice to
    `tmp/<expected>.part` (as a racing `blob/put` would). The adopted object still has exactly the
    original bytes and identifier, and the appended bytes are not in it. A hook that writes through
    a file descriptor opened before adoption makes `adopt_part` refuse (size changed).

**W1.2 Tree artifacts**
8. Two trees with the same files created in different orders, with different mtimes and
   permissions, give the same identifier; the manifest bytes match section 3 exactly.
9. A symlink anywhere (file, directory, root), a FIFO, a path with `..`, and two names differing
   only by case or normalisation are each refused.
10. A hand-made manifest that is not canonical, or has an absolute or `..` path, is refused by
    `verify(deep=True)` and `materialize`; `materialize` writes nothing outside `dest`.
11. `materialize` then `put_tree` of the result returns the original identifier.

**W1.3 Schema v8 and index**
12. A database at v7 migrates to v8 with existing rows unchanged; a v6 database migrates through v7.
13. `record(..., label=None)` stores `sensitive`.
14. Updating `kind`, `size`, `created` or `origin` raises; lowering `label` raises; raising it works.
15. Deleting a pinned artifact row raises. A bad `kind`, `origin`, `actor` or hash is refused.
15a. Kind conflict: `record(h, kind="weights")` then `record(h, kind="dataset", label=stricter)`
     raises nothing, keeps kind `weights`, `created` and `origin`, and raises the label in both
     `artifacts` and the `artifact:<h>` labels row. Two trees sharing a `config.json` both record.
15b. One transaction: `record()` leaves `artifacts.label` and the `artifact:<h>` labels row equal;
     when the labels write is made to fail, no `artifacts` row remains (and a label raise is rolled
     back in both tables).
15c. Mirror trigger: with `artifacts.label = 'sensitive'`, `LabelStore.put(Label("artifact:<h>",
     PUBLIC, h, ()))` raises `sqlite3.IntegrityError` and the row is unchanged; the same through
     `label_bytes`, `derive` and `label_builtin`. An `artifact:<h>` row with no `artifacts` row is
     refused. Rows with other ids (`slice:…`, `dhca-control:…`, prompt ids) are not affected.
15d. `scanned_at` is `NULL` after `record()`; a v7 database gains the column with `NULL` in every
     existing row.

**W1.4 CLI** (`hera artifact put/get/ls/verify/gc`)
16. `gc` without `--apply` changes nothing on disk or in the database.
17. `gc --apply` never removes a pinned artifact, a member of a pinned tree, an artifact referenced
    from a table in `REFERENCING_TABLES` (tested with a stand-in table), or anything younger than
    the grace period; it removes unreferenced old objects and stale `.tmp` files. Age is set in
    the tests with `os.utime` (mtime), not by editing `created`.
18. `put` without `--label` records `sensitive`; `verify --all` reports a corrupted object.

**W1.5 Adoption**
19. Two identical configs give one identifier; the snapshot contains no environment values and no
    key-like strings (test with invented keys set in the environment).
20. `hera report --json` output is stored as a pinned artifact whose identifier equals the hash of
    the printed bytes.

## 11. Open questions

1. The executable bit is not recorded, so a tree of scripts loses it on `materialize`. Add an
   optional `mode` field in a `hera-tree/2`, or keep scripts out of trees?
2. Settled 2026-11-22: names that differ only by case or NFC normalisation are refused (approved
   as written).
3. Lowering a label (declassification) is not possible in v8. Should it reuse `grants.declassified`
   or a new append-only table?
4. Settled 2026-11-22: one set of bytes has one row; a second kind keeps the existing kind
   (section 6).
5. Should `verify` move a corrupt object to a quarantine directory instead of leaving it in place?
6. Is 24 hours the right grace period, and should `gc` honour a disk-space target?
