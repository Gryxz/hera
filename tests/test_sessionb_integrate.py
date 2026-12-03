"""Session B: the cross-file edits the per-file fixers deferred (setup-linux always installs pytest, a doctor
row for pytest, the real host port in `hera host check`, the runtime that is named, the one exercised
dialect, a context-limit refusal is never resent, a [providers.strong] without the strong tier is refused,
clamped usage counts, `verify --no-hidden` never exits 0, and the wizard's `hera init` step). Invented data;
nothing here opens a non-loopback connection or starts a model host."""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import pytest

from hera import cli, doctor, paths, runtimes
from hera.capability import Runtime
from hera.store import db

ROOT = Path(__file__).resolve().parents[1]


# ---- 26: setup-linux.sh always installs pytest; doctor names a missing pytest ----------------------------
def test_setup_linux_always_installs_the_dev_extra():
    text = (ROOT / "scripts" / "setup-linux.sh").read_text(encoding="utf-8")
    assert 'target="${REPO}[dev]"' in text
    assert 'DEV=1' not in text and '"$DEV"' not in text
    assert "--dev) ;;" in text


def test_doctor_warns_when_pytest_is_not_importable(monkeypatch):
    import importlib.util
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None if name == "pytest" else real(name, *a, **k))
    c = doctor.check_pytest()
    assert c.id == "pytest" and c.status == doctor.WARN
    assert "default adapter" in c.summary and "pip install 'pytest>=8'" in c.fix


def test_doctor_pytest_ok_names_the_version():
    c = doctor.check_pytest()
    assert c.status == doctor.OK and pytest.__version__ in c.summary
    assert "pytest" in [x.id for x in doctor.collect()]


def test_cli_knows_when_pytest_is_missing(monkeypatch):
    import importlib.util
    assert cli._pytest_missing() is False
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None)
    assert cli._pytest_missing() is True


# ---- 11: `hera host check` names the real host port and where local providers point ---------------------
def test_host_check_names_the_real_port_and_the_local_provider_origins(hera_home, capsys):
    db.connect(paths.db_path()).close()
    (hera_home / "hera.toml").write_text(
        '[local_model]\nruntime = "external"\nport = 8091\nmodel = "m"\n\n'
        '[providers.mine]\nkind = "openai_compat"\nlocal = true\ntier = "local"\nmodel = "m"\n'
        'url = "http://127.0.0.1:8080/v1/chat/completions"\n', encoding="utf-8")
    assert cli.main(["host", "check"]) == 2
    err = capsys.readouterr().err
    assert "points at the model host's http://127.0.0.1:8091" in err
    assert "http://127.0.0.1:8080" in err and "/v1/chat/completions" not in err     # origins only
    assert "<[local_model].port>" not in err


# ---- 29: the runtime named is the program the supervisor launches -------------------------------------------
def test_installed_names_the_launched_executable_when_both_are_found():
    port = runtimes.BY_ID["mlx"]
    rec = SimpleNamespace(runtimes=(Runtime("mlx_lm", "mlx_lm", "0.30"), Runtime("mlx_lm", "mlx_lm.server", "0.30")))
    ok, why = runtimes._installed(port, rec)
    assert ok is True and "mlx_lm.server" in why


def test_mlx_quirk_says_the_executable_on_path_counts():
    text = " ".join(runtimes.BY_ID["mlx"].quirks)
    assert "mlx_lm.server executable is on PATH" in text and "must also be on PATH" not in text


# ---- 30: only mlx_lm says it was exercised against the real service ----------------------------------------
def test_only_mlx_lm_is_marked_exercised():
    from hera.providers import dialects
    assert dialects.MLX_LM.exercised.startswith("2026-11-24")
    assert [d.name for d in dialects.BUILTIN.values() if d.exercised] == ["mlx_lm"]


@pytest.mark.parametrize("name, words", [("mlx_lm", "exercised against the real service: 2026-11-24"),
                                         ("llamacpp", "never exercised against the real service")])
def test_providers_check_banner_follows_the_dialect(name, words):
    from hera.providers.dialects import get_dialect
    spec = SimpleNamespace(dialect=name, url="http://127.0.0.1:8080/v1/chat/completions", kind="openai_compat",
                           extra_headers={})
    out = io.StringIO()
    with redirect_stdout(out):
        try:
            cli._print_dialect_notes(spec, get_dialect(name), "127.0.0.1")
        except AttributeError:          # a spec field the stub lacks after the banner: the banner is printed first
            pass
    assert words in out.getvalue()


