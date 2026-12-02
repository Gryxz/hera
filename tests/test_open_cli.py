"""Open bugs in hera.cli and hera.config (bug hunt). Each test fails on the current code."""
import json

import pytest

from hera import cli, config, paths
from hera.store import db


def _init_home(text: str):
    home = paths.ensure_layout()
    paths.config_path().write_text(text, encoding="utf-8")
    db.connect(paths.db_path()).close()
    return home


@pytest.mark.xfail(strict=True, reason="OPEN BUG CLI-1: hera report --since 0001-01-01 raises OverflowError from time.mktime (only ValueError is caught)")
def test_report_since_out_of_range_date_is_a_clean_error(hera_home, capsys):
    # time.mktime raises OverflowError (not ValueError) for year 1, which escapes the handler
    rc = cli.main(["report", "--since", "0001-01-01"])
    assert rc == 2


@pytest.mark.xfail(strict=True, reason="OPEN BUG CLI-2: hera jobs list --limit accepts any int; sqlite OverflowError tracebacks")
def test_jobs_list_huge_limit_is_a_clean_error(hera_home, capsys):
    db.connect(paths.db_path()).close()
    # argparse accepts any int; sqlite raises OverflowError binding it
    rc = cli.main(["jobs", "list", "--limit", str(10 ** 30)])
    assert rc == 2


def test_providers_check_with_broken_policy_toml_is_a_clean_error(hera_home, capsys):
    _init_home('[providers.p]\nkind = "openai_compat"\nurl = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
               'local = true\ntier = "local"\n')
    (paths.policy_dir()).mkdir(parents=True, exist_ok=True)
    (paths.policy_dir() / "policy.toml").write_text("this is [ not toml", encoding="utf-8")
    rc = cli.main(["providers", "check", "p"])
    assert rc == 2


def test_probe_api_with_broken_policy_toml_is_a_clean_error(hera_home, capsys, monkeypatch):
    monkeypatch.setenv("INVENTED_KEY_ENV", "invented-key-value")
    _init_home('[providers.p]\nkind = "openai_compat"\nurl = "https://llm.invalid/v1"\nmodel = "m"\n'
               'key_env = "INVENTED_KEY_ENV"\ntier = "default"\n')
    (paths.policy_dir()).mkdir(parents=True, exist_ok=True)
    (paths.policy_dir() / "policy.toml").write_text("this is [ not toml", encoding="utf-8")
    assert cli.main(["probe", "api", "p"]) == 2
    assert "policy.toml" in capsys.readouterr().err


@pytest.mark.xfail(strict=True, reason="OPEN BUG CLI-4: config.load accepts a TOML date/nan in prices.as_of/models but snapshot_bytes then crashes")
def test_snapshot_of_a_loadable_config_with_a_toml_date_does_not_crash(tmp_path):
    p = tmp_path / "hera.toml"
    p.write_text("[prices]\nas_of = 2026-11-14\n", encoding="utf-8")   # unquoted: a TOML date
    try:
        cfg = config.load(p)
    except ValueError:
        return                                  # refusing it at load time would also be fine
    json.loads(config.snapshot_bytes(cfg))


@pytest.mark.xfail(strict=True, reason="OPEN BUG CLI-5: config snapshot keeps provider URL userinfo/query credentials verbatim")
def test_snapshot_does_not_keep_credentials_in_provider_url(tmp_path):
    p = tmp_path / "hera.toml"
    p.write_text('[providers.p]\nkind = "openai_compat"\n'
                 'url = "https://alice:hunter2secret@llm.example.com/v1?api_key=sk-LEAKME"\n'
                 'model = "m"\nkey_env = "K"\n', encoding="utf-8")
    snap = config.snapshot_bytes(config.load(p)).decode()
    assert "hunter2secret" not in snap and "sk-LEAKME" not in snap


@pytest.mark.xfail(strict=True, reason="OPEN BUG CLI-6: providers local/send_store_false use bool(); the string false is read as true")
@pytest.mark.parametrize("key", ["local", "send_store_false"])
def test_string_false_is_not_read_as_true(tmp_path, key):
    p = tmp_path / "hera.toml"
    p.write_text(f'[providers.p]\nkind = "openai_compat"\nurl = "http://127.0.0.1:8000/v1"\n'
                 f'model = "m"\n{key} = "false"\n', encoding="utf-8")
    try:
        spec = config.load(p).providers["p"]
    except ValueError:
        return                                  # refusing a non-boolean is the fix
    assert getattr(spec, key) is False
