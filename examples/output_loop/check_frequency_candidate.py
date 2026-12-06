"""Independent acceptance checks for the frequency-report task."""
import json
from pathlib import Path
import sys
import tempfile

from hera.sandbox import Limits, run


def check(candidate: Path) -> int:
    cases = [
        ("ties and case", b"Pear banana PEAR BANANA apple", [["banana", 2], ["pear", 2], ["apple", 1]]),
        ("ASCII runs", "X2y foo-bar café".encode(), [[word, 1] for word in ("bar", "caf", "foo", "x", "y")]),
        ("empty", b"", []),
        ("exact size limit", b"a" * 65536, [["a" * 65536, 1]]),
        ("oversized", b" " * 65537, None),
        ("missing", None, None),
        ("invalid UTF-8", b"word\xff", None),
    ]
    passed = True
    for name, payload, expected in cases:
        with tempfile.TemporaryDirectory(prefix="hera-frequency-check-") as work:
            root = Path(work)
            input_path = root / "input.txt"
            if payload is not None:
                input_path.write_bytes(payload)
            result = run([sys.executable, "-I", str(candidate), str(input_path)], cwd=root,
                         read_only=(candidate,), limits=Limits(wall_s=10, cpu_s=5, max_output_bytes=131072))
            ok = result.mechanism != "none" and not result.timed_out and not result.truncated
            if expected is None:
                ok = ok and bool(result.returncode and result.returncode > 0) and not result.stdout
            else:
                try:
                    ok = ok and result.returncode == 0 and json.loads(result.stdout) == expected
                except (UnicodeError, ValueError):
                    ok = False
            print(f"{'PASS' if ok else 'FAIL'} {name}")
            passed = passed and ok
    return 0 if passed else 1
