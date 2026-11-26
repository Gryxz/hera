"""docs/SETUP-MAC.md must match what setup-mac.sh and `hera doctor` really print (sessionB bug 8)."""
from pathlib import Path

from hera import doctor

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "SETUP-MAC.md").read_text(encoding="utf-8")


def _section(title: str) -> str:
    start = DOC.index(title)
    rest = DOC[start + len(title):]
    nxt = rest.find("\n## ")
    return rest if nxt < 0 else rest[:nxt]


def test_sample_doctor_output_uses_the_real_group_titles():
    good = _section("## 4.")
    titles = [t for _, t in doctor.GROUPS]
    assert "Worth a look (" in good and "Good (" in good
    assert all(t in titles for t in ("Worth a look", "Good"))
    assert "HERA is ready (" in good
    assert "\nOK   os" not in good  # the old flat format


def test_setup_wizard_note_sits_with_the_setup_run_and_names_mlx():
    assert "hera setup" not in _section("## 6.")
    good = _section("## 4.")
    assert "runs `hera setup`" in good
    assert "mlx_lm.server" in good and "8080" in good


def test_shortcut_line_has_no_back_to_back_parentheticals():
    shortcut = DOC[DOC.index("add a `hera` shortcut"):].split("\n\n")[0]
    assert ") (" not in shortcut
    assert "`n` is fine too, then use `~/hera/.venv/bin/hera status`." in shortcut


def test_banner_still_says_never_run_for_real_and_names_the_check_only_run():
    head = DOC.split("\n## ")[0].lower()
    assert "never run for real" in head  # pinned by tests/test_docs_paths.py
    assert "--check-only" in head
