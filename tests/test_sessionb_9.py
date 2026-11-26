"""README status lines must agree with the tree and with START-HERE.md (sessionB #30).

The README claimed 1906 tests and that no real model had ever been called, while
START-HERE.md and docs/AGENT.md record the first real local run (mlx_lm.server,
2026-11-24). The fix must stay narrow: one local run, no hosted provider yet.
"""
import re
from pathlib import Path

README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")


def test_readme_no_stale_test_count():
    assert "1906" not in README
    # The rounded count is kept, plus a pointer to the exact one so it cannot silently drift.
    assert "about 4,600" not in README
    assert re.search(r"about \d,\d00 tests", README)
    assert README.count("pytest --collect-only -q") >= 2


def test_readme_records_the_first_real_local_run():
    assert "Nothing here has called a real model" not in README
    assert "No real provider call has been made yet" not in README
    assert "Nothing has met a real model yet" not in README
    assert "2026-11-24" in README
    assert "mlx_lm" in README


def test_readme_claim_stays_narrow():
    # The one real run was local; the README must still say no hosted provider has been called.
    assert "no hosted provider has been called yet" in README.lower()
    # The Mac memory measurement (S5) is not claimed as done.
    assert "memory measurement" in README
