import os

from hera import compat


def test_probe_symlink_dotdot_probes_the_real_directory(tmp_path, monkeypatch):
    real = tmp_path / "volume"
    (real / "sub").mkdir(parents=True)
    here = tmp_path / "here"
    here.mkdir()
    (here / "link").symlink_to(real / "sub", target_is_directory=True)
    path = f"{here}/link/.."                       # the OS resolves this to ``real``
    assert os.path.samefile(path, real)
    seen = []
    original = compat.tempfile.mkstemp

    def spy(*a, **k):
        seen.append(k["dir"])
        return original(*a, **k)

    monkeypatch.setattr(compat.tempfile, "mkstemp", spy)
    compat.probe_case_sensitive(path)
    assert os.path.samefile(seen[0], real), f"probed {seen[0]}, not {real}"
