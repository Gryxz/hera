"""Check a candidate verifier with independent, locally generated fixtures."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

from hera.sandbox import Limits, run


def check(candidate: Path) -> int:
    content = b"independent fixture\n"
    digest = hashlib.sha256(content).hexdigest()
    valid = json.dumps({"files": {"receipt.txt": digest}}).encode()
    oversized = b"x" * (1024 * 1024 + 1)
    cases = [
        ("valid", content, valid, True),
        ("missing", None, valid, False),
        ("truncated", content[:-1], valid, False),
        ("changed", b"X" + content[1:], valid, False),
        ("malformed manifest", content, b'{"files":', False),
        ("oversized file", oversized, json.dumps({"files": {"receipt.txt": hashlib.sha256(oversized).hexdigest()}}).encode(), False),
        ("duplicate key", content, f'{{"files":{{"receipt.txt":"{digest}","receipt.txt":"{digest}"}}}}'.encode(), False),
    ]
    passed = True
    for name, payload, manifest, expected in cases:
        with tempfile.TemporaryDirectory(prefix="hera-bundle-check-") as work:
            root = Path(work)
            (root / "manifest.json").write_bytes(manifest)
            if payload is not None:
                (root / "receipt.txt").write_bytes(payload)
            result = run([sys.executable, "-I", str(candidate), str(root)], cwd=root,
                         read_only=(candidate,), limits=Limits(wall_s=10, cpu_s=5, max_output_bytes=8192))
            operational = (result.mechanism != "none" and not result.timed_out and not result.truncated
                           and result.returncode is not None)
            ok = operational and (result.returncode == 0 if expected else result.returncode > 0)
            print(f"{'PASS' if ok else 'FAIL'} {name}")
            passed = passed and ok
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    raise SystemExit(check(args.candidate.resolve(strict=True)))