# ---- 33: a prompt the context limit refused is not resent and ends as a context budget ------------------------
def test_a_context_limit_refusal_is_sent_once_and_ends_as_context_budget(conn, toy, monkeypatch):
    from hera.agent import loop
    from hera.providers.base import ProviderError

    class Refusing:
        tier, name = "local", "local-llm"

        def __init__(self):
            self.calls = 0

        def complete(self, *a, **k):
            self.calls += 1
            raise ProviderError("the prompt is larger than the local model's context limit", kind="context_length")

    p = Refusing()
    with pytest.raises(ProviderError):
        loop._complete(p, [], (), 100, "t", "implement")
    assert p.calls == 1


def test_run_attempt_reports_a_context_limit_refusal_as_context_budget(conn, toy):
    from hera.providers.base import ProviderError
    from scripted_llm import Env, ScriptedLLM, step

    llm = ScriptedLLM("openai", [step("Look.", ("list_files", {"path": "."}))], None)
    try:
        env = Env(conn, llm, toy.repo.new_candidate("cand1"))
        inner = env.provider
        count = {"n": 0}

        class Refusing:
            def __getattr__(self, name):
                return getattr(inner, name)

            def complete(self, *a, **k):
                count["n"] += 1
                raise ProviderError("does not fit the local model's context cap", kind="context_length")
        env.provider = Refusing()
        res = env.run()
    finally:
        llm.close()
    assert res.status == "out_of_turns" and res.reason == "context budget" and count["n"] == 1
    assert llm.requests == []


# ---- 37: [providers.strong] without tier "strong" is refused with the reason ----------------------------------
def test_a_strong_provider_without_the_strong_tier_is_refused(conn):
    from hera.config import Budget, Config, ProviderSpec, TierPrice
    from hera.ledger import Ledger
    from hera.privacy.gateway import Gateway
    from hera.privacy.grants import GrantStore
    from hera.privacy.labels import LabelStore
    from hera.providers import build_providers
    prices = {"default": TierPrice(2.0, 10.0), "strong": TierPrice(5.0, 25.0), "local": TierPrice(0.0, 0.0)}
    kw = dict(kind="anthropic", url="https://api.anthropic.com/v1/messages", model="m", key_env="K")

    def build(**extra):
        cfg = Config(Budget(), prices, "", {}, {}, {"strong": ProviderSpec(name="strong", **kw, **extra)})
        gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
        return gw, build_providers(cfg, gw, Ledger(conn, Budget(), prices), {"K": "invented-key"})
    gw, ps = build()
    assert "strong" not in ps and 'tier = "strong"' in ps.absent["strong"]
    assert "strong" not in gw.destinations
    gw, ps = build(tier="strong")
    assert "strong" in ps and "strong" not in ps.absent


# ---- 40: a huge claimed usage count is clamped at the source ----------------------------------------------------
@pytest.mark.parametrize("v, want", [("9" * 40, 2 ** 53), (10 ** 30, 2 ** 53), (1e300, 2 ** 53), ("12", 12), (7, 7)])
def test_usage_counts_are_clamped(v, want):
    from hera.providers.normalise import _num
    assert _num(v) == want


# ---- 24: `verify --no-hidden` never exits 0 ----------------------------------------------------------------------
def test_no_hidden_never_exits_zero(toy, hera_home, capsys):
    from hera.oracle.checkstore import freeze
    from toyrepo import CANDIDATES, CHECK_FILES, CHECKS, REQUIREMENTS
    conn = db.connect(paths.db_path())
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    good = toy.candidate(CANDIDATES["correct"])
    conn.close()
    base = ["verify", "--task", "toy", "--checkset", cs.hash, "--allow-unsandboxed", "--commit", good]
    assert cli.main([*base, "--no-hidden"]) == 3
    assert "verdict: PASS (visible checks only)" in capsys.readouterr().out
    assert cli.main(base) == 0


# ---- 17: the wizard says `hera init` is next on a fresh HERA_HOME --------------------------------------------------
from test_setup_wizard import closed_port, fake_server, home, ports, setup  # noqa: E402,F401  (fixtures)


def test_wizard_on_a_fresh_home_says_hera_init_is_next(home, monkeypatch, capsys, fake_server):
    ports(monkeypatch, (closed_port(), "Ollama", "ollama"), (fake_server, "LM Studio", "openai_generic"))
    code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "fake-9b"])
    res = json.loads(out)
    assert code == 0 and res["written"] and res["next"] == "hera init"
    code, out, err = setup(monkeypatch, capsys, ["--ai", "local", "--model", "fake-9b", "--overwrite"])
    assert code == 0 and "Next: run `hera init` (it keeps this hera.toml)" in out + err


def test_wizard_with_a_store_has_no_init_step(home, monkeypatch, capsys, fake_server):
    paths.ensure_layout()
    db.connect(paths.db_path()).close()
    ports(monkeypatch, (fake_server, "LM Studio", "openai_generic"))
    code, out, err = setup(monkeypatch, capsys, ["--json", "--ai", "local", "--model", "fake-9b"])
    res = json.loads(out)
    assert code == 0 and "next" not in res
