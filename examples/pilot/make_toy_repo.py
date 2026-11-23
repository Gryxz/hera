"""Build the toy project of the pilot example as a small git repository (no network, no model).

    python make_toy_repo.py DIRECTORY

DIRECTORY must not exist yet. The result is a repository with one commit on branch `main`:

    textkit.py              one finished function, word_count; the task is to add slugify
    tests/test_textkit.py   the project's own test of word_count (HERA runs it to catch regressions)
    README.md               one line

It is invented content, standing in for "a small public repository". Needs only Python and git.
"""
import subprocess
import sys
from pathlib import Path

FILES = {
    "textkit.py": '"""textkit: tiny text helpers (invented example project)."""\n\n\n'
                  "def word_count(text):\n    return len(text.split())\n",
    "tests/test_textkit.py": "from textkit import word_count\n\n\n"
                             "def test_word_count():\n    assert word_count('a b  c') == 3\n",
    "README.md": "# textkit\n\nTiny text helpers. Invented example for the HERA pilot kit.\n",
}


def git(cwd, *args):
    cmd = ["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
           "-c", "commit.gpgsign=false", *args]
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        sys.exit(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    target = Path(argv[1])
    if target.exists():
        sys.exit(f"{target} already exists; pick a new directory")
    target.mkdir(parents=True)
    git(target, "init", "-q", "-b", "main")
    for rel, text in FILES.items():
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(target, "add", "-A")
    git(target, "commit", "-q", "-m", "base: textkit with word_count")
    print(f"toy repository ready: {target.resolve()}")
    print(f"base commit: {git(target, 'rev-parse', 'HEAD')}")


if __name__ == "__main__":
    main(sys.argv)
