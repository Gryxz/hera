"""DR-CLI-PROVIDERS ticket P1: provider kind `cli`, its settings, `paths.cli_dir`, the CLI state file,
and the registry's static checks (a `cli` provider is always absent in this version)."""
import json
import os
import stat
from pathlib import Path

import pytest

from hera import config, paths
from hera.config import Budget, Config, ProviderSpec, TierPrice
from hera.ledger import Ledger
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.providers import build_providers
from hera.providers import cli_state as cs
from hera.providers.registry import CLI_NOT_BUILT, cli_problem

ROOT = Path(__file__).resolve().parents[1]
SHA = "ab" * 32
SHA2 = "cd" * 32
PRICES = {"default": TierPrice(2.0, 10.0), "subscription": TierPrice(3.0, 15.0), "free": TierPrice(0.0, 0.0),
          "half": TierPrice(1.0, 0.0), "strong": TierPrice(8.0, 40.0), "local": TierPrice(0.0, 0.0)}
GOOD = dict(kind="cli", vendor="claude", model="claude-sonnet-4-5", tier="subscription", binary_sha256=SHA)


def load(tmp_path, body: str) -> Config:
    p = tmp_path / "c.toml"
    p.write_text(body)
    return config.load(p)


# ---- configuration --------------------------------------------------------------------------------
def test_a_cli_provider_loads_with_its_own_settings(tmp_path):
    c = load(tmp_path, f"""
[providers.fallback]
kind = "cli"
vendor = "claude"
model = "m-1"
tier = "subscription"
binary_sha256 = "{SHA}"
max_calls_per_hour = 20
max_calls_per_day = 100
timeout_s = 120
""")
    s = c.providers["fallback"]
    assert (s.kind, s.vendor, s.model, s.tier, s.binary_sha256) == ("cli", "claude", "m-1", "subscription", SHA)
    assert (s.max_calls_per_hour, s.max_calls_per_day, s.timeout_s) == (20, 100, 120.0)
    assert (s.url, s.key_env, s.extra_headers, s.local) == ("", "", {}, False)


def test_cli_settings_default_to_empty_and_unset(tmp_path):
    s = load(tmp_path, '[providers.fallback]\nkind = "cli"\n').providers["fallback"]
    assert (s.vendor, s.binary_sha256, s.max_calls_per_hour, s.max_calls_per_day) == ("", "", None, None)
    plain = ProviderSpec(name="p", kind="anthropic")
    assert (plain.vendor, plain.binary_sha256, plain.max_calls_per_hour,
            plain.max_calls_per_day) == ("", "", None, None)


@pytest.mark.parametrize("key,value", [("vendor", '"claude"'), ("binary_sha256", f'"{SHA}"'),
                                       ("max_calls_per_hour", "5"), ("max_calls_per_day", "5")])
def test_cli_settings_are_refused_on_other_kinds(tmp_path, key, value):
    with pytest.raises(ValueError, match=f"{key} only apply to kind"):
        load(tmp_path, f'[providers.p]\nkind = "anthropic"\nmodel = "m"\n{key} = {value}\n')


@pytest.mark.parametrize("line,msg", [
    ('binary_sha256 = "abc"', "binary_sha256 must be 64 lowercase"),
    (f'binary_sha256 = "{SHA.upper()}"', "binary_sha256 must be 64 lowercase"),
    (f'binary_sha256 = "{SHA[:-1]}g"', "binary_sha256 must be 64 lowercase"),
    ("binary_sha256 = 5", "binary_sha256 must be a string"),
    ("vendor = 1", "vendor must be a string"),
    ("max_calls_per_hour = 0", "max_calls_per_hour must be an integer of at least 1"),
    ("max_calls_per_hour = -3", "max_calls_per_hour must be an integer of at least 1"),
    ("max_calls_per_day = 1.5", "max_calls_per_day must be an integer of at least 1"),
    ("max_calls_per_day = true", "max_calls_per_day must be an integer of at least 1"),
    ('max_calls_per_day = "10"', "max_calls_per_day must be an integer of at least 1"),
    ("api_key = 1", "unknown setting"),
])
def test_malformed_cli_settings_fail_at_load(tmp_path, line, msg):
    with pytest.raises(ValueError, match=msg):
        load(tmp_path, f'[providers.fallback]\nkind = "cli"\n{line}\n')


