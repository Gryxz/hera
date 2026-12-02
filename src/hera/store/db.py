from __future__ import annotations
import sqlite3
import time
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = 16


def _guard_triggers(table: str, keys: tuple[tuple[str, ...], ...], what: str) -> str:
    """``BEFORE UPDATE`` / ``BEFORE DELETE`` raise, and ``BEFORE INSERT`` raises when any key in ``keys``
    already exists (ORed), because INSERT OR REPLACE deletes the old row without firing the delete
    trigger. The no-replace guard is the v9 step's generator, unchanged."""
    return (
        f"CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE ON {table} "
        f"BEGIN SELECT RAISE(ABORT, '{table} is {what}'); END;"
        f"CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} "
        f"BEGIN SELECT RAISE(ABORT, '{table} is {what}'); END;"
        f"CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table} "
        f"WHEN {' OR '.join(f'EXISTS (SELECT 1 FROM {table} WHERE ' + ' AND '.join(f'{k} = NEW.{k}' for k in key) + ')' for key in keys)} "
        f"BEGIN SELECT RAISE(ABORT, '{table} rows are never replaced'); END;")


def connect(path: Path | str) -> sqlite3.Connection:
    """Open (and create or migrate) the state store. WAL so a crash loses no committed work."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    if str(path) != ":memory:":
        _set_wal(conn)
        conn.execute("PRAGMA synchronous=FULL")
    migrate(conn)
    return conn


def _set_wal(conn: sqlite3.Connection, wait: float = 30.0) -> None:
    """Switch to WAL. On a brand-new file another process may hold a lock at that moment, and SQLite
    reports a journal-mode change as busy without calling the busy handler, so retry for a while."""
    deadline = time.monotonic() + wait
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _run_script(conn: sqlite3.Connection, script: str) -> None:
    """Run a migration step inside the caller's open transaction, statement by statement.
    executescript() would COMMIT that transaction first, releasing the migration lock, so the
    step's own BEGIN/COMMIT statements are skipped: migrate() commits once at the end."""
    buf = ""
    for piece in script.split(";"):
        buf += piece + ";"
        if not sqlite3.complete_statement(buf):
            continue
        stmt, buf = buf.strip(), ""
        if stmt.upper() in ("BEGIN;", "COMMIT;"):
            continue
        conn.execute(stmt)
    if buf.strip(" \t\r\n;"):
        if not all(not ln.strip() or ln.strip().startswith("--") for ln in buf.splitlines()):
            raise ValueError("incomplete SQL statement in migration step")


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the store to SCHEMA_VERSION. The version is re-read and every step run inside one
    BEGIN IMMEDIATE transaction, so concurrent first opens serialise: a process that saw an old
    version waits for the write lock, then sees the new one and does nothing (finder bug: a stale
    read used to rewind user_version to 1 and brick the store)."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"state store is schema {version}; this build understands {SCHEMA_VERSION}")
    if version == SCHEMA_VERSION:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        _migrate_locked(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _migrate_locked(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"state store is schema {version}; this build understands {SCHEMA_VERSION}")
    if version < 1:
        sql = resources.files("hera.store").joinpath("schema.sql").read_text(encoding="utf-8")
        _run_script(conn, "BEGIN;" + sql + "PRAGMA user_version=1;COMMIT;")
        version = 1
    if version < 2:      # grants.declassified: only such grants can release sensitive-origin text
        _run_script(conn, "BEGIN;"
                    + ("" if any(r[1] == "declassified" for r in conn.execute("PRAGMA table_info(grants)"))
                       else "ALTER TABLE grants ADD COLUMN declassified INTEGER NOT NULL DEFAULT 0;")
                    + "PRAGMA user_version=2;COMMIT;")
    if version < 3:      # disputes: an implementer or reviewer contests a visible check
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS disputes ("
            "id TEXT PRIMARY KEY, task_id TEXT, checkset_hash TEXT, check_id TEXT, requirement_id TEXT, "
            "argument TEXT, status TEXT NOT NULL DEFAULT 'open', outcome TEXT, resolver TEXT, "
            "new_checkset_hash TEXT, opened_at REAL, resolved_at REAL);"
            "PRAGMA user_version=3;COMMIT;")
    if version < 4:      # agent loop: one row per implementer attempt, one per model turn (resume)
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS attempts ("
            "id TEXT PRIMARY KEY, task_id TEXT NOT NULL, seq INTEGER NOT NULL, tier TEXT, provider TEXT, "
            "model_id TEXT, candidate TEXT, status TEXT NOT NULL, base_commit TEXT, final_commit TEXT, "
            "summary TEXT, declared_scope_json TEXT, twin_pattern TEXT, started_at REAL, ended_at REAL, "
            "UNIQUE(task_id, seq));"
            "CREATE TABLE IF NOT EXISTS turns ("
            "attempt_id TEXT NOT NULL, seq INTEGER NOT NULL, request_sha256 TEXT NOT NULL, reply_json TEXT, "
            "tool_results_json TEXT, checkpoint_commit TEXT, usd REAL, created_at REAL, "
            "PRIMARY KEY(attempt_id, seq));"
            "PRAGMA user_version=4;COMMIT;")
    if version < 5:      # task orchestrator: one row per decision of the recovery ladder (resume)
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS task_events ("
            "task_id TEXT NOT NULL, seq INTEGER NOT NULL, at REAL, kind TEXT NOT NULL, detail_json TEXT, "
            "PRIMARY KEY(task_id, seq));"
            "PRAGMA user_version=5;COMMIT;")
    if version < 6:      # requirements summaries (immutable), their decisions (append-only), checksets.summary_hash
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS summaries ("
            "hash TEXT PRIMARY KEY, task_id TEXT NOT NULL, summary_json TEXT NOT NULL, created_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS summary_decisions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, summary_hash TEXT NOT NULL REFERENCES summaries(hash), "
            "decision TEXT NOT NULL CHECK (decision IN ('approved','rejected')), decider TEXT NOT NULL, note TEXT, "
            "may_leave_machine INTEGER CHECK (may_leave_machine IN (0,1)), decided_at REAL NOT NULL, "
            "CHECK ((decision='approved') = (may_leave_machine IS NOT NULL)));"
            "CREATE INDEX IF NOT EXISTS summary_decisions_hash ON summary_decisions(summary_hash, id);"
            "CREATE TRIGGER IF NOT EXISTS summaries_no_update BEFORE UPDATE ON summaries "
            "BEGIN SELECT RAISE(ABORT, 'summaries are immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS summaries_no_delete BEFORE DELETE ON summaries "
            "BEGIN SELECT RAISE(ABORT, 'summaries are immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS summary_decisions_no_update BEFORE UPDATE ON summary_decisions "
            "BEGIN SELECT RAISE(ABORT, 'summary decisions are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS summary_decisions_no_delete BEFORE DELETE ON summary_decisions "
            "BEGIN SELECT RAISE(ABORT, 'summary decisions are append-only'); END;"
            + ("" if any(r[1] == "summary_hash" for r in conn.execute("PRAGMA table_info(checksets)"))
               else "ALTER TABLE checksets ADD COLUMN summary_hash TEXT;")
            + "PRAGMA user_version=6;COMMIT;")
    if version < 7:      # trajectory records and teacher reviews (rung 3 `diagnose`), both append-only, data only
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS trajectories ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(id), "
            "task_id TEXT NOT NULL, receipt_id TEXT REFERENCES receipts(id), repo_class TEXT NOT NULL, "
            "steps_json TEXT NOT NULL, steps_sha256 TEXT NOT NULL, created_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS trajectories_task ON trajectories(task_id, id);"
            "CREATE TABLE IF NOT EXISTS teacher_reviews ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, "
            "attempt_id TEXT NOT NULL REFERENCES attempts(id), "
            "action TEXT NOT NULL CHECK (action = 'diagnose'), rung INTEGER NOT NULL CHECK (rung = 3), "
            "event_seq INTEGER, model_call_id INTEGER REFERENCES model_calls(id), provider TEXT, model_id TEXT, "
            "outcome TEXT NOT NULL CHECK (outcome IN ('ok','blocked','budget_censored','provider_error')), "
            "text TEXT, label_artefact_id TEXT, created_at REAL NOT NULL, "
            "CHECK ((outcome = 'ok') = (text IS NOT NULL)));"
            "CREATE INDEX IF NOT EXISTS teacher_reviews_attempt ON teacher_reviews(attempt_id, id);"
            "CREATE TRIGGER IF NOT EXISTS trajectories_no_update BEFORE UPDATE ON trajectories "
            "BEGIN SELECT RAISE(ABORT, 'trajectories are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS trajectories_no_delete BEFORE DELETE ON trajectories "
            "BEGIN SELECT RAISE(ABORT, 'trajectories are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS teacher_reviews_no_update BEFORE UPDATE ON teacher_reviews "
            "BEGIN SELECT RAISE(ABORT, 'teacher reviews are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS teacher_reviews_no_delete BEFORE DELETE ON teacher_reviews "
            "BEGIN SELECT RAISE(ABORT, 'teacher reviews are append-only'); END;"
            "PRAGMA user_version=7;COMMIT;")
    if version < 8:      # artifact index, pins and the labels mirror (docs/ARTIFACTS.md section 6)
        # artifacts.label changes only through hera.artifacts.index.record(): inside its transaction
        # record() first inserts a one-shot (hash, label) row into artifact_label_raises; the BEFORE
        # UPDATE guard refuses a label change with no matching row, and the AFTER UPDATE trigger
        # consumes the row, so each permit allows exactly one change to exactly that class.
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS artifacts ("
            "hash TEXT PRIMARY KEY CHECK (length(hash) = 64 AND hash NOT GLOB '*[^0-9a-f]*'), "
            "kind TEXT NOT NULL CHECK (kind IN ('weights','checkpoint','dataset','manifest',"
            "'evaluation','config','worker-output')), "
            "size INTEGER NOT NULL CHECK (size >= 0), created REAL NOT NULL, "
            "label TEXT NOT NULL DEFAULT 'sensitive' "
            "CHECK (label IN ('public','personal','proprietary','sensitive')), "
            "origin TEXT NOT NULL CHECK (origin GLOB 'local:?*' OR origin GLOB 'worker:?*'), "
            "scanned_at REAL);"
            "CREATE INDEX IF NOT EXISTS artifacts_kind ON artifacts(kind, created);"
            "CREATE TABLE IF NOT EXISTS artifact_pins ("
            "hash TEXT NOT NULL REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "name TEXT NOT NULL CHECK (length(name) > 0), "
            "actor TEXT NOT NULL CHECK (actor GLOB 'human:?*' OR actor GLOB 'rule:?*'), "
            "pinned_at REAL NOT NULL, note TEXT, PRIMARY KEY (hash, name));"
            "CREATE TABLE IF NOT EXISTS artifact_label_raises ("
            "hash TEXT PRIMARY KEY, label TEXT NOT NULL);"
            # INSERT OR REPLACE on an existing hash would fire no UPDATE trigger and its implicit
            # delete skips artifacts_no_delete_pinned, so an existing row is never replaced.
            "CREATE TRIGGER IF NOT EXISTS artifacts_no_replace BEFORE INSERT ON artifacts "
            "WHEN EXISTS (SELECT 1 FROM artifacts WHERE hash = NEW.hash) "
            "BEGIN SELECT RAISE(ABORT, 'artifact rows are never replaced'); END;"
            # a new row may not be looser than an existing artifact:<hash> labels row (NULL or an
            # unknown class there ranks as sensitive)
            "CREATE TRIGGER IF NOT EXISTS artifacts_insert_not_looser BEFORE INSERT ON artifacts "
            "WHEN EXISTS (SELECT 1 FROM labels WHERE artefact_id = 'artifact:' || NEW.hash AND "
            "(CASE repo_class WHEN 'public' THEN 0 WHEN 'personal' THEN 1 "
            "WHEN 'proprietary' THEN 2 ELSE 3 END) "
            "> (CASE NEW.label WHEN 'public' THEN 0 WHEN 'personal' THEN 1 "
            "WHEN 'proprietary' THEN 2 WHEN 'sensitive' THEN 3 END)) "
            "BEGIN SELECT RAISE(ABORT, 'artifact label looser than its labels row'); END;"
            "CREATE TRIGGER IF NOT EXISTS artifacts_identity_immutable "
            "BEFORE UPDATE OF hash, kind, size, created, origin ON artifacts "
            "BEGIN SELECT RAISE(ABORT, 'artifact identity is immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS artifacts_label_only_stricter BEFORE UPDATE OF label ON artifacts "
            "WHEN (CASE NEW.label WHEN 'public' THEN 0 WHEN 'personal' THEN 1 "
            "WHEN 'proprietary' THEN 2 WHEN 'sensitive' THEN 3 END) "
            "< (CASE OLD.label WHEN 'public' THEN 0 WHEN 'personal' THEN 1 "
            "WHEN 'proprietary' THEN 2 WHEN 'sensitive' THEN 3 END) "
            "BEGIN SELECT RAISE(ABORT, 'artifact label can only become stricter'); END;"
            "CREATE TRIGGER IF NOT EXISTS artifacts_label_only_via_record BEFORE UPDATE OF label ON artifacts "
            "WHEN NEW.label IS NOT OLD.label AND NOT EXISTS (SELECT 1 FROM artifact_label_raises "
            "WHERE hash = NEW.hash AND label = NEW.label) "
            "BEGIN SELECT RAISE(ABORT, 'artifact label changes only through index.record'); END;"
            "CREATE TRIGGER IF NOT EXISTS artifacts_label_raise_consumed AFTER UPDATE OF label ON artifacts "
            "BEGIN DELETE FROM artifact_label_raises WHERE hash = NEW.hash; END;"
            "CREATE TRIGGER IF NOT EXISTS artifacts_no_delete_pinned BEFORE DELETE ON artifacts "
            "WHEN EXISTS (SELECT 1 FROM artifact_pins WHERE hash = OLD.hash) "
            "BEGIN SELECT RAISE(ABORT, 'artifact is pinned'); END;"
            "CREATE TRIGGER IF NOT EXISTS labels_artifact_mirror BEFORE INSERT ON labels "
            "WHEN substr(NEW.artefact_id, 1, 9) = 'artifact:' AND NOT EXISTS (SELECT 1 FROM artifacts "
            "WHERE hash = substr(NEW.artefact_id, 10) AND label = NEW.repo_class) "
            "BEGIN SELECT RAISE(ABORT, 'artifact label differs from index'); END;"
            "CREATE TRIGGER IF NOT EXISTS labels_artifact_mirror_update BEFORE UPDATE ON labels "
            "WHEN substr(NEW.artefact_id, 1, 9) = 'artifact:' AND NOT EXISTS (SELECT 1 FROM artifacts "
            "WHERE hash = substr(NEW.artefact_id, 10) AND label = NEW.repo_class) "
            "BEGIN SELECT RAISE(ABORT, 'artifact label differs from index'); END;"
            "PRAGMA user_version=8;COMMIT;")
    if version < 9:      # experiment ledger (docs/EXPERIMENTS.md sections 3 and 4); written by hera.experiments
        _run_script(conn, 
            "BEGIN;"
            + ("" if any(r[1] == "subject_hash" for r in conn.execute("PRAGMA table_info(receipts)"))
               else "ALTER TABLE receipts ADD COLUMN subject_hash TEXT;")
            + "CREATE TABLE IF NOT EXISTS experiments ("
            "id TEXT PRIMARY KEY CHECK (id GLOB 'exp-?*'), "
            "parent TEXT REFERENCES experiments(id), "
            "kind TEXT NOT NULL CHECK (kind IN ('baseline','dataset','lora','routing','prompt','rl','diloco','group')), "
            "target TEXT CHECK ((target IS NULL AND kind IN ('dataset','group')) "
            "OR (target IS NOT NULL AND target GLOB '?*:?*')), "
            "code_commit TEXT NOT NULL CHECK (length(code_commit) IN (40, 64) "
            "AND code_commit NOT GLOB '*[^0-9a-f]*'), "
            + "".join(
                f"{col} TEXT {null} CHECK ({col} IS NULL OR (length({col}) = 64 AND {col} NOT GLOB '*[^0-9a-f]*')) "
                f"REFERENCES artifacts(hash) ON DELETE RESTRICT, "
                for col, null in (("config_hash", "NOT NULL"), ("base_model_hash", "NULL"),
                                  ("dataset_hash", "NULL"), ("heldout_hash", "NULL")))
            + "created REAL NOT NULL, "
            "CHECK (parent IS NULL OR parent <> id), "
            "CHECK (base_model_hash IS NULL OR kind NOT IN ('routing','prompt','dataset','group')), "
            "CHECK (base_model_hash IS NOT NULL OR kind NOT IN ('lora','rl','diloco')));"
            "CREATE INDEX IF NOT EXISTS experiments_parent ON experiments(parent);"
            "CREATE INDEX IF NOT EXISTS experiments_target ON experiments(target, created);"
            "CREATE TRIGGER IF NOT EXISTS experiments_promotable_has_heldout BEFORE INSERT ON experiments "
            "WHEN NEW.kind IN ('baseline','lora','routing','prompt','rl','diloco') AND NEW.heldout_hash IS NULL "
            "BEGIN SELECT RAISE(ABORT, 'a promotable experiment needs a frozen held-out list'); END;"
            "CREATE TRIGGER IF NOT EXISTS experiments_heldout_frozen_first BEFORE INSERT ON experiments "
            "WHEN NEW.heldout_hash IS NOT NULL AND "
            "(SELECT created FROM artifacts WHERE hash = NEW.heldout_hash) > NEW.created "
            "BEGIN SELECT RAISE(ABORT, 'held-out list was indexed after the experiment was created'); END;"
            "CREATE TRIGGER IF NOT EXISTS experiments_no_update BEFORE UPDATE ON experiments "
            "BEGIN SELECT RAISE(ABORT, 'experiments are immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS experiments_no_delete BEFORE DELETE ON experiments "
            "BEGIN SELECT RAISE(ABORT, 'experiments are immutable'); END;"
            # one hash chain over the whole table (section 4); payload_json holds identifiers only
            "CREATE TABLE IF NOT EXISTS experiment_events ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), at REAL NOT NULL, "
            "type TEXT NOT NULL CHECK (type IN ('created','started','metric','checkpoint','linked','contribution',"
            "'evaluation','decision','finished','failed','censored','note')), "
            "payload_json TEXT NOT NULL CHECK (length(CAST(payload_json AS BLOB)) <= 4096), "
            "prev_hash TEXT NOT NULL CHECK (length(prev_hash) = 64 AND prev_hash NOT GLOB '*[^0-9a-f]*'), "
            "this_hash TEXT NOT NULL CHECK (length(this_hash) = 64 AND this_hash NOT GLOB '*[^0-9a-f]*'));"
            "CREATE INDEX IF NOT EXISTS experiment_events_exp ON experiment_events(experiment_id, seq);"
            "CREATE TRIGGER IF NOT EXISTS experiment_events_no_update BEFORE UPDATE ON experiment_events "
            "BEGIN SELECT RAISE(ABORT, 'experiment events are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS experiment_events_no_delete BEFORE DELETE ON experiment_events "
            "BEGIN SELECT RAISE(ABORT, 'experiment events are append-only'); END;"
            "CREATE TABLE IF NOT EXISTS experiment_artifacts ("
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), "
            "role TEXT NOT NULL CHECK (role IN ('input','output')), "
            "name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 64 AND name NOT GLOB '*[^a-z0-9._-]*'), "
            "hash TEXT NOT NULL CHECK (length(hash) = 64 AND hash NOT GLOB '*[^0-9a-f]*') "
            "REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "at REAL NOT NULL, PRIMARY KEY (experiment_id, role, name, hash));"
            "CREATE INDEX IF NOT EXISTS experiment_artifacts_hash ON experiment_artifacts(hash, role);"
            "CREATE TRIGGER IF NOT EXISTS experiment_artifacts_no_update BEFORE UPDATE ON experiment_artifacts "
            "BEGIN SELECT RAISE(ABORT, 'experiment artifact links are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS experiment_artifacts_no_delete BEFORE DELETE ON experiment_artifacts "
            "BEGIN SELECT RAISE(ABORT, 'experiment artifact links are append-only'); END;"
            # lease_id gets no foreign key until v10 creates leases
            "CREATE TABLE IF NOT EXISTS worker_contributions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), "
            "worker_id TEXT NOT NULL CHECK (length(worker_id) > 0), lease_id TEXT, "
            "role TEXT NOT NULL CHECK (role IN ('rollout','train-shard','eval-run','inference')), "
            "input_hash TEXT NOT NULL CHECK (length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*') "
            "REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "output_hash TEXT CHECK (output_hash IS NULL OR (length(output_hash) = 64 "
            "AND output_hash NOT GLOB '*[^0-9a-f]*')) REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "started REAL NOT NULL, finished REAL, receipt_id TEXT REFERENCES receipts(id));"
            "CREATE INDEX IF NOT EXISTS worker_contributions_exp ON worker_contributions(experiment_id, id);"
            "CREATE TRIGGER IF NOT EXISTS worker_contributions_no_update BEFORE UPDATE ON worker_contributions "
            "BEGIN SELECT RAISE(ABORT, 'worker contributions are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS worker_contributions_no_delete BEFORE DELETE ON worker_contributions "
            "BEGIN SELECT RAISE(ABORT, 'worker contributions are append-only'); END;"
            # no score, verdict or metric column: the verdict is read by joining verdicts on receipt_id
            "CREATE TABLE IF NOT EXISTS evaluations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), "
            "subject_hash TEXT NOT NULL CHECK (length(subject_hash) = 64 AND subject_hash NOT GLOB '*[^0-9a-f]*') "
            "REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "purpose TEXT NOT NULL CHECK (purpose IN ('heldout','live')), task_id TEXT NOT NULL, "
            "receipt_id TEXT NOT NULL REFERENCES receipts(id) ON DELETE RESTRICT, at REAL NOT NULL, "
            "UNIQUE (experiment_id, subject_hash, receipt_id));"
            "CREATE INDEX IF NOT EXISTS evaluations_task ON evaluations(experiment_id, task_id, id);"
            "CREATE INDEX IF NOT EXISTS evaluations_receipt ON evaluations(receipt_id);"
            "CREATE TRIGGER IF NOT EXISTS evaluations_need_receipt BEFORE INSERT ON evaluations "
            "WHEN NOT EXISTS (SELECT 1 FROM receipts r JOIN verdicts v ON v.receipt_id = r.id "
            "WHERE r.id = NEW.receipt_id AND r.task_id = NEW.task_id AND r.subject_hash = NEW.subject_hash) "
            "BEGIN SELECT RAISE(ABORT, 'evaluation needs an oracle receipt'); END;"
            "CREATE TRIGGER IF NOT EXISTS evaluations_no_update BEFORE UPDATE ON evaluations "
            "BEGIN SELECT RAISE(ABORT, 'evaluations are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS evaluations_no_delete BEFORE DELETE ON evaluations "
            "BEGIN SELECT RAISE(ABORT, 'evaluations are append-only'); END;"
            "CREATE TABLE IF NOT EXISTS decisions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL CHECK (target GLOB '?*:?*'), "
            "action TEXT NOT NULL CHECK (action IN ('promote','rollback')), "
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), "
            "previous_id TEXT REFERENCES experiments(id), "
            "actor TEXT NOT NULL CHECK (actor GLOB 'human:?*' OR actor GLOB 'rule:?*'), "
            "rule_result_json TEXT NOT NULL, thresholds_json TEXT NOT NULL, evidence_json TEXT NOT NULL, "
            "chain_head TEXT NOT NULL CHECK (length(chain_head) = 64 AND chain_head NOT GLOB '*[^0-9a-f]*'), "
            "overridden INTEGER NOT NULL CHECK (overridden IN (0, 1)), note TEXT, decided_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS decisions_target ON decisions(target, id);"
            "CREATE TRIGGER IF NOT EXISTS decisions_target_matches BEFORE INSERT ON decisions "
            "WHEN NOT EXISTS (SELECT 1 FROM experiments WHERE id = NEW.experiment_id AND target = NEW.target) "
            "BEGIN SELECT RAISE(ABORT, 'decision target differs from the experiment target'); END;"
            "CREATE TRIGGER IF NOT EXISTS decisions_promote_floor BEFORE INSERT ON decisions "
            "WHEN NEW.action = 'promote' AND NOT (EXISTS (SELECT 1 FROM experiment_artifacts "
            "WHERE experiment_id = NEW.experiment_id AND role = 'output') "
            "AND EXISTS (SELECT 1 FROM evaluations e JOIN verdicts v ON v.receipt_id = e.receipt_id "
            "WHERE e.experiment_id = NEW.experiment_id AND e.purpose = 'heldout' AND v.verdict = 'PASS')) "
            "BEGIN SELECT RAISE(ABORT, 'promotion needs an output link and a passed held-out evaluation'); END;"
            "CREATE TRIGGER IF NOT EXISTS decisions_rollback_floor BEFORE INSERT ON decisions "
            "WHEN NEW.action = 'rollback' AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.target = NEW.target "
            "AND d.experiment_id = NEW.experiment_id AND d.action = 'promote') "
            "BEGIN SELECT RAISE(ABORT, 'rollback target was never promoted for this target'); END;"
            "CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions "
            "BEGIN SELECT RAISE(ABORT, 'decisions are append-only'); END;"
            "CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions "
            "BEGIN SELECT RAISE(ABORT, 'decisions are append-only'); END;"
            # oracle rows cited by an evaluation become immutable; uncited rows are untouched. A cited
            # receipt is also held by the evaluations foreign key (so INSERT OR REPLACE fails); verdicts
            # have no such key, so a replacing insert of a cited verdict is refused by its own trigger.
            "CREATE TRIGGER IF NOT EXISTS receipts_referenced_no_update BEFORE UPDATE ON receipts "
            "WHEN EXISTS (SELECT 1 FROM evaluations WHERE receipt_id IN (OLD.id, NEW.id)) "
            "BEGIN SELECT RAISE(ABORT, 'receipt is cited by the experiment ledger'); END;"
            "CREATE TRIGGER IF NOT EXISTS receipts_referenced_no_delete BEFORE DELETE ON receipts "
            "WHEN EXISTS (SELECT 1 FROM evaluations WHERE receipt_id = OLD.id) "
            "BEGIN SELECT RAISE(ABORT, 'receipt is cited by the experiment ledger'); END;"
            "CREATE TRIGGER IF NOT EXISTS verdicts_referenced_no_update BEFORE UPDATE ON verdicts "
            "WHEN EXISTS (SELECT 1 FROM evaluations WHERE receipt_id IN (OLD.receipt_id, NEW.receipt_id)) "
            "BEGIN SELECT RAISE(ABORT, 'verdict is cited by the experiment ledger'); END;"
            "CREATE TRIGGER IF NOT EXISTS verdicts_referenced_no_delete BEFORE DELETE ON verdicts "
            "WHEN EXISTS (SELECT 1 FROM evaluations WHERE receipt_id = OLD.receipt_id) "
            "BEGIN SELECT RAISE(ABORT, 'verdict is cited by the experiment ledger'); END;"
            "CREATE TRIGGER IF NOT EXISTS verdicts_referenced_no_replace BEFORE INSERT ON verdicts "
            "WHEN EXISTS (SELECT 1 FROM evaluations WHERE receipt_id = NEW.receipt_id) "
            "BEGIN SELECT RAISE(ABORT, 'verdict is cited by the experiment ledger'); END;"
            # receipts.subject_hash binds a receipt to the artifact it judged: set on insert only
            "CREATE TRIGGER IF NOT EXISTS receipts_subject_hash_insert_only BEFORE UPDATE OF subject_hash ON receipts "
            "BEGIN SELECT RAISE(ABORT, 'receipts.subject_hash is set on insert only'); END;"
            # INSERT OR REPLACE deletes the old row without firing the *_no_delete triggers (recursive
            # triggers are off), so every append-only table refuses an insert over an existing key
            + "".join(
                f"CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table} "
                f"WHEN {' OR '.join(f'EXISTS (SELECT 1 FROM {table} WHERE ' + ' AND '.join(f'{k} = NEW.{k}' for k in key) + ')' for key in keys)} "
                f"BEGIN SELECT RAISE(ABORT, '{table} rows are never replaced'); END;"
                for table, keys in (
                    ("experiments", (("id",),)),
                    ("experiment_events", (("seq",),)),
                    ("experiment_artifacts", (("experiment_id", "role", "name", "hash"),)),
                    ("worker_contributions", (("id",),)),
                    ("evaluations", (("id",), ("experiment_id", "subject_hash", "receipt_id"))),
                    ("decisions", (("id",),)),
                    ("summary_decisions", (("id",),)),
                    ("trajectories", (("id",), ("attempt_id",))),
                    ("teacher_reviews", (("id",),)),
                ))
            # summaries are content-addressed and import_summary re-imports with INSERT OR IGNORE, so
            # the same content is skipped as before; different content under an existing hash is refused
            + "CREATE TRIGGER IF NOT EXISTS summaries_no_replace BEFORE INSERT ON summaries "
            "WHEN EXISTS (SELECT 1 FROM summaries WHERE hash = NEW.hash) "
            "BEGIN SELECT CASE WHEN EXISTS (SELECT 1 FROM summaries WHERE hash = NEW.hash "
            "AND task_id IS NEW.task_id AND summary_json IS NEW.summary_json) THEN RAISE(IGNORE) "
            "ELSE RAISE(ABORT, 'summaries rows are never replaced') END; END;"
            "PRAGMA user_version=9;COMMIT;")
    if version < 10:     # tool packs (docs/TOOLS.md section 10); tool_packs/tool_pack_decisions written by
        # hera.toolpacks.store only. Every table is immutable or append-only.
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS tool_packs ("
            "hash TEXT PRIMARY KEY REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 31), "
            "kind TEXT NOT NULL CHECK (kind IN ('command','http')), "
            "host TEXT, imported_at REAL NOT NULL, CHECK ((kind = 'http') = (host IS NOT NULL)));"
            "CREATE INDEX IF NOT EXISTS tool_packs_name ON tool_packs(name, imported_at);"
            "CREATE TABLE IF NOT EXISTS tool_pack_decisions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "pack_hash TEXT NOT NULL REFERENCES tool_packs(hash) ON DELETE RESTRICT, "
            "decision TEXT NOT NULL CHECK (decision IN ('approved','rejected')), "
            "decider TEXT NOT NULL CHECK (decider GLOB 'human:?*'), "
            "note TEXT, may_leave_machine INTEGER CHECK (may_leave_machine IN (0,1)), decided_at REAL NOT NULL, "
            "CHECK ((decision = 'approved') = (may_leave_machine IS NOT NULL)), "
            "CHECK (decision = 'approved' OR note IS NOT NULL));"
            "CREATE INDEX IF NOT EXISTS tool_pack_decisions_hash ON tool_pack_decisions(pack_hash, id);"
            # no foreign key on attempt_id: rows are written before run_attempt inserts the attempts row
            "CREATE TABLE IF NOT EXISTS attempt_tools ("
            "attempt_id TEXT NOT NULL, pack_hash TEXT NOT NULL REFERENCES tool_packs(hash), "
            "tool_name TEXT NOT NULL, offered INTEGER NOT NULL CHECK (offered IN (0,1)), reason TEXT, "
            "decision_id INTEGER REFERENCES tool_pack_decisions(id), recorded_at REAL NOT NULL, "
            "CHECK ((offered = 1) = (reason IS NULL)), PRIMARY KEY (attempt_id, pack_hash));"
            "CREATE TABLE IF NOT EXISTS tool_uses ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, "
            "attempt_id TEXT NOT NULL REFERENCES attempts(id), turn_seq INTEGER NOT NULL, "
            "call_index INTEGER NOT NULL, execution INTEGER NOT NULL CHECK (execution >= 1), "
            "pack_hash TEXT NOT NULL REFERENCES tool_packs(hash), "
            "decision_id INTEGER REFERENCES tool_pack_decisions(id), "
            "kind TEXT NOT NULL CHECK (kind IN ('command','http')), outcome TEXT NOT NULL CHECK (outcome IN "
            "('ok','nonzero','timeout','http_error','transport_error','blocked','refused','bad_arguments')), "
            "exit_code INTEGER, "
            "duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0), n_args INTEGER NOT NULL, "
            "result_bytes INTEGER NOT NULL, truncated INTEGER NOT NULL CHECK (truncated IN (0,1)), "
            "transmission_seq INTEGER REFERENCES transmissions(seq), "
            "result_artefact_id TEXT NOT NULL, created_at REAL NOT NULL, "
            "UNIQUE (attempt_id, turn_seq, call_index, execution));"
            + _guard_triggers("tool_packs", (("hash",),), "immutable")
            + _guard_triggers("tool_pack_decisions", (("id",),), "append-only")
            + _guard_triggers("attempt_tools", (("attempt_id", "pack_hash"),), "immutable")
            + _guard_triggers("tool_uses", (("id",), ("attempt_id", "turn_seq", "call_index", "execution")),
                              "append-only")
            + "CREATE TRIGGER IF NOT EXISTS tool_pack_decisions_http_needs_yes BEFORE INSERT ON tool_pack_decisions "
            "WHEN NEW.decision = 'approved' AND NEW.may_leave_machine = 0 "
            "AND (SELECT kind FROM tool_packs WHERE hash = NEW.pack_hash) = 'http' "
            "BEGIN SELECT RAISE(ABORT, 'an http tool pack needs may_leave_machine = 1'); END;"
            "PRAGMA user_version=10;COMMIT;")
    if version < 11:     # decision log (docs/DECISIONS.md section 8); written by hera.decisions only.
        # Named decision_log/decision_outcomes because v9's ledger already owns `decisions`. Both tables
        # are append-only; propensity sums are checked with exact fractions by the recorder (SQL cannot).
        _hex64 = "length({c}) = 64 AND {c} NOT GLOB '*[^0-9a-f]*'"
        _cited = "EXISTS (SELECT 1 FROM decision_outcomes WHERE receipt_id IN ({ids}))"
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS decision_log ("
            "id TEXT PRIMARY KEY CHECK (length(id) = 36 AND substr(id, 1, 4) = 'dec-' "
            "AND substr(id, 5) NOT GLOB '*[^0-9a-f]*'), "
            "decision_type TEXT NOT NULL CHECK (decision_type GLOB '?*.?*'), "
            "subject TEXT NOT NULL CHECK (length(subject) > 0), task_id TEXT, created_at REAL NOT NULL, "
            "policy_id TEXT NOT NULL CHECK (length(policy_id) > 0), "
            "question_id TEXT NOT NULL CHECK (length(question_id) > 0), "
            "question_version INTEGER NOT NULL CHECK (typeof(question_version) = 'integer'), "
            "mode TEXT NOT NULL CHECK (mode IN ('rules','shadow','canary','promoted')), "
            "served_by TEXT NOT NULL CHECK (served_by IN ('rules','candidate')), "
            "explored INTEGER NOT NULL DEFAULT 0 CHECK (explored IN (0, 1)), "
            "state_hash TEXT NOT NULL CHECK (" + _hex64.format(c="state_hash") + "), "
            "context_json TEXT CHECK (context_json IS NULL OR (json_valid(context_json) "
            "AND length(CAST(context_json AS BLOB)) <= 16384)), "
            "context_artifact TEXT REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "label TEXT NOT NULL DEFAULT 'sensitive' "
            "CHECK (label IN ('public','personal','proprietary','sensitive')), "
            "candidates_json TEXT NOT NULL CHECK (json_valid(candidates_json) "
            "AND json_type(candidates_json) = 'array' AND json_array_length(candidates_json) > 0), "
            "filtered_out_json TEXT NOT NULL CHECK (json_valid(filtered_out_json) "
            "AND json_type(filtered_out_json) = 'array'), "
            "chosen TEXT NOT NULL, "
            "propensities_json TEXT NOT NULL CHECK (json_valid(propensities_json) "
            "AND json_type(propensities_json) = 'object'), "
            "advice_json TEXT CHECK (advice_json IS NULL OR (json_valid(advice_json) "
            "AND json_type(advice_json) = 'object')), "
            "shadow_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(shadow_json) "
            "AND json_type(shadow_json) = 'array'), "
            "fallback_reason TEXT CHECK (fallback_reason IS NULL OR fallback_reason IN ('abstain',"
            "'low_confidence','invalid','not_in_set','error','timeout','budget','policy_unreadable')), "
            "CHECK ((context_json IS NULL) <> (context_artifact IS NULL)), "
            "CHECK (context_artifact IS NULL OR context_artifact = state_hash), "
            "CHECK (mode IN ('canary','promoted') OR served_by = 'rules'), "
            "UNIQUE (decision_type, subject));"
            "CREATE INDEX IF NOT EXISTS decision_log_task ON decision_log(task_id, created_at);"
            "CREATE INDEX IF NOT EXISTS decision_log_type ON decision_log(decision_type, created_at, id);"
            "CREATE TRIGGER IF NOT EXISTS decision_log_chosen_is_candidate BEFORE INSERT ON decision_log "
            "WHEN NOT EXISTS (SELECT 1 FROM json_each(NEW.candidates_json) WHERE value = NEW.chosen) "
            "BEGIN SELECT RAISE(ABORT, 'decision_log.chosen is not a candidate'); END;"
            "CREATE TRIGGER IF NOT EXISTS decision_log_propensity_keys BEFORE INSERT ON decision_log "
            "WHEN EXISTS (SELECT 1 FROM json_each(NEW.propensities_json) p WHERE p.key NOT IN "
            "(SELECT value FROM json_each(NEW.candidates_json))) "
            "BEGIN SELECT RAISE(ABORT, 'decision_log propensity for a non-candidate'); END;"
            "CREATE TABLE IF NOT EXISTS decision_outcomes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "decision_id TEXT NOT NULL REFERENCES decision_log(id), "
            "receipt_id TEXT NOT NULL REFERENCES receipts(id) ON DELETE RESTRICT, verdict TEXT NOT NULL, "
            "measured_json TEXT NOT NULL CHECK (json_valid(measured_json) AND json_type(measured_json) = 'object'), "
            "reported_json TEXT CHECK (reported_json IS NULL OR (json_valid(reported_json) "
            "AND json_type(reported_json) = 'object')), "
            "label_source TEXT NOT NULL CHECK (label_source IN ('oracle','human')), "
            "reviewed_by TEXT CHECK (reviewed_by IS NULL OR reviewed_by GLOB 'human:?*'), "
            "joined_at REAL NOT NULL, "
            "CHECK (label_source = 'oracle' OR reviewed_by IS NOT NULL));"
            "CREATE INDEX IF NOT EXISTS decision_outcomes_decision ON decision_outcomes(decision_id, id);"
            "CREATE INDEX IF NOT EXISTS decision_outcomes_receipt ON decision_outcomes(receipt_id);"
            # the only way in is an oracle receipt with a verdict, for the decision's own task
            "CREATE TRIGGER IF NOT EXISTS decision_outcomes_need_receipt BEFORE INSERT ON decision_outcomes "
            "WHEN NOT EXISTS (SELECT 1 FROM receipts r JOIN verdicts v ON v.receipt_id = r.id "
            "JOIN decision_log d ON d.id = NEW.decision_id "
            "WHERE r.id = NEW.receipt_id AND v.verdict = NEW.verdict AND r.task_id = d.task_id) "
            "BEGIN SELECT RAISE(ABORT, 'decision outcome needs an oracle receipt for the decision task'); END;"
            + _guard_triggers("decision_log", (("id",), ("decision_type", "subject")), "append-only")
            + _guard_triggers("decision_outcomes", (("id",), ("decision_id", "receipt_id")), "append-only")
            # a joined outcome copies the verdict and relies on the receipt's task: once cited, neither may
            # change (an identical re-insert, as oracle.verify's INSERT OR IGNORE does, is unaffected)
            + "CREATE TRIGGER IF NOT EXISTS receipts_outcome_no_update BEFORE UPDATE ON receipts "
            "WHEN " + _cited.format(ids="OLD.id, NEW.id") + " "
            "BEGIN SELECT RAISE(ABORT, 'receipt is cited by the decision log'); END;"
            "CREATE TRIGGER IF NOT EXISTS receipts_outcome_no_delete BEFORE DELETE ON receipts "
            "WHEN " + _cited.format(ids="OLD.id") + " "
            "BEGIN SELECT RAISE(ABORT, 'receipt is cited by the decision log'); END;"
            "CREATE TRIGGER IF NOT EXISTS receipts_outcome_no_replace BEFORE INSERT ON receipts "
            "WHEN " + _cited.format(ids="NEW.id") + " AND EXISTS (SELECT 1 FROM receipts "
            "WHERE id = NEW.id AND task_id IS NOT NEW.task_id) "
            "BEGIN SELECT RAISE(ABORT, 'receipt is cited by the decision log'); END;"
            "CREATE TRIGGER IF NOT EXISTS verdicts_outcome_no_update BEFORE UPDATE ON verdicts "
            "WHEN " + _cited.format(ids="OLD.receipt_id, NEW.receipt_id") + " "
            "BEGIN SELECT RAISE(ABORT, 'verdict is cited by the decision log'); END;"
            "CREATE TRIGGER IF NOT EXISTS verdicts_outcome_no_delete BEFORE DELETE ON verdicts "
            "WHEN " + _cited.format(ids="OLD.receipt_id") + " "
            "BEGIN SELECT RAISE(ABORT, 'verdict is cited by the decision log'); END;"
            "CREATE TRIGGER IF NOT EXISTS verdicts_outcome_no_replace BEFORE INSERT ON verdicts "
            "WHEN " + _cited.format(ids="NEW.receipt_id") + " AND EXISTS (SELECT 1 FROM verdicts "
            "WHERE receipt_id = NEW.receipt_id AND verdict IS NOT NEW.verdict) "
            "BEGIN SELECT RAISE(ABORT, 'verdict is cited by the decision log'); END;"
            "PRAGMA user_version=11;COMMIT;")
    if version < 12:     # DHCA worker leases (docs/DHCA-v2.md sections 3 and 4); written by hera.dhca.scheduler.
        # workers is coordinator config (the only source of trust fields): rows change, never by replace.
        # capability_snapshots is immutable and content-addressed; job_results is append-only. job_leases
        # is the one mutable row per job, and its guards keep the fencing token and acceptance honest:
        # the epoch never goes backward and moves only at an offer, a terminal row is frozen, an expired
        # or failed attempt never comes back, and ACCEPTED is reached only from COLLECTING at one epoch.
        _hex64 = "length({c}) = 64 AND {c} NOT GLOB '*[^0-9a-f]*'"
        _wid = "length({c}) BETWEEN 1 AND 32 AND {c} NOT GLOB '*[^a-z0-9-]*'"     # DHCA section 5
        _states = ("'QUEUED','OFFERED','OFFERED_UNSURE','RUNNING','COLLECTING','ACCEPTED',"
                   "'FAILED_ATTEMPT','EXPIRED','FAILED','BUDGET_CENSORED'")
        _held = "'OFFERED','OFFERED_UNSURE','RUNNING','COLLECTING','ACCEPTED'"
        _terminal = "'ACCEPTED','FAILED','BUDGET_CENSORED'"
        _run_script(conn, 
            "BEGIN;CREATE TABLE IF NOT EXISTS workers ("
            # the coordinator itself ("local") is never a configured remote worker
            "worker_id TEXT PRIMARY KEY CHECK (" + _wid.format(c="worker_id") + " AND worker_id <> 'local'), "
            "name TEXT NOT NULL CHECK (length(name) > 0), "
            "endpoint_url TEXT NOT NULL CHECK (endpoint_url GLOB 'https://?*'), "
            "cert_fingerprint TEXT NOT NULL CHECK (" + _hex64.format(c="cert_fingerprint") + "), "
            "allowed_labels_json TEXT NOT NULL CHECK (json_valid(allowed_labels_json) "
            "AND json_type(allowed_labels_json) = 'array'), "
            "enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)), "
            "added_by TEXT NOT NULL CHECK (added_by GLOB 'human:?*' OR added_by GLOB 'rule:?*'), "
            "added_at REAL NOT NULL);"
            "CREATE TRIGGER IF NOT EXISTS workers_labels_known BEFORE INSERT ON workers "
            "WHEN EXISTS (SELECT 1 FROM json_each(NEW.allowed_labels_json) WHERE type <> 'text' OR value NOT IN "
            "('public','personal','proprietary')) "
            "BEGIN SELECT RAISE(ABORT, 'workers.allowed_labels holds an unknown or sensitive label'); END;"
            "CREATE TRIGGER IF NOT EXISTS workers_labels_known_update BEFORE UPDATE OF allowed_labels_json ON workers "
            "WHEN EXISTS (SELECT 1 FROM json_each(NEW.allowed_labels_json) WHERE type <> 'text' OR value NOT IN "
            "('public','personal','proprietary')) "
            "BEGIN SELECT RAISE(ABORT, 'workers.allowed_labels holds an unknown or sensitive label'); END;"
            "CREATE TRIGGER IF NOT EXISTS workers_identity_immutable "
            "BEFORE UPDATE OF worker_id, added_by, added_at ON workers "
            "BEGIN SELECT RAISE(ABORT, 'worker identity is immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS workers_no_replace BEFORE INSERT ON workers "
            "WHEN EXISTS (SELECT 1 FROM workers WHERE worker_id = NEW.worker_id) "
            "BEGIN SELECT RAISE(ABORT, 'workers rows are never replaced'); END;"
            "CREATE TRIGGER IF NOT EXISTS workers_no_delete_leased BEFORE DELETE ON workers "
            "WHEN EXISTS (SELECT 1 FROM job_leases WHERE worker_id = OLD.worker_id) "
            "BEGIN SELECT RAISE(ABORT, 'worker has leases; disable it instead'); END;"
            "CREATE TABLE IF NOT EXISTS capability_snapshots ("
            "hash TEXT PRIMARY KEY CHECK (" + _hex64.format(c="hash") + "), "
            "snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json) "
            "AND json_type(snapshot_json) = 'object'), "
            "created_at REAL NOT NULL);"
            "CREATE TRIGGER IF NOT EXISTS capability_snapshots_no_update BEFORE UPDATE ON capability_snapshots "
            "BEGIN SELECT RAISE(ABORT, 'capability_snapshots is immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS capability_snapshots_no_delete BEFORE DELETE ON capability_snapshots "
            "BEGIN SELECT RAISE(ABORT, 'capability_snapshots is immutable'); END;"
            # content-addressed: the same content again is skipped; other content under a hash is refused
            "CREATE TRIGGER IF NOT EXISTS capability_snapshots_no_replace BEFORE INSERT ON capability_snapshots "
            "WHEN EXISTS (SELECT 1 FROM capability_snapshots WHERE hash = NEW.hash) "
            "BEGIN SELECT CASE WHEN EXISTS (SELECT 1 FROM capability_snapshots WHERE hash = NEW.hash "
            "AND snapshot_json IS NEW.snapshot_json) THEN RAISE(IGNORE) "
            "ELSE RAISE(ABORT, 'capability_snapshots rows are never replaced') END; END;"
            # worker_id has no foreign key: the coordinator itself is a candidate ("local") with no row
            "CREATE TABLE IF NOT EXISTS job_leases ("
            "job_id TEXT PRIMARY KEY CHECK (length(job_id) > 0), "
            "task_id TEXT NOT NULL CHECK (length(task_id) > 0), "
            "worker_id TEXT CHECK (worker_id IS NULL OR (" + _wid.format(c="worker_id") + ")), "
            "epoch INTEGER NOT NULL CHECK (typeof(epoch) = 'integer' AND epoch >= 1), "
            "attempt_no INTEGER NOT NULL CHECK (typeof(attempt_no) = 'integer' AND attempt_no >= 1), "
            "state TEXT NOT NULL CHECK (state IN (" + _states + ")), "
            "lease_nonce TEXT CHECK (lease_nonce IS NULL OR (" + _hex64.format(c="lease_nonce") + ")), "
            "snapshot_hash TEXT NOT NULL REFERENCES capability_snapshots(hash) ON DELETE RESTRICT, "
            "granted_at REAL, last_poll_at REAL, "
            "CHECK (state NOT IN (" + _held + ") OR (worker_id IS NOT NULL AND lease_nonce IS NOT NULL)));"
            "CREATE INDEX IF NOT EXISTS job_leases_task ON job_leases(task_id, job_id);"
            "CREATE INDEX IF NOT EXISTS job_leases_worker ON job_leases(worker_id, state);"
            "CREATE TRIGGER IF NOT EXISTS job_leases_insert_is_offer BEFORE INSERT ON job_leases "
            "WHEN NEW.state <> 'OFFERED' "
            "BEGIN SELECT RAISE(ABORT, 'a job lease row starts at its first offer'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_no_replace BEFORE INSERT ON job_leases "
            "WHEN EXISTS (SELECT 1 FROM job_leases WHERE job_id = NEW.job_id) "
            "BEGIN SELECT RAISE(ABORT, 'job_leases rows are never replaced'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_no_delete BEFORE DELETE ON job_leases "
            "BEGIN SELECT RAISE(ABORT, 'job_leases rows are never deleted'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_identity_immutable BEFORE UPDATE OF job_id, task_id ON job_leases "
            "BEGIN SELECT RAISE(ABORT, 'job lease identity is immutable'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_terminal_frozen BEFORE UPDATE ON job_leases "
            "WHEN OLD.state IN (" + _terminal + ") "
            "BEGIN SELECT RAISE(ABORT, 'job lease is terminal'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_epoch_forward BEFORE UPDATE OF epoch ON job_leases "
            "WHEN NEW.epoch < OLD.epoch "
            "BEGIN SELECT RAISE(ABORT, 'job lease epoch never goes backward'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_epoch_at_offer BEFORE UPDATE ON job_leases "
            "WHEN (NEW.epoch <> OLD.epoch) <> (OLD.state = 'QUEUED' AND NEW.state = 'OFFERED') "
            "OR (NEW.epoch = OLD.epoch AND (NEW.snapshot_hash IS NOT OLD.snapshot_hash "
            "OR NEW.worker_id IS NOT OLD.worker_id AND NEW.state <> 'QUEUED')) "
            "BEGIN SELECT RAISE(ABORT, 'job lease epoch, worker and snapshot change only at an offer'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_expired_stays_out BEFORE UPDATE ON job_leases "
            "WHEN OLD.state IN ('FAILED_ATTEMPT','EXPIRED') AND NEW.state NOT IN "
            "('FAILED_ATTEMPT','EXPIRED','QUEUED','FAILED','BUDGET_CENSORED') "
            "BEGIN SELECT RAISE(ABORT, 'an expired or failed attempt never comes back'); END;"
            "CREATE TRIGGER IF NOT EXISTS job_leases_accept_from_collecting BEFORE UPDATE ON job_leases "
            "WHEN NEW.state = 'ACCEPTED' AND NOT (OLD.state = 'COLLECTING' AND NEW.epoch = OLD.epoch) "
            "BEGIN SELECT RAISE(ABORT, 'a lease is accepted only from COLLECTING at its epoch'); END;"
            "CREATE TABLE IF NOT EXISTS job_results ("
            "job_id TEXT PRIMARY KEY REFERENCES job_leases(job_id) ON DELETE RESTRICT, "
            "epoch INTEGER NOT NULL CHECK (typeof(epoch) = 'integer' AND epoch >= 1), "
            "output_manifest_hash TEXT NOT NULL CHECK (" + _hex64.format(c="output_manifest_hash") + ") "
            "REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "accepted_at REAL NOT NULL);"
            "CREATE TRIGGER IF NOT EXISTS job_results_need_accepted_lease BEFORE INSERT ON job_results "
            "WHEN NOT EXISTS (SELECT 1 FROM job_leases WHERE job_id = NEW.job_id AND epoch = NEW.epoch "
            "AND state = 'ACCEPTED') "
            "BEGIN SELECT RAISE(ABORT, 'a job result needs its lease accepted at the same epoch'); END;"
            + _guard_triggers("job_results", (("job_id",),), "append-only")
            + "PRAGMA user_version=12;COMMIT;")
    if version < 13:     # the transmission log is append-only, like the other logs (translog.verify
        # also notices deleted rows, but nothing in HERA ever updates or deletes one)
        _run_script(conn, "BEGIN;" + _guard_triggers("transmissions", (("seq",),), "append-only")
                           + "PRAGMA user_version=13;COMMIT;")
    if version < 14:     # bug 45: a row event (created, linked, contribution, evaluation, decision)
        # carries its stored row, so a decision citing 1000 evaluations is over 4 KiB. Its payload cap
        # becomes 1 MiB; free events stay at 4 KiB. SQLite cannot ALTER a CHECK, so the table is rebuilt
        # (SQLite's documented create-copy-drop-rename order) keeping every seq and hash as it was; the
        # index and the append-only triggers are recreated. DROP TABLE fires no delete trigger.
        _run_script(conn, 
            "BEGIN;CREATE TABLE experiment_events_v14 ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), at REAL NOT NULL, "
            "type TEXT NOT NULL CHECK (type IN ('created','started','metric','checkpoint','linked','contribution',"
            "'evaluation','decision','finished','failed','censored','note')), "
            "payload_json TEXT NOT NULL CHECK (length(CAST(payload_json AS BLOB)) <= CASE WHEN type IN "
            "('created','linked','contribution','evaluation','decision') THEN 1048576 ELSE 4096 END), "
            "prev_hash TEXT NOT NULL CHECK (length(prev_hash) = 64 AND prev_hash NOT GLOB '*[^0-9a-f]*'), "
            "this_hash TEXT NOT NULL CHECK (length(this_hash) = 64 AND this_hash NOT GLOB '*[^0-9a-f]*'));"
            "INSERT INTO experiment_events_v14(seq,experiment_id,at,type,payload_json,prev_hash,this_hash) "
            "SELECT seq,experiment_id,at,type,payload_json,prev_hash,this_hash FROM experiment_events ORDER BY seq;"
            "DROP TABLE experiment_events;"
            "ALTER TABLE experiment_events_v14 RENAME TO experiment_events;"
            "CREATE INDEX IF NOT EXISTS experiment_events_exp ON experiment_events(experiment_id, seq);"
            + _guard_triggers("experiment_events", (("seq",),), "append-only").replace(
                "'experiment_events is append-only'", "'experiment events are append-only'")
            + "PRAGMA user_version=14;COMMIT;")
    if version < 15:     # DACP milestone 1 (docs/dev-notes/DACP-MILESTONE-1.md section 6.2); written by hera.dacp.store.
        # Every hash column names an indexed artifact. A job is immutable except its status and member lists;
        # a round row is frozen once COMMITTED, ROLLED_BACK or ABANDONED; a checkpoint changes only by
        # `verified` going 0 -> 1; the spot-check log is append-only; nothing is deleted. dacp_checkpoints.job_id
        # has no foreign key: an imported chain is stored before the local job row exists.
        _hex64 = "length({c}) = 64 AND {c} NOT GLOB '*[^0-9a-f]*'"
        _wid = "length({c}) BETWEEN 1 AND 32 AND {c} NOT GLOB '*[^a-z0-9-]*'"
        _ref = "REFERENCES artifacts(hash) ON DELETE RESTRICT"
        _int = "typeof({c}) = 'integer' AND {c} >= 0"
        _round_states = "'PLANNED','TRAINING','SCREENING','AGGREGATED','COMMITTED','ROLLED_BACK','ABANDONED'"
        _slot_states = "'OPEN','LEASED','DELIVERED','SCREENED','ACCEPTED','REJECTED','DROPPED'"
        _frozen = "'COMMITTED','ROLLED_BACK','ABANDONED'"
        _same = lambda cols: " AND ".join(f"NEW.{c} IS OLD.{c}" for c in cols)  # noqa: E731
        _ckpt_cols = ("checkpoint_hash", "job_id", "lineage", "round", "predecessor", "state_hash",
                      "momentum_hash", "bundle_hash", "origin", "created_at")
        _run_script(conn,
            "BEGIN;CREATE TABLE IF NOT EXISTS dacp_jobs ("
            "job_id TEXT PRIMARY KEY CHECK (length(job_id) = 36 AND job_id NOT GLOB '*[^0-9a-f-]*'), "
            "manifest_hash TEXT NOT NULL CHECK (" + _hex64.format(c="manifest_hash") + ") " + _ref + ", "
            "experiment_id TEXT NOT NULL REFERENCES experiments(id), "
            "task_id TEXT NOT NULL CHECK (length(task_id) > 0), "
            "spot_key TEXT NOT NULL CHECK (" + _hex64.format(c="spot_key") + "), "
            "participants_json TEXT NOT NULL CHECK (json_valid(participants_json) "
            "AND json_type(participants_json) = 'array'), "
            "mirrors_json TEXT NOT NULL CHECK (json_valid(mirrors_json) AND json_type(mirrors_json) = 'array'), "
            "status TEXT NOT NULL CHECK (status IN ('created','running','stalled','finished','stopped')), "
            "created_at REAL NOT NULL);"
            "CREATE TRIGGER IF NOT EXISTS dacp_jobs_identity_immutable BEFORE UPDATE OF job_id, manifest_hash, "
            "experiment_id, task_id, spot_key, created_at ON dacp_jobs "
            "BEGIN SELECT RAISE(ABORT, 'a dacp job changes only its status and member lists'); END;"
            "CREATE TRIGGER IF NOT EXISTS dacp_jobs_no_delete BEFORE DELETE ON dacp_jobs "
            "BEGIN SELECT RAISE(ABORT, 'dacp_jobs rows are never deleted'); END;"
            "CREATE TRIGGER IF NOT EXISTS dacp_jobs_no_replace BEFORE INSERT ON dacp_jobs "
            "WHEN EXISTS (SELECT 1 FROM dacp_jobs WHERE job_id = NEW.job_id) "
            "BEGIN SELECT RAISE(ABORT, 'dacp_jobs rows are never replaced'); END;"
            "CREATE TABLE IF NOT EXISTS dacp_rounds ("
            "job_id TEXT NOT NULL REFERENCES dacp_jobs(job_id) ON DELETE RESTRICT, "
            "lineage INTEGER NOT NULL CHECK (" + _int.format(c="lineage") + "), "
            "round INTEGER NOT NULL CHECK (" + _int.format(c="round") + "), "
            "state TEXT NOT NULL CHECK (state IN (" + _round_states + ")), "
            "base_checkpoint TEXT NOT NULL CHECK (" + _hex64.format(c="base_checkpoint") + ") " + _ref + ", "
            "started_at REAL, ended_at REAL, "
            "eval1_report TEXT CHECK (eval1_report IS NULL OR (" + _hex64.format(c="eval1_report") + ")) " + _ref + ", "
            "eval2_report TEXT CHECK (eval2_report IS NULL OR (" + _hex64.format(c="eval2_report") + ")) " + _ref + ", "
            "reason TEXT NOT NULL DEFAULT '', PRIMARY KEY (job_id, lineage, round));"
            "CREATE TRIGGER IF NOT EXISTS dacp_rounds_terminal_frozen BEFORE UPDATE ON dacp_rounds "
            "WHEN OLD.state IN (" + _frozen + ") "
            "BEGIN SELECT RAISE(ABORT, 'a finished dacp round is frozen'); END;"
            # INSERT OR REPLACE would delete the old row without firing the delete trigger
            "CREATE TRIGGER IF NOT EXISTS dacp_rounds_terminal_not_replaced BEFORE INSERT ON dacp_rounds "
            "WHEN EXISTS (SELECT 1 FROM dacp_rounds WHERE job_id = NEW.job_id AND lineage = NEW.lineage "
            "AND round = NEW.round AND state IN (" + _frozen + ")) "
            "BEGIN SELECT RAISE(ABORT, 'a finished dacp round is frozen'); END;"
            "CREATE TRIGGER IF NOT EXISTS dacp_rounds_no_delete BEFORE DELETE ON dacp_rounds "
            "BEGIN SELECT RAISE(ABORT, 'dacp_rounds rows are never deleted'); END;"
            "CREATE TABLE IF NOT EXISTS dacp_slots ("
            "job_id TEXT NOT NULL REFERENCES dacp_jobs(job_id) ON DELETE RESTRICT, "
            "lineage INTEGER NOT NULL CHECK (" + _int.format(c="lineage") + "), "
            "round INTEGER NOT NULL CHECK (" + _int.format(c="round") + "), "
            "slot INTEGER NOT NULL CHECK (" + _int.format(c="slot") + "), "
            "attempt INTEGER NOT NULL CHECK (" + _int.format(c="attempt") + "), "
            "worker_id TEXT CHECK (worker_id IS NULL OR worker_id = 'local' OR (" + _wid.format(c="worker_id") + ")), "
            "lease_job_id TEXT, "
            "round_spec TEXT CHECK (round_spec IS NULL OR (" + _hex64.format(c="round_spec") + ")) " + _ref + ", "
            "state TEXT NOT NULL CHECK (state IN (" + _slot_states + ")), "
            "delta_hash TEXT CHECK (delta_hash IS NULL OR (" + _hex64.format(c="delta_hash") + ")) " + _ref + ", "
            "receipt_hash TEXT CHECK (receipt_hash IS NULL OR (" + _hex64.format(c="receipt_hash") + ")) " + _ref + ", "
            "delta_bytes INTEGER, norm_e6 INTEGER, cos_e6 INTEGER, probe_loss_e6 INTEGER, canary_loss_e6 INTEGER, "
            "verdict TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', "
            "would_reject INTEGER NOT NULL DEFAULT 0 CHECK (would_reject IN (0, 1)), "
            "PRIMARY KEY (job_id, lineage, round, slot, attempt));"
            "CREATE TRIGGER IF NOT EXISTS dacp_slots_no_delete BEFORE DELETE ON dacp_slots "
            "BEGIN SELECT RAISE(ABORT, 'dacp_slots rows are never deleted'); END;"
            "CREATE TABLE IF NOT EXISTS dacp_checkpoints ("
            "checkpoint_hash TEXT PRIMARY KEY CHECK (" + _hex64.format(c="checkpoint_hash") + ") " + _ref + ", "
            "job_id TEXT NOT NULL CHECK (length(job_id) = 36 AND job_id NOT GLOB '*[^0-9a-f-]*'), "
            "lineage INTEGER NOT NULL CHECK (" + _int.format(c="lineage") + "), "
            "round INTEGER NOT NULL CHECK (" + _int.format(c="round") + "), "
            "predecessor TEXT CHECK (predecessor IS NULL OR (" + _hex64.format(c="predecessor") + ")) " + _ref + ", "
            "state_hash TEXT NOT NULL CHECK (" + _hex64.format(c="state_hash") + ") " + _ref + ", "
            "momentum_hash TEXT NOT NULL CHECK (" + _hex64.format(c="momentum_hash") + ") " + _ref + ", "
            "bundle_hash TEXT CHECK (bundle_hash IS NULL OR (" + _hex64.format(c="bundle_hash") + ")) " + _ref + ", "
            "verified INTEGER NOT NULL CHECK (verified IN (0, 1)), "
            "origin TEXT NOT NULL CHECK (origin IN ('own','imported')), "
            "created_at REAL NOT NULL, UNIQUE (job_id, lineage, round));"
            "CREATE TRIGGER IF NOT EXISTS dacp_checkpoints_verify_only BEFORE UPDATE ON dacp_checkpoints "
            "WHEN NOT (OLD.verified = 0 AND NEW.verified = 1 AND " + _same(_ckpt_cols) + ") "
            "BEGIN SELECT RAISE(ABORT, 'a dacp checkpoint changes only by verified going 0 to 1'); END;"
            "CREATE TRIGGER IF NOT EXISTS dacp_checkpoints_no_delete BEFORE DELETE ON dacp_checkpoints "
            "BEGIN SELECT RAISE(ABORT, 'dacp_checkpoints rows are never deleted'); END;"
            "CREATE TRIGGER IF NOT EXISTS dacp_checkpoints_no_replace BEFORE INSERT ON dacp_checkpoints "
            "WHEN EXISTS (SELECT 1 FROM dacp_checkpoints WHERE checkpoint_hash = NEW.checkpoint_hash) "
            "OR EXISTS (SELECT 1 FROM dacp_checkpoints WHERE job_id = NEW.job_id AND lineage = NEW.lineage "
            "AND round = NEW.round) "
            "BEGIN SELECT RAISE(ABORT, 'dacp_checkpoints rows are never replaced'); END;"
            "CREATE TABLE IF NOT EXISTS dacp_spot_checks ("
            "job_id TEXT NOT NULL REFERENCES dacp_jobs(job_id) ON DELETE RESTRICT, "
            "lineage INTEGER NOT NULL CHECK (" + _int.format(c="lineage") + "), "
            "round INTEGER NOT NULL CHECK (" + _int.format(c="round") + "), "
            "slot INTEGER NOT NULL CHECK (" + _int.format(c="slot") + "), "
            "evaluator_delta TEXT NOT NULL CHECK (" + _hex64.format(c="evaluator_delta") + ") " + _ref + ", "
            "rel_l2_e6 INTEGER NOT NULL, verdict TEXT NOT NULL, "
            "PRIMARY KEY (job_id, lineage, round));"
            + _guard_triggers("dacp_spot_checks", (("job_id", "lineage", "round"),), "append-only")
            + "PRAGMA user_version=15;COMMIT;")
    if version < 16:     # An unavailable local spot check has no evaluator artifact or L2 measurement.
        _run_script(conn,
            "BEGIN;CREATE TABLE dacp_spot_checks_v16 ("
            "job_id TEXT NOT NULL REFERENCES dacp_jobs(job_id) ON DELETE RESTRICT, "
            "lineage INTEGER NOT NULL CHECK (typeof(lineage) = 'integer' AND lineage >= 0), "
            "round INTEGER NOT NULL CHECK (typeof(round) = 'integer' AND round >= 0), "
            "slot INTEGER NOT NULL CHECK (typeof(slot) = 'integer' AND slot >= 0), "
            "evaluator_delta TEXT CHECK (length(evaluator_delta) = 64 AND evaluator_delta NOT GLOB '*[^0-9a-f]*') "
            "REFERENCES artifacts(hash) ON DELETE RESTRICT, "
            "rel_l2_e6 INTEGER, verdict TEXT NOT NULL, "
            "CHECK ((evaluator_delta IS NULL) = (rel_l2_e6 IS NULL)), "
            "CHECK (evaluator_delta IS NOT NULL OR verdict = 'unavailable'), "
            "PRIMARY KEY (job_id, lineage, round));"
            "INSERT INTO dacp_spot_checks_v16(job_id,lineage,round,slot,evaluator_delta,rel_l2_e6,verdict) "
            "SELECT job_id,lineage,round,slot,evaluator_delta,rel_l2_e6,verdict FROM dacp_spot_checks;"
            "DROP TABLE dacp_spot_checks;"
            "ALTER TABLE dacp_spot_checks_v16 RENAME TO dacp_spot_checks;"
            + _guard_triggers("dacp_spot_checks", (("job_id", "lineage", "round"),), "append-only")
            + "PRAGMA user_version=16;COMMIT;")
