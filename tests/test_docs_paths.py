"""Every setup script path named in the setup docs must exist."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = [ROOT / "START-HERE.md", *sorted((ROOT / "docs").glob("SETUP-*.md"))]
PATH_RE = re.compile(r"(?<![\w-])((?:scripts/[A-Za-z0-9_.-]+)|Setup-Windows\.cmd)")


def test_setup_docs_exist():
    names = {d.name for d in DOCS}
    assert {"START-HERE.md", "SETUP-MAC.md", "SETUP-LINUX.md", "SETUP-WINDOWS.md"} <= names


def test_every_script_path_named_in_the_docs_exists():
    seen = 0
    for doc in DOCS:
        for m in PATH_RE.finditer(doc.read_text(encoding="utf-8")):
            seen += 1
            assert (ROOT / m.group(1)).exists(), f"{doc.name} names {m.group(1)}, which does not exist"
    assert seen >= 10


def test_every_setup_doc_says_it_was_never_run_for_real():
    for doc in DOCS:
        assert "never run for real" in doc.read_text(encoding="utf-8").lower(), doc.name