def test_an_unknown_kind_still_fails_and_names_cli(tmp_path):
    with pytest.raises(ValueError, match="kind must be one of anthropic, openai_compat, grok, cli"):
        load(tmp_path, '[providers.p]\nkind = "shell"\n')


def test_the_snapshot_carries_cli_settings_and_leaves_other_kinds_unchanged():
    other = ProviderSpec(name="d", kind="anthropic", url="https://x.example.invalid/v1/messages", model="m")
    before = config.snapshot_dict(Config(Budget(), PRICES, "", {}, {}, {"d": other}))["providers"]["d"]
    assert not {"vendor", "binary_sha256", "max_calls_per_hour", "max_calls_per_day"} & set(before)
    snap = config.snapshot_dict(Config(Budget(), PRICES, "", {}, {},
                                       {"d": other, "fallback": ProviderSpec(name="fallback", **GOOD,
                                                                             max_calls_per_day=40)}))
    assert snap["providers"]["d"] == before
    f = snap["providers"]["fallback"]
    assert (f["kind"], f["vendor"], f["binary_sha256"], f["max_calls_per_hour"], f["max_calls_per_day"]) == \
        ("cli", "claude", SHA, None, 40)
    json.loads(config.snapshot_bytes(Config(Budget(), PRICES, "", {}, {}, {"f": ProviderSpec(name="f", **GOOD)})))


def test_the_example_configuration_documents_kind_cli_and_still_loads_with_it_uncommented(tmp_path):
    text = (ROOT / "config" / "hera.example.toml").read_text()
    assert 'kind = "cli"' in text and "binary_sha256" in text and "NOT AVAILABLE IN THIS VERSION" in text
    assert list(config.load(ROOT / "config" / "hera.example.toml").providers) == ["default"]
    lines = text.splitlines()
    start = lines.index("# [prices.tiers.subscription]")
    block = [ln[2:].split("#")[0] for ln in lines[start:start + 12] if ln.startswith("# ")]
    c = load(tmp_path, "\n".join(block) + "\n")
    s = c.providers["fallback"]
    assert (s.kind, s.vendor, s.tier) == ("cli", "claude", "subscription")
    assert c.prices["subscription"].input > 0 and c.prices["subscription"].output > 0
    # with a model and a pin it passes every static check, and is still not built in this version
    assert cli_problem("fallback", ProviderSpec(name="fallback", kind="cli", vendor=s.vendor, model="m",
                                                tier=s.tier, binary_sha256=SHA), {}, c.prices) == ""


