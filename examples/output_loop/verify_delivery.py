"""Check a saved delivery against an independently retained results digest."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import stat

from .assemble_bundle import CAP, TASKS, unique_keys


def _read_regular(root: int, *parts: str) -> bytes:
    with ExitStack() as stack:
        for directory in parts[:-1]:
            root = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            stack.callback(os.close, root)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("expected regular file")
            data = stream.read(CAP + 1)
            if len(data) > CAP:
                raise ValueError("oversized delivery file")
            return data


def matches(directory: Path, task: str, trusted_digest: str) -> bool:
    filename, _ = TASKS[task]
    items = {
        "source_envelope_sha256": ("source.raw.json",),
        "transformation_sha256": ("qwen.raw.json",),
        "direct_sha256": ("direct", filename),
        "artifact_sha256": ("assembled", filename),
    }
    try:
        root = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            receipt = _read_regular(root, "results.json")
            if hashlib.sha256(receipt).hexdigest() != trusted_digest:
                return False
            report = json.loads(receipt, object_pairs_hook=unique_keys)
            return (isinstance(report, dict)
                    and report.get("direct_ok") is True and report.get("assembled_ok") is True
                    and all(report.get(field) == hashlib.sha256(_read_regular(root, *parts)).hexdigest()
                            for field, parts in items.items()))
        finally:
            os.close(root)
    except (OSError, ValueError, RecursionError):
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("trusted_digest")
    parser.add_argument("--task", choices=TASKS, default="bundle")
    args = parser.parse_args()
    ok = matches(args.directory, args.task, args.trusted_digest)
    print("Delivery verified" if ok else "Delivery rejected")
    raise SystemExit(0 if ok else 1)
