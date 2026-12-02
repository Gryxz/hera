import subprocess
import sys

from hera import cli


def test_bare_hera_prints_getting_started_instead_of_an_error(capsys):
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert "hera setup" in out and "hera doctor" in out and "START-HERE.md" in out


def test_cli_module_entry_point_prints_help():
    result = subprocess.run([sys.executable, "-m", "hera.cli", "--help"],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "usage: hera" in result.stdout and "dataset" in result.stdout
