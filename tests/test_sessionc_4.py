"""Bug 8 (Session B): docs/SETUP-MAC.md matches what setup-mac.sh / hera doctor print, and the
setup wizard's no-server text names the port-8080 server too."""
from pathlib import Path

from hera import compat, doctor, setup_wizard

DOC = (Path(__file__).resolve().parents[1] / "docs" / "SETUP-MAC.md").read_text(encoding="utf-8")


def _section(title: str) -> str:
    start = DOC.index(title)
    nxt = DOC.find("\n## ", start + 1)
    return DOC[start:nxt if nxt != -1 else None]


def test_doc_banner_no_longer_claims_never_run():
    head = DOC[:600]
    assert "Never run for real" not in head
    assert "never on a real Mac by the authors" not in head
    assert "--check-only" in head and "hera doctor --report" in head


def test_doc_sample_uses_the_grouped_doctor_format():
    for _, title in doctor.GROUPS[1:]:                       # "Worth a look", "Good"
        assert f"\n{title} (" in DOC
    assert "\nOK   os ..." not in DOC                       # old flat format
    assert "ready: 0 FAIL, 2 WARN (...)" in DOC
    assert "HERA is ready (2 worth a look)" in DOC
    assert doctor.verdict([doctor.Check("x", doctor.WARN, "s")] * 2) == "HERA is ready (2 worth a look)"


def test_wizard_note_sits_in_the_setup_flow_and_names_mlx():
    note = "it runs `hera setup` to connect your local model"
    assert note not in _section("## 6. Updating")
    assert DOC.count(note) == 1
    para = DOC[DOC.index(note):DOC.index(note) + 250]
    assert "mlx_lm.server" in para and "8080" in para


def test_doc_shortcut_line_has_no_back_to_back_parentheticals():
    assert ") (then use" not in DOC


def test_nothing_found_names_mlx_on_apple_silicon(monkeypatch):
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: True)
    text = setup_wizard._nothing_found([11434, 1234, 8080])
    assert "mlx_lm.server" in text and "port 8080" in text
    assert "Ollama" in text and "LM Studio" in text and text.endswith("Nothing was written.")


def test_nothing_found_names_llama_cpp_elsewhere(monkeypatch):
    monkeypatch.setattr(compat, "is_apple_silicon", lambda: False)
    text = setup_wizard._nothing_found([11434, 1234, 8080])
    assert "llama-server" in text and "mlx_lm" not in text
