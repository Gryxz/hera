"""Check a candidate verifier with independent, locally generated fixtures."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile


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
            try:
                result = subprocess.run([sys.executable, "-I", str(candidate), str(root)], cwd=root,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            except subprocess.TimeoutExpired:
                print(f"FAIL {name}: timed out")
                passed = False
                continue
            ok = result.returncode == 0 if expected else result.returncode > 0
            print(f"{'PASS' if ok else 'FAIL'} {name}")
            passed = passed and ok
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    raise SystemExit(check(args.candidate.resolve(strict=True)))
