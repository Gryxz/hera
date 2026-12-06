import json
import re
import sys
from collections import Counter

MAX_BYTES = 64 * 1024
WORD = re.compile(r"[A-Za-z]+")


def main() -> int:
    if len(sys.argv) != 2:
        return 1

    try:
        with open(sys.argv[1], "rb") as source:
            data = source.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return 1
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return 1

    counts = Counter(match.group().lower() for match in WORD.finditer(text))
    pairs = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    print(json.dumps(pairs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
