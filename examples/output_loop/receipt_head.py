"""Maintain one editor-owned current delivery per local SQLite file."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from .verify_delivery import matches, TASKS


def _connect(store: Path, mode: str) -> sqlite3.Connection:
    return sqlite3.connect(store.absolute().as_uri() + "?mode=" + mode, uri=True)


def initialize(store: Path) -> None:
    fd, name = tempfile.mkstemp(prefix=".receipt-init-", dir=store.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "rb") as file:
            with closing(_connect(temporary, "rw")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE head (edition INTEGER, digest TEXT, parent TEXT)")
                db.execute("INSERT INTO head VALUES (0, NULL, NULL)")
            os.fsync(file.fileno())
        # Publish the complete SQLite file only if another editor has not won.
        os.link(temporary, store)
    finally:
        temporary.unlink()
    directory = os.open(store.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def current(store: Path) -> tuple[int, str | None]:
    with closing(_connect(store, "ro")) as db:
        edition, digest = db.execute("SELECT edition, digest FROM head").fetchone()
        return edition, digest


def advance(store: Path, edition: int, parent: str | None, digest: str) -> str:
    if edition < 0 or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid edition or receipt digest")
    with closing(_connect(store, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT edition, digest, parent FROM head").fetchone()
        if row[:2] == (edition, parent):
            db.execute("UPDATE head SET edition=?, digest=?, parent=?", (edition + 1, digest, parent))
            return "advanced"
        if row == (edition + 1, digest, parent):
            return "already"
        return "conflict"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("show")
    for action in ("advance", "check"):
        command = commands.add_parser(action)
        command.add_argument("directory", type=Path)
        command.add_argument("edition", type=int)
        command.add_argument("--task", choices=TASKS, default="bundle")
        if action == "advance":
            command.add_argument("parent", help="current digest, or - for initial edition")
            command.add_argument("digest", help="independently retained delivery receipt digest")
    args = parser.parse_args()
    if args.command == "init":
        initialize(args.store)
    elif args.command == "show":
        edition, digest = current(args.store)
        print(edition, digest or "-")
    elif args.command == "advance":
        if not matches(args.directory, args.task, args.digest):
            print("Delivery rejected")
            return 1
        result = advance(args.store, args.edition, None if args.parent == "-" else args.parent, args.digest)
        print(result)
        return int(result == "conflict")
    else:
        head = current(args.store)
        ok = (args.edition == head[0] and head[1] is not None
              and matches(args.directory, args.task, head[1]) and current(args.store) == head)
        print("Current delivery" if ok else "Delivery rejected")
        return int(not ok)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