# ---- paths ----------------------------------------------------------------------------------------
def test_cli_paths_derive_from_hera_home_and_are_not_created_by_the_layout(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    assert paths.cli_dir() == tmp_path / "h" / "cli"
    assert paths.cli_state_path() == tmp_path / "h" / "state" / "cli-state.json"
    paths.ensure_layout()
    assert not paths.cli_dir().exists() and not paths.cli_state_path().exists()


# ---- registry: static checks ----------------------------------------------------------------------
@pytest.fixture
def parts(conn):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
    return gw, Ledger(conn, Budget(), PRICES)


def build(parts, env=None, **specs):
    gw, ledger = parts
    cfg = Config(Budget(), PRICES, "", {}, {}, {n: ProviderSpec(name=n, **kw) for n, kw in specs.items()})
    return build_providers(cfg, gw, ledger, env or {})


def test_a_valid_cli_provider_is_absent_as_not_available_in_this_version(parts):
    out = build(parts, fallback=GOOD)
    assert "fallback" not in out
    assert out.absent["fallback"] == CLI_NOT_BUILT and "not available in this version" in CLI_NOT_BUILT
    assert not any(n.startswith("cli") or n == "fallback" for n in parts[0].destinations)


def test_a_cli_provider_does_not_stop_the_others(parts):
    out = build(parts, {"K": "v"}, fallback=dict(GOOD, vendor="nope"),
                default=dict(kind="anthropic", url="https://x.example.invalid/v1/messages", model="m",
                             key_env="K", tier="default"))
    assert "default" in out and "fallback" in out.absent and "default" not in out.absent


@pytest.mark.parametrize("name", ["default", "default_alt", "strong", "local"])
def test_a_cli_provider_named_after_a_reserved_role_is_refused(parts, name):
    out = build(parts, **{name: GOOD})
    assert name not in out and "reserved role name" in out.absent[name]


@pytest.mark.parametrize("name", ["Fallback", "a/b", "..", "-x", "x" * 33, "a.b", ""])
def test_a_cli_provider_name_must_be_safe_as_a_folder_name(parts, name):
    out = build(parts, **{name: GOOD})
    assert "lowercase letters" in out.absent[name]


@pytest.mark.parametrize("extra,word", [
    (dict(key_env="ANTHROPIC_API_KEY"), "key_env"), (dict(url="https://api.anthropic.com/v1/messages"), "url"),
    (dict(extra_headers={"x": "y"}), "extra_headers"), (dict(local=True), "local"),
    (dict(dialect="openai"), "dialect"), (dict(send_store_false=True), "send_store_false")])
def test_api_settings_on_a_cli_provider_make_it_absent(parts, extra, word):
    out = build(parts, {"ANTHROPIC_API_KEY": "sk-invented-cli-config-0001"}, fallback=dict(GOOD, **extra))
    why = out.absent["fallback"]
    assert word in why and "must not be set on a cli provider" in why
    assert "sk-invented" not in why and "api.anthropic.com" not in why


@pytest.mark.parametrize("vendor,phrase", [("", "unknown vendor"), ("gemini", "unknown vendor"),
                                           ("codex", "disabled"), ("kimi", "disabled")])
def test_only_a_known_and_enabled_vendor_passes(parts, vendor, phrase):
    why = build(parts, fallback=dict(GOOD, vendor=vendor)).absent["fallback"]
    assert phrase in why


def test_an_unknown_vendor_value_is_not_repeated(parts):
    why = build(parts, fallback=dict(GOOD, vendor="sk-ant-oat01-invented")).absent["fallback"]
    assert "sk-ant" not in why


@pytest.mark.parametrize("model,phrase", [("", "no model id"), ("a b", "model id must be"),
                                          ("x" * 65, "model id must be"), ("m;rm", "model id must be"),
                                          ("--tools", "model id must be"), ("-x", "model id must be"),
                                          ("claude-opus-4:1.0_x", ""), ("x" * 64, "")])
def test_the_model_id_is_checked(parts, model, phrase):
    why = build(parts, fallback=dict(GOOD, model=model)).absent["fallback"]
    if phrase:
        assert phrase in why
    else:
        assert why == CLI_NOT_BUILT


@pytest.mark.parametrize("tier,phrase", [("local", "cannot have tier 'local'"), ("strong", "cannot have tier 'strong'"),
                                         ("free", "zero price"), ("half", "zero price"),
                                         ("nope", "has no price")])
def test_the_tier_needs_a_non_zero_shadow_price(parts, tier, phrase):
    assert phrase in build(parts, fallback=dict(GOOD, tier=tier)).absent["fallback"]


def test_call_caps_may_only_lower_the_defaults(parts):
    assert build(parts, fallback=dict(GOOD, max_calls_per_hour=90, max_calls_per_day=300)).absent["fallback"] \
        == CLI_NOT_BUILT
    assert "only lower" in build(parts, fallback=dict(GOOD, max_calls_per_hour=91)).absent["fallback"]
    assert "only lower" in build(parts, fallback=dict(GOOD, max_calls_per_day=301)).absent["fallback"]


def test_an_unapproved_cli_provider_says_how_to_approve_it(parts):
    assert "hera cli approve fallback" in build(parts, fallback=dict(GOOD, binary_sha256="")).absent["fallback"]


@pytest.mark.parametrize("value", ["rust", "RUST", " rust "])
def test_the_rust_gateway_makes_a_cli_provider_absent(parts, value):
    assert "HERA_GATEWAY=rust" in build(parts, {"HERA_GATEWAY": value}, fallback=GOOD).absent["fallback"]
    assert build(parts, {"HERA_GATEWAY": "auto"}, fallback=GOOD).absent["fallback"] == CLI_NOT_BUILT


def test_the_registry_looks_at_nothing_on_disk_for_a_cli_provider(parts, tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    build(parts, fallback=GOOD)
    assert not (tmp_path / "h").exists()


# ---- state file -----------------------------------------------------------------------------------
def test_no_state_file_is_an_empty_state(tmp_path):
    assert cs.load(tmp_path / "none.json") == cs.CliState()


def test_the_state_round_trips_and_is_written_private(tmp_path):
    p = tmp_path / "state" / "cli-state.json"
    s = cs.set_cooldown(cs.CliState(), "fallback", 1000)
    s = cs.set_sign_in_ends(cs.record_ok(s, "fallback", 50), "fallback", "2027-01-31")
    s = cs.mark_nonconformant(s, SHA, "tool_event")
    s = cs.record_upload_trip(s, SHA2, 10)
    cs.save(s, p)
    assert cs.load(p) == s
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert [x.name for x in p.parent.iterdir()] == ["cli-state.json"]     # no temporary file left
    doc = json.loads(p.read_text())
    assert doc["format"] == cs.FORMAT and doc["providers"]["fallback"]["cooldown_until"] == 1000


def test_the_default_state_path_is_under_hera_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    cs.save(cs.set_sign_in_needed(cs.CliState(), "fallback"), None)
    assert paths.cli_state_path().exists() and cs.load().providers["fallback"].sign_in_needed


@pytest.mark.parametrize("content", [
    b"not json", b"[]", b'{"format":"other"}',
    b'{"format":"hera-cli-state/1","providers":{},"nonconformant":{}}',
    b'{"format":"hera-cli-state/1","providers":{},"nonconformant":{},"upload_trips":{},"extra":1}',
    b'{"format":"hera-cli-state/1","providers":{"../x":{}},"nonconformant":{},"upload_trips":{}}',
    b'{"format":"hera-cli-state/1","providers":{"f":{"token":"x"}},"nonconformant":{},"upload_trips":{}}',
    b'{"format":"hera-cli-state/1","providers":{"f":{"cooldown_until":"soon"}},"nonconformant":{},"upload_trips":{}}',
    b'{"format":"hera-cli-state/1","providers":{"f":{"cooldown_until":-1}},"nonconformant":{},"upload_trips":{}}',
    b'{"format":"hera-cli-state/1","providers":{"f":{"sign_in_needed":1}},"nonconformant":{},"upload_trips":{}}',
    b'{"format":"hera-cli-state/1","providers":{"f":{"sign_in_ends":"tomorrow"}},"nonconformant":{},"upload_trips":{}}',
    b'{"format":"hera-cli-state/1","providers":{},"nonconformant":{"abc":"upload"},"upload_trips":{}}',
    ('{"format":"hera-cli-state/1","providers":{},"nonconformant":{"%s":"You\'ve hit your limit"},'
     '"upload_trips":{}}' % SHA).encode(),
    ('{"format":"hera-cli-state/1","providers":{},"nonconformant":{},"upload_trips":{"%s":5}}' % SHA).encode(),
    ('{"format":"hera-cli-state/1","providers":{},"nonconformant":{},"upload_trips":{"%s":["x"]}}' % SHA).encode(),
    b'{"format":"hera-cli-state/1","providers":{"f":{"cooldown_until":NaN}},"nonconformant":{},"upload_trips":{}}',
    # review of P1: each of these once raised something other than CliStateError
    ('{"format":"hera-cli-state/1","providers":{},"nonconformant":{"%s":[]},"upload_trips":{}}' % SHA).encode(),
    ('{"format":"hera-cli-state/1","providers":{},"nonconformant":{"%s":{}},"upload_trips":{}}' % SHA).encode(),
    ('{"format":"hera-cli-state/1","providers":{"f":{"cooldown_until":1%s}},"nonconformant":{},'
     '"upload_trips":{}}' % ("0" * 400)).encode(),
    ('{"format":"hera-cli-state/1","providers":{"f":{"last_ok":1%s}},"nonconformant":{},'
     '"upload_trips":{}}' % ("0" * 400)).encode(),
    ('{"format":"hera-cli-state/1","providers":{},"nonconformant":{},"upload_trips":{"%s":[1%s]}}'
     % (SHA, "0" * 400)).encode(),
    b'{"format":' + b"[" * 100000 + b"]" * 100000 + b"}",
])
def test_a_malformed_state_file_is_refused_not_ignored(tmp_path, content):
    p = tmp_path / "cli-state.json"
    p.write_bytes(content)
    with pytest.raises(cs.CliStateError) as e:
        cs.load(p)
    assert "hit your" not in str(e.value) and "token" not in str(e.value)


def test_marks_only_take_known_kinds_and_valid_hashes():
    with pytest.raises(cs.CliStateError):
        cs.mark_nonconformant(cs.CliState(), SHA, "vendor said something")
    with pytest.raises(cs.CliStateError):
        cs.mark_nonconformant(cs.CliState(), "abc", "upload")
    with pytest.raises(cs.CliStateError):
        cs.set_cooldown(cs.CliState(), "../x", 5)
    with pytest.raises(cs.CliStateError):
        cs.set_cooldown(cs.CliState(), "fallback", 10 ** 400)
    with pytest.raises(cs.CliStateError):
        cs.mark_nonconformant(cs.CliState(), SHA, [])            # type: ignore[arg-type]
    with pytest.raises(cs.CliStateError):
        cs.save(cs.CliState(nonconformant={SHA: "free text"}), Path("/nonexistent/never-written.json"))


def test_three_upload_trips_within_a_day_mark_the_hash():
    s = cs.CliState()
    s = cs.record_upload_trip(s, SHA, 0)
    s = cs.record_upload_trip(s, SHA, 100)
    assert SHA not in s.nonconformant
    s = cs.record_upload_trip(s, SHA, 200)
    assert s.nonconformant[SHA] == "upload"


def test_upload_trips_older_than_a_day_do_not_count():
    s = cs.CliState()
    w = cs.UPLOAD_TRIP_WINDOW_S
    for t in (0, 10, w + 5):
        s = cs.record_upload_trip(s, SHA, t)
    assert s.upload_trips[SHA] == (10.0, w + 5.0)        # the trip at 0 is more than a day old
    assert SHA not in s.nonconformant


def test_refusal_reports_marks_sign_in_and_cooldown_in_that_order():
    s = cs.CliState()
    assert cs.refusal(s, "fallback", SHA, 10) == ""
    s = cs.set_cooldown(s, "fallback", 100)
    assert "cooling down" in cs.refusal(s, "fallback", SHA, 10)
    assert cs.refusal(s, "fallback", SHA, 100) == ""
    s = cs.set_sign_in_needed(s, "fallback")
    assert "sign-in needed" in cs.refusal(s, "fallback", SHA, 10)
    s = cs.mark_nonconformant(s, SHA, "tunnels")
    assert "non-conformant" in cs.refusal(s, "fallback", SHA, 10)
    assert cs.refusal(s, "other", SHA2, 10) == ""


def test_record_ok_does_not_clear_a_cooldown_but_a_passing_check_clears_everything():
    s = cs.set_sign_in_needed(cs.set_cooldown(cs.CliState(), "fallback", 100), "fallback")
    s = cs.mark_nonconformant(cs.record_upload_trip(s, SHA, 1), SHA, "tool_event")
    s = cs.mark_nonconformant(s, SHA2, "upload")
    assert cs.refusal(cs.record_ok(s, "fallback", 5), "fallback", SHA2, 5) != ""
    c = cs.clear_after_check(s, "fallback", SHA, 7)
    assert cs.refusal(c, "fallback", SHA, 7) == ""
    assert c.providers["fallback"].last_ok == 7 and SHA not in c.upload_trips
    assert c.nonconformant == {SHA2: "upload"}          # another binary's mark stays


def test_update_applies_a_change_under_a_lock_and_keeps_earlier_changes(tmp_path):
    p = tmp_path / "state" / "cli-state.json"
    cs.update(lambda s: cs.set_cooldown(s, "a", 10), p)
    cs.update(lambda s: cs.set_sign_in_needed(s, "b"), p)
    got = cs.load(p)
    assert got.providers["a"].cooldown_until == 10 and got.providers["b"].sign_in_needed
    assert p.with_name(p.name + ".lock").exists()


def test_update_refuses_a_change_that_breaks_the_shape_and_leaves_the_file(tmp_path):
    p = tmp_path / "cli-state.json"
    cs.update(lambda s: cs.set_cooldown(s, "a", 10), p)
    before = p.read_bytes()
    with pytest.raises(cs.CliStateError):
        cs.update(lambda s: cs.CliState(nonconformant={SHA: "free text"}), p)
    assert p.read_bytes() == before


def test_the_state_module_is_stdlib_only_and_never_opens_the_cli_folder():
    import ast
    src = (ROOT / "src" / "hera" / "providers" / "cli_state.py").read_text()
    tree = ast.parse(src)
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level == 0}
    assert mods <= {"__future__", "dataclasses", "json", "math", "os", "re", "pathlib", "typing", "fcntl"}
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Attribute, ast.Name))
                and getattr(n, "attr", getattr(n, "id", "")) == "cli_dir"]
