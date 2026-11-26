"""Session B fix 17 (wizard side): `hera setup` on a fresh HERA_HOME names `hera init` as the next step.
Cloud path only, so nothing is probed; invented model name, no key."""
import json

from hera import cli, paths, setup_wizard


def _setup(monkeypatch, capsys, argv):
    monkeypatch.setattr(setup_wizard, "_stdin_is_tty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(AssertionError("prompted")))
    code = cli.main(["setup", *argv])
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_setup_on_a_fresh_home_says_run_init_next(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    code, out, _ = _setup(monkeypatch, capsys, ["--json", "--ai", "cloud", "--provider", "openrouter",
                                                "--model", "some-model-1"])
    res = json.loads(out)
    assert code == 0, res
    assert res["next"] == "hera init"
    assert paths.config_path().exists() and not paths.db_path().exists()
    code, out, _ = _setup(monkeypatch, capsys, ["--ai", "cloud", "--provider", "openrouter",
                                                "--model", "some-model-1", "--overwrite"])
    assert code == 0 and "Next: run `hera init` (it keeps this hera.toml)" in out


def test_setup_after_init_has_no_init_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    assert cli.main(["init"]) == 0
    capsys.readouterr()
    code, out, _ = _setup(monkeypatch, capsys, ["--json", "--ai", "cloud", "--provider", "openrouter",
                                                "--model", "some-model-1", "--overwrite"])
    res = json.loads(out)
    assert code == 0, res
    assert "next" not in res
    # and then the CLI's not-ready message would not fire: providers list works
    assert cli.main(["providers", "list"]) == 0
