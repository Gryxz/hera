from hera import cli


def test_bare_hera_prints_getting_started_instead_of_an_error(capsys):
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert "hera setup" in out and "hera doctor" in out and "START-HERE.md" in out
