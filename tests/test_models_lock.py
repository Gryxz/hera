"""SEC.3: models.lock (a digest allow-list under HERA_HOME) and the loader policy (GGUF and safetensors
only, no pickle, never trust_remote_code), enforced inside runtimes.render_launch so the model host
cannot start a runtime around it. Invented byte blobs only: no real model, no real runtime."""
import dataclasses
import hashlib
import json
import os
from pathlib import Path

import pytest

from hera import paths, runtimes
from hera.modelhost import HostSettings, HostStartError
from hera.runtimes import BY_ID, PORTS, PortOverride, render_launch
from hera import modelpolicy
from hera.modelpolicy import ModelRefused, add_entry, check_model_file
from test_runtimes import PortRig, fake_exe, prig  # noqa: F401  (fixtures)


# ---- invented model files -------------------------------------------------------------------------------
def gguf_bytes(tag=b"a"):
    return b"GGUF" + (3).to_bytes(4, "little") + b"\0" * 16 + tag * 40


def safetensors_bytes(tag=b"a"):
    header = b'{"__metadata__":{"tag":"' + tag + b'"}}'
    return len(header).to_bytes(8, "little") + header + b"\0" * 32


PICKLE = b"\x80\x04\x95\x05\x00\x00\x00\x00\x00\x00\x00}\x94."      # a pickled empty dict


def write(folder, name, data):
    p = Path(folder) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def hand_lock(home, entries):
    """A lock file written by hand (to prove checks that add_entry would never let through)."""
    lock = Path(home) / "models.lock"
    lock.write_text(json.dumps({"version": 1, "notes": "test", "models": entries}))
    return lock


def launch(pid, model, **kw):
    args = dict(model=str(model), port_no=8091, context=12000, memory_gb=9.0, vram_gb=12.0)
    args.update(kw)
    return render_launch(BY_ID[pid], **args)


@pytest.fixture
def no_parser(monkeypatch):
    """Fails the test if anything looks at a model file's format bytes."""
    calls = []

    def boom(head, size):
        calls.append(size)
        raise AssertionError("a format check ran")
    monkeypatch.setattr(modelpolicy, "sniff_format", boom)
    return calls


# ---- (4) the lock lives under HERA_HOME and holds no machine path ---------------------------------------
def test_the_lock_file_is_models_lock_in_hera_home(hera_home, monkeypatch, tmp_path):
    assert modelpolicy.lock_path() == paths.hera_home() / "models.lock" == hera_home / "models.lock"
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "other"))
    assert modelpolicy.lock_path() == tmp_path / "other" / "models.lock"


def test_add_entry_stores_digest_name_format_size_and_notes_but_never_a_path(hera_home, tmp_path):
    data = gguf_bytes()
    model = write(tmp_path / "secret-folder", "tiny.gguf", data)
    digest, entry = add_entry(model, note="invented test model")
    assert digest == sha(data)
    assert entry == {"name": "tiny.gguf", "format": "gguf", "size": len(data), "note": "invented test model"}
    text = (hera_home / "models.lock").read_text()
    lock = json.loads(text)
    assert set(lock) == {"version", "notes", "models"} and lock["version"] == 1 and lock["notes"]
    assert lock["models"] == {digest: entry}
    assert str(tmp_path) not in text and "secret-folder" not in text and os.sep + "tiny" not in text
    st = safetensors_bytes()
    d2, e2 = add_entry(write(tmp_path, "w.safetensors", st), name="w")
    assert e2 == {"name": "w", "format": "safetensors", "size": len(st)}
    assert set(json.loads((hera_home / "models.lock").read_text())["models"]) == {digest, d2}
    assert check_model_file(model) == (digest, entry)


def test_lock_writes_are_atomic(hera_home, tmp_path, monkeypatch):
    add_entry(write(tmp_path, "a.gguf", gguf_bytes(b"a")))
    before = (hera_home / "models.lock").read_bytes()

    def fail(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(modelpolicy.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        add_entry(write(tmp_path, "b.gguf", gguf_bytes(b"b")))
    assert (hera_home / "models.lock").read_bytes() == before
    assert sorted(p.name for p in hera_home.iterdir() if "models.lock" in p.name) == ["models.lock"]


def test_a_lock_with_a_path_or_a_bad_entry_is_refused(hera_home, tmp_path):
    data = gguf_bytes()
    model = write(tmp_path, "m.gguf", data)
    good = {"name": "m.gguf", "format": "gguf", "size": len(data)}
    bad_locks = [
        {sha(data): {**good, "path": str(model)}},                    # paths are never stored
        {sha(data): {**good, "name": str(model)}},                    # a name is never a path
        {sha(data): {**good, "name": "~/m.gguf"}},
        {sha(data): {**good, "format": "pickle"}},
        {sha(data): {**good, "size": "12"}},
        {sha(data): {"name": "m.gguf", "format": "gguf"}},
        {sha(data).upper(): good},
        {hashlib.sha256(data).hexdigest(): good},                     # the digest names its algorithm
    ]
    for entries in bad_locks:
        hand_lock(hera_home, entries)
        with pytest.raises(ModelRefused, match="models.lock"):
            check_model_file(model)
    (hera_home / "models.lock").write_text(json.dumps({"version": 2, "models": {}}))
    with pytest.raises(ModelRefused, match="not a version 1 lock"):
        check_model_file(model)
    (hera_home / "models.lock").write_text("{not json")
    with pytest.raises(ModelRefused, match="not valid JSON"):
        check_model_file(model)


# ---- (1) an unlisted digest is refused before any parser runs -------------------------------------------
def test_a_missing_lock_allows_nothing_and_says_how_to_add_a_model(hera_home, tmp_path, no_parser):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    with pytest.raises(ModelRefused, match=r"no models.lock in HERA_HOME, so no model may be loaded.*add_entry"):
        check_model_file(model)
    with pytest.raises(ModelRefused, match="no models.lock"):
        launch("llama.cpp", model)
    assert no_parser == []


def test_an_unlisted_digest_is_refused_before_any_format_check(hera_home, tmp_path, no_parser):
    hand_lock(hera_home, {})
    model = write(tmp_path, "m.gguf", gguf_bytes())
    with pytest.raises(ModelRefused, match=f"its digest {sha(gguf_bytes())} is not in models.lock.*add_entry"):
        check_model_file(model)
    for pid in ("llama.cpp", "mlx", "vllm"):
        with pytest.raises(ModelRefused, match="is not in models.lock"):
            launch(pid, model)
    assert no_parser == []


def test_the_digest_is_streamed_in_chunks(hera_home, tmp_path, monkeypatch):
    data = gguf_bytes() * 50
    model = write(tmp_path, "big.gguf", data)
    add_entry(model)
    monkeypatch.setattr(modelpolicy, "CHUNK", 7)
    reads = []
    real_open = open

    class Counting:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def read(self, n=-1):
            assert 0 < n <= 7                                         # never the whole file at once
            reads.append(n)
            return self.f.read(n)

        def fileno(self):
            return self.f.fileno()

    def spy(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        return Counting(f) if Path(path) == model else f
    monkeypatch.setattr("builtins.open", spy)
    assert check_model_file(model)[0] == sha(data)
    assert len(reads) > len(data) // 7


def test_a_listed_file_passes_and_its_digest_is_on_the_launch(hera_home, tmp_path):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    digest, _ = add_entry(model)
    lo = launch("llama.cpp", model)
    assert lo.argv[:3] == ("llama-server", "-m", str(model)) and lo.model_digests == (digest,)


def test_changed_bytes_are_a_new_digest_and_are_refused(hera_home, tmp_path):
    model = write(tmp_path, "m.gguf", gguf_bytes(b"a"))
    add_entry(model)
    model.write_bytes(gguf_bytes(b"z"))
    with pytest.raises(ModelRefused, match="is not in models.lock"):
        launch("llama.cpp", model)


# ---- (2) GGUF and safetensors only; pickle refused by name and by bytes ----------------------------------
@pytest.mark.parametrize("suffix", [".bin", ".pt", ".pth", ".pkl", ".ckpt", ".pickle", ".BIN"])
def test_pickle_formats_are_refused_by_name_without_opening_the_file(hera_home, tmp_path, monkeypatch, suffix):
    data = gguf_bytes()                       # even GGUF bytes, even listed, are refused under a pickle name
    model = write(tmp_path, "model" + suffix, data)
    hand_lock(hera_home, {sha(data): {"name": "model.gguf", "format": "gguf", "size": len(data)}})
    monkeypatch.setattr(modelpolicy, "_digest", lambda p: pytest.fail("the file was read"))
    with pytest.raises(ModelRefused, match="pickle format"):
        check_model_file(model)
    with pytest.raises(ModelRefused, match="pickle format"):
        add_entry(model)
    with pytest.raises(ModelRefused, match="pickle format"):
        launch("llama.cpp", model)


def test_other_extensions_are_refused(hera_home, tmp_path):
    for name in ("m.onnx", "m.npz", "m", "m.gguf.txt", "m.json"):
        with pytest.raises(ModelRefused, match="only .gguf and .safetensors"):
            check_model_file(write(tmp_path, name, gguf_bytes()))


def test_magic_bytes_must_match_the_extension_and_the_entry(hera_home, tmp_path):
    cases = [("fake.gguf", safetensors_bytes(), "gguf"),              # safetensors bytes named .gguf
             ("fake.safetensors", gguf_bytes(), "safetensors"),       # GGUF bytes named .safetensors
             ("pickled.safetensors", PICKLE, "safetensors"),
             ("pickled.gguf", PICKLE, "gguf"),
             ("zip.safetensors", b"PK\x03\x04" + b"\0" * 40, "safetensors"),
             ("short.safetensors", b"\x02\0\0\0\0\0\0\0{", "safetensors"),       # header longer than the file
             ("huge.safetensors", (10 ** 12).to_bytes(8, "little") + b"{}" + b"\0" * 8, "safetensors"),
             ("empty.gguf", b"", "gguf")]
    for name, data, fmt in cases:
        model = write(tmp_path, name, data)
        with pytest.raises(ModelRefused, match=f"does not start like a {fmt} file"):
            add_entry(model)
        hand_lock(hera_home, {sha(data): {"name": name, "format": fmt, "size": len(data)}})
        with pytest.raises(ModelRefused, match=f"does not start like a {fmt} file"):
            check_model_file(model)


def test_the_entry_must_match_the_files_format_and_size(hera_home, tmp_path):
    data = gguf_bytes()
    model = write(tmp_path, "m.gguf", data)
    for wrong in ({"format": "safetensors", "size": len(data)}, {"format": "gguf", "size": len(data) + 1}):
        hand_lock(hera_home, {sha(data): {"name": "m.gguf", **wrong}})
        with pytest.raises(ModelRefused, match="does not match its models.lock entry"):
            check_model_file(model)


def test_a_model_folder_needs_every_weight_file_listed_and_no_pickle_or_code(hera_home, tmp_path):
    folder = tmp_path / "qwen-mlx"
    write(folder, "config.json", b'{"model_type": "qwen3"}')
    w1 = write(folder, "model-00001.safetensors", safetensors_bytes(b"1"))
    w2 = write(folder, "model-00002.safetensors", safetensors_bytes(b"2"))
    d1, _ = add_entry(w1)
    with pytest.raises(ModelRefused, match="model-00002.safetensors: its digest .* is not in models.lock"):
        launch("mlx", folder)
    d2, _ = add_entry(w2)
    assert launch("mlx", folder).model_digests == (d1, d2)
    assert launch("vllm", folder).model_digests == (d1, d2)
    with pytest.raises(ModelRefused, match="is a folder; this runtime takes one local model file"):
        launch("llama.cpp", folder)                               # llama.cpp takes one file, never a folder
    for extra, match in (("pytorch_model.bin", "pickle file"), ("sub/optimizer.pt", "pickle file"),
                         ("modeling_qwen.py", "holds code")):
        p = write(folder, extra, PICKLE)
        with pytest.raises(ModelRefused, match=match):
            launch("vllm", folder)
        p.unlink()
    empty = tmp_path / "empty"
    write(empty, "config.json", b"{}")
    with pytest.raises(ModelRefused, match="no .gguf or .safetensors file"):
        launch("mlx", empty)


def test_a_linked_folder_inside_a_model_folder_is_refused(hera_home, tmp_path):
    folder = tmp_path / "m"
    add_entry(write(folder, "w.safetensors", safetensors_bytes()))
    elsewhere = tmp_path / "elsewhere"
    write(elsewhere, "x.bin", PICKLE)
    os.symlink(elsewhere, folder / "linked")
    with pytest.raises(ModelRefused, match="linked folder"):
        launch("mlx", folder)


def test_a_repo_id_or_url_is_refused_because_it_would_be_downloaded_unchecked(hera_home):
    hand_lock(hera_home, {})
    for pid in ("mlx", "vllm", "llama.cpp"):
        for model in ("Qwen/Qwen3-8B", "mlx-community/some-model-4bit", "https://example.invalid/m.gguf"):
            with pytest.raises(ModelRefused, match="downloaded and loaded unchecked|is not in models.lock|cannot read"):
                launch(pid, model)


# ---- (3) trust_remote_code can never be set ------------------------------------------------------------------
SPELLINGS = ("--trust-remote-code", "--trust_remote_code", "--trust-remote-code=false", "--TRUST-REMOTE-CODE",
             '{"trust_remote_code": true}')


@pytest.fixture
def locked(hera_home, tmp_path_factory):
    """A listed GGUF file and a listed safetensors folder (what each supervised port loads). Not under
    tmp_path: the test names mention trust_remote_code, and a model path that does is refused too."""
    tmp_path = tmp_path_factory.mktemp("models")
    g = write(tmp_path, "m.gguf", gguf_bytes())
    add_entry(g)
    folder = tmp_path / "hf"
    add_entry(write(folder, "model.safetensors", safetensors_bytes()))
    return {"llama.cpp": g, "mlx": folder, "vllm": folder, "ollama": "qwen"}


def test_no_rendered_launch_argv_or_env_mentions_trust_remote_code(locked):
    supervised = [p for p in PORTS if p.supervised]
    assert {p.id for p in supervised} == set(locked)
    for port in supervised:
        for thinking in (False, True):
            lo = launch(port.id, locked[port.id], enable_thinking=thinking)
            text = " ".join(lo.argv + tuple(k + "=" + v for k, v in lo.env)).lower().replace("-", "_")
            assert "trust_remote_code" not in text, port.id


def test_trust_remote_code_in_extra_args_is_refused_on_every_runtime_that_renders_a_launch(locked):
    for port in (p for p in PORTS if p.supervised):
        for bad in SPELLINGS:
            with pytest.raises(ValueError, match="trust_remote_code can never be set"):
                launch(port.id, locked[port.id], override=PortOverride("", ("--x", bad)))
            with pytest.raises(ValueError, match="trust_remote_code can never be set"):
                launch(port.id, locked[port.id], override=PortOverride("", ("--hf-overrides", bad)))


def test_trust_remote_code_in_a_ports_own_template_or_environment_is_refused(locked, monkeypatch):
    for pid in ("llama.cpp", "mlx", "vllm", "ollama"):
        port = BY_ID[pid]
        with_flag = dataclasses.replace(port, argv=port.argv + ("--trust-remote-code",))
        with pytest.raises(ValueError, match="trust_remote_code can never be set"):
            render_launch(with_flag, model=str(locked[pid]), port_no=1, context=1, memory_gb=9.0, vram_gb=12.0)
        for env in (("HF_TRUST_REMOTE_CODE", "1"), ("VLLM_EXTRA", "trust-remote-code=1")):
            with_env = dataclasses.replace(port, env=port.env + (env,))
            with pytest.raises(ValueError, match="environment variable .*trust_remote_code can never be set"):
                render_launch(with_env, model=str(locked[pid]), port_no=1, context=1, memory_gb=9.0, vram_gb=12.0)


def test_config_that_would_enable_trust_remote_code_is_refused_at_load():
    for bad in SPELLINGS:
        with pytest.raises(ValueError, match="extra_args: .*trust_remote_code can never be set"):
            runtimes.parse_overrides({"vllm": {"extra_args": ["--max-num-seqs", "1", bad]}})
    with pytest.raises(ValueError, match="unknown setting"):
        runtimes.parse_overrides({"vllm": {"trust_remote_code": True}})
    for key in ("trust_remote_code", "trust-remote-code"):
        with pytest.raises(ValueError, match="unknown setting"):
            HostSettings.from_table({"runtime": "vllm", "model": "m", key: True})
    for cfg in ({"trust_remote_code": False}, {"model": {"Trust-Remote-Code": True}},
                {"loader": [{"x": 1}, {"trust_remote_code": True}]}, {"args": ["--trust-remote-code"]}):
        with pytest.raises(ModelRefused, match="trust_remote_code can never be set"):
            modelpolicy.check_no_remote_code(config=cfg)
    modelpolicy.check_no_remote_code(["--jinja"], {"OLLAMA_HOST": "127.0.0.1:1"}, {"model": {"name": "x"}})


# ---- the launch path: the model host cannot start a runtime around the policy ------------------------------------
def test_the_model_host_refuses_an_unlisted_model_and_starts_nothing(prig, hera_home, tmp_path):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    r = prig("llama.cpp", model=str(model))
    with pytest.raises(HostStartError, match="cannot build the llama.cpp command: .*no models.lock"):
        with r.host.lease():
            pass
    assert r.spawner.procs == [] and "runtime_refused" in r.kinds()
    hand_lock(hera_home, {})
    r2 = prig("llama.cpp", model=str(model))
    with pytest.raises(HostStartError, match="is not in models.lock"):
        with r2.host.lease():
            pass
    assert r2.spawner.procs == []


def test_the_model_host_starts_a_listed_model(prig, hera_home, tmp_path):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    add_entry(model)
    r = prig("llama.cpp", model=str(model))
    with r.host.lease():
        pass
    assert r.started()[0]["argv"][:2] == ["-m", str(model)]


def test_the_model_host_refuses_trust_remote_code_in_extra_args(prig, hera_home, tmp_path):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    add_entry(model)
    with pytest.raises(ValueError, match="trust_remote_code can never be set"):
        prig("llama.cpp", model=str(model), extra=("--trust-remote-code",))


def test_ollama_names_its_model_per_request_and_is_checked_for_remote_code_only(hera_home):
    lo = launch("ollama", "qwen")                                    # no lock: Ollama's store is not covered
    assert lo.argv == ("ollama", "serve") and lo.model_digests == ()
    with pytest.raises(ValueError, match="trust_remote_code"):
        launch("ollama", "qwen", override=PortOverride("", ("--trust-remote-code",)))


# ---- review fixes: nothing else on the command line may choose what is loaded ------------------------------
MODEL_SELECTING = {
    "mlx": (["--model", "evil/repo"], ["--model=evil/repo"], ["--MODEL", "evil/repo"], ["--adapter-path", "/tmp/a"],
            ["--adapter_path=/tmp/a"], ["--draft-model", "evil/draft"], ["--mode", "evil/repo"], ["--mod", "x"],
            ["--adapter", "/tmp/a"], ["--draft", "x"], ["--"]),
    "llama.cpp": (["-m", "/tmp/evil.gguf"], ["-m=/tmp/evil.gguf"], ["--model", "/tmp/evil.gguf"], ["-hf", "evil/repo"],
                  ["-hfr", "evil/repo"], ["--hf-repo=evil/repo"], ["-hff", "x.gguf"], ["--hf_file", "x.gguf"],
                  ["--model-url", "https://example.invalid/m.gguf"], ["-mu", "https://example.invalid/m.gguf"],
                  ["--lora", "/tmp/l.gguf"], ["--lora-scaled", "/tmp/l.gguf:1"], ["--control-vector", "/tmp/v.gguf"],
                  ["-md", "/tmp/d.gguf"], ["--model-draft", "/tmp/d.gguf"], ["-hfd", "evil/draft"],
                  ["--spec-draft-model", "/tmp/d.gguf"], ["-mm", "/tmp/p.gguf"], ["--mmproj-url", "https://x.invalid"],
                  ["-dr", "evil/model"], ["--docker-repo", "evil/model"], ["--models-dir", "/tmp/m"],
                  ["--models-preset", "/tmp/p.ini"], ["--fim-qwen-7b-default"], ["--fim-qwen-7b-spec"],
                  ["--gpt-oss-20b-default"], ["--"]),
    "vllm": (["--model", "evil/repo"], ["--model=evil/repo"], ["--mod", "evil/repo"], ["--tokenizer", "evil/tok"],
             ["--speculative-config", '{"model": "evil/draft"}'], ["--lora-modules", "a=evil/lora"], ["--enable-lora"],
             ["--qlora-adapter-name-or-path", "x"], ["--config", "/tmp/args.yaml"], ["--load-format", "pt"],
             ["--download-dir", "/tmp/d"], ["--revision", "main"], ["--hf-overrides", "{}"], ["--hf-config-path", "x"],
             ["--tool-parser-plugin", "/tmp/p.py"], ["--worker-cls", "evil.Worker"], ["--logits-processors", "a.b"],
             ["--middleware", "evil.mw"], ["--max_model_len", "999999"], ["--"]),
}
SAFE_EXTRA = {"mlx": ["--max-tokens", "512", "--temp", "0.2", "--record", "/tmp/r.jsonl"],
              "llama.cpp": ["-ngl", "99", "--no-webui", "--flash-attn", "on", "--mode", "x"],   # exact-match parser
              "vllm": ["--enable-auto-tool-choice", "--tool-call-parser", "hermes", "--served-model-name", "q",
                       "--max-num-seqs", "1"]}


@pytest.mark.parametrize("pid", sorted(MODEL_SELECTING))
def test_extra_args_that_select_a_model_adapter_repo_or_url_are_refused_at_load_and_at_render(locked, pid):
    for bad in MODEL_SELECTING[pid]:
        with pytest.raises(ValueError, match=rf"local_model\.runtimes\.{pid}\.extra_args: .*(selects|abbreviates|ends the options)"):
            runtimes.parse_overrides({pid: {"extra_args": ["--x", *bad]}})
        with pytest.raises(ValueError, match="(selects|abbreviates|ends the options)"):
            launch(pid, locked[pid], override=PortOverride("", tuple(bad)))      # built by hand: render checks too
    assert runtimes.parse_overrides({pid: {"extra_args": SAFE_EXTRA[pid]}})[0][1].extra_args == tuple(SAFE_EXTRA[pid])
    assert launch(pid, locked[pid], override=PortOverride("", tuple(SAFE_EXTRA[pid]))).argv[-len(SAFE_EXTRA[pid]):] \
        == tuple(SAFE_EXTRA[pid])


def test_the_strictest_rule_applies_when_the_runtime_is_not_named(locked):
    for pid, bads in MODEL_SELECTING.items():
        for bad in bads:
            with pytest.raises(ValueError):
                runtimes.validate_extra_args("x", list(bad))


def test_argparse_runtimes_refuse_abbreviations_of_host_port_and_trust_remote_code(locked):
    for pid in ("mlx", "vllm"):
        for bad in (["--hos", "0.0.0.0"], ["--po=1"], ["--ud", "/tmp/s"]):
            with pytest.raises(ValueError, match="would change the host or port"):
                runtimes.parse_overrides({pid: {"extra_args": bad}})
        with pytest.raises(ValueError, match="abbreviates --trust-remote-code: trust_remote_code can never be set"):
            runtimes.parse_overrides({pid: {"extra_args": ["--trust"]}})
    assert runtimes.parse_overrides({"llama.cpp": {"extra_args": ["--po"]}})          # llama.cpp: exact names only


# ---- review fixes: a raw command is under the same policy ----------------------------------------------------
@pytest.mark.parametrize("cmd, match", [
    (["mlx_lm.server", "--model", "evil/repo", "--trust-remote-code"], "trust_remote_code can never be set"),
    (["mlx_lm.server", "--model", "evil/repo"], "not an absolute path.*downloaded and loaded unchecked"),
    (["mlx_lm.server", "--model", "https://example.invalid/m"], "is a URL"),
    (["/opt/bin/mlx_lm.server", "--model=evil/repo", "--port", "{port}"], "not an absolute path"),
    (["python3", "-I", "-m", "mlx_lm.server", "--mode", "evil/repo"], "abbreviates --model"),
    (["mlx_lm.server", "--model", "/m", "--adapter-path", "/a"], "selects"),
    (["mlx_lm.server", "--port", "{port}"], "names no model"),
    (["llama-server", "-hf", "evil/repo", "--port", "{port}"], "selects"),
    (["llama-server", "-m", "/tmp/m.gguf", "--model-url", "https://example.invalid/m.gguf"], "selects"),
    (["llama-server", "--port", "{port}"], "names no model"),
    (["vllm", "serve", "evil/repo"], "not an absolute path"),
    (["vllm", "serve", "--port", "{port}"], "names no model"),
    (["vllm", "serve", "/m", "--tokenizer", "evil/tok"], "selects"),
    (["/opt/my-server", "--lora", "/tmp/l.gguf"], "selects"),
    (["/opt/my-server", "-m", "relative.gguf"], "not an absolute path"),
    (["/opt/my-server", "--hf-repo", "evil/repo"], "selects"),
])
def test_a_raw_command_that_names_an_unchecked_model_is_refused_at_load(cmd, match):
    with pytest.raises(ValueError, match="local_model.command: .*" + match):
        HostSettings.from_table({"command": cmd})


def test_a_raw_command_for_an_unknown_program_keeps_its_own_flags():
    for cmd in (["serve", "--port", "{port}"], ["/opt/my-server", "--mode", "x", "--port", "{port}"],
                ["/opt/my-server", "-m", "/models/m.gguf", "--port", "{port}"],
                ["python3", "-I", "-m", "my_server", "--port", "{port}"]):
        assert HostSettings.from_table({"command": cmd}).command == tuple(cmd)


def _raw_host(tmp_path, cmd, spawned):
    from hera.modelhost import ModelHost
    from test_modelhost import GB20, free_port

    def spawn(argv, env, log):
        spawned.append((list(argv), dict(env)))
        raise OSError("not started in this test")
    return ModelHost(HostSettings(command=tuple(cmd), port=free_port(), startup_timeout_s=5), home=tmp_path / "h",
                     memory=lambda: GB20, spawn=spawn)


def test_a_raw_command_starts_only_a_listed_model_and_passes_its_resolved_real_path(hera_home, tmp_path):
    model = write(tmp_path / "real", "m.gguf", gguf_bytes())
    link = tmp_path / "link.gguf"
    os.symlink(model, link)
    spawned = []
    with pytest.raises(HostStartError, match="local_model.command: .*no models.lock"):
        with _raw_host(tmp_path, ["/opt/llama-server", "-m", str(link), "--port", "{port}"], spawned).lease():
            pass
    assert spawned == []                                              # refused before anything was started
    add_entry(model)
    with pytest.raises(HostStartError, match="could not start"):
        with _raw_host(tmp_path, ["/opt/llama-server", "-m", str(link), "--port", "{port}"], spawned).lease():
            pass
    (argv, _), = spawned
    assert argv[:3] == ["/opt/llama-server", "-m", str(model.resolve())]           # the checked file, not the link
    assert modelpolicy.check_command(["vllm", "serve", str(link.parent / "real" / "m.gguf")],
                                     verify=True) == ("vllm", "serve", str(model.resolve()))


# ---- review fixes: the checked real path, never a relative one; never a download --------------------------------
def test_the_launch_carries_the_resolved_real_path_that_was_checked(hera_home, tmp_path, monkeypatch):
    model = write(tmp_path / "real", "m.gguf", gguf_bytes())
    add_entry(model)
    link = tmp_path / "via-link.gguf"
    os.symlink(model, link)
    assert launch("llama.cpp", link).argv[2] == str(model.resolve())
    folder = tmp_path / "real-folder"
    add_entry(write(folder, "model.safetensors", safetensors_bytes()))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert launch("mlx", "~/real-folder/../real-folder").argv[2] == str(folder.resolve())
    monkeypatch.chdir(tmp_path / "real")
    for rel in ("m.gguf", "./m.gguf", "real/m.gguf"):
        with pytest.raises(ModelRefused, match="not an absolute path"):
            launch("llama.cpp", rel)
    with pytest.raises(ModelRefused, match="not a local model file or folder that exists"):
        launch("llama.cpp", tmp_path / "gone.gguf")


def test_a_runtime_child_is_told_to_stay_offline(hera_home, tmp_path):
    from hera.modelhost import ModelHost
    from test_modelhost import GB20, free_port
    model = write(tmp_path, "m.gguf", gguf_bytes())
    add_entry(model)
    spawned = []

    def spawn(argv, env, log):
        spawned.append(dict(env))
        raise OSError("not started in this test")
    s = HostSettings.from_table({"runtime": "llama.cpp", "model": str(model), "port": free_port()})
    with pytest.raises(HostStartError, match="could not start"):
        with ModelHost(s, home=tmp_path / "h", memory=lambda: GB20, spawn=spawn).lease():
            pass
    (env,) = spawned
    assert {k: env[k] for k, _ in modelpolicy.OFFLINE_ENV} == {
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "LLAMA_ARG_OFFLINE": "1",
        "MLXLM_USE_MODELSCOPE": "False", "VLLM_USE_MODELSCOPE": "False"}


# ---- review fixes: no link and no other weight format inside a model folder -----------------------------------
def test_a_linked_file_inside_a_model_folder_is_refused_even_when_its_target_is_listed(hera_home, tmp_path):
    target = write(tmp_path / "elsewhere", "w.safetensors", safetensors_bytes())
    add_entry(target)
    folder = tmp_path / "m"
    add_entry(write(folder, "a.safetensors", safetensors_bytes(b"b")))
    os.symlink(target, folder / "b.safetensors")
    with pytest.raises(ModelRefused, match="b.safetensors: a symbolic link inside the model folder"):
        launch("mlx", folder)
    (folder / "b.safetensors").unlink()
    os.symlink(tmp_path / "elsewhere" / "nothing", folder / "tokenizer.json")         # any link, even dangling
    with pytest.raises(ModelRefused, match="symbolic link"):
        launch("vllm", folder)
    os.symlink(target, tmp_path / "direct.safetensors")
    with pytest.raises(ModelRefused, match="is a symbolic link"):
        check_model_file(tmp_path / "direct.safetensors")                         # the file check itself


@pytest.mark.parametrize("name", ["weights.npz", "model.onnx", "tf_model.h5", "flax_model.msgpack", "w.npy",
                                  "sub/model.ggml", "weights.tar"])
def test_weight_like_files_that_are_not_safetensors_or_gguf_are_refused_in_a_model_folder(hera_home, tmp_path, name):
    folder = tmp_path / "m"
    add_entry(write(folder, "model.safetensors", safetensors_bytes()))
    assert launch("mlx", folder).model_digests
    write(folder, name, b"\x93NUMPY" + b"\0" * 16)
    with pytest.raises(ModelRefused, match="weights in a format HERA does not allow"):
        launch("mlx", folder)


# ---- SEC.3b: a known runtime behind a wrapper, environment assignments, shells, --rpc ---------------------------
@pytest.mark.parametrize("cmd, match", [
    (["env", "mlx_lm.server", "--mode", "evil/repo"], "abbreviates --model"),
    (["/usr/bin/env", "/opt/homebrew/bin/mlx_lm.server", "--model", "evil/repo"], "not an absolute path"),
    (["uv", "run", "mlx_lm.server", "--model", "evil/repo"], "not an absolute path"),
    (["uv", "run", "mlx_lm.server", "--port", "{port}"], "names no model"),
    (["uvx", "mlx_lm.server", "--model", "/m", "--adapter-path", "/a"], "selects"),
    (["uv", "run", "python", "-m", "vllm.entrypoints.openai.api_server", "--model", "evil/repo"],
     "not an absolute path"),
    (["pipx", "run", "vllm", "serve", "evil/repo"], "not an absolute path"),
    (["nice", "-n", "5", "llama-server", "-hf", "evil/repo"], "selects"),
    (["env", "A=1", "llama-server.exe", "--port", "{port}"], "names no model"),
    (["env", "mlx_lm.server", "--model", "/m", "--trust-remote-code"], "trust_remote_code"),
    (["env", "LLAMA_ARG_HF_REPO=evil/repo", "llama-server", "--port", "{port}"], "may not set LLAMA_ARG_HF_REPO"),
    (["env", "LLAMA_ARG_MODEL_URL=https://example.invalid/m.gguf", "llama-server", "-m", "/m.gguf"],
     "may not set LLAMA_ARG_MODEL_URL"),
    (["env", "HF_HUB_OFFLINE=0", "mlx_lm.server", "--model", "/m"], "may not set HF_HUB_OFFLINE"),
    (["env", "hf_endpoint=https://example.invalid", "mlx_lm.server", "--model", "/m"], "may not set hf_endpoint"),
    (["env", "HUGGING_FACE_HUB_TOKEN=x", "vllm", "serve", "/m"], "may not set HUGGING_FACE_HUB_TOKEN"),
    (["env", "VLLM_USE_MODELSCOPE=True", "vllm", "serve", "/m"], "may not set VLLM_USE_MODELSCOPE"),
    (["env", "TRANSFORMERS_OFFLINE=0", "vllm", "serve", "/m"], "may not set TRANSFORMERS_OFFLINE"),
    (["env", "MLXLM_USE_MODELSCOPE=True", "mlx_lm.server", "--model", "/m"], "may not set MLXLM_USE_MODELSCOPE"),
    (["env", "HF_HOME=/elsewhere", "/opt/my-server"], "may not set HF_HOME"),          # any program
    (["env", "-u", "HF_HUB_OFFLINE", "mlx_lm.server", "--model", "/m"], "env options"),
    (["env", "-i", "PATH=/bin", "mlx_lm.server", "--model", "/m"], "env options"),
    (["env", "--unset=HF_HUB_OFFLINE", "llama-server", "-m", "/m.gguf"], "env options"),
    (["uv", "run", "--env-file", ".env", "mlx_lm.server", "--model", "/m"], "environment file"),
])
def test_a_known_runtime_behind_a_wrapper_gets_the_runtime_rules(cmd, match):
    with pytest.raises(ValueError, match="local_model.command: .*" + match):
        HostSettings.from_table({"command": cmd})


def test_harmless_wrappers_and_variables_in_front_of_a_runtime_are_kept(capsys):
    for cmd in (["env", "OMP_NUM_THREADS=4", "llama-server", "-m", "/models/m.gguf", "--port", "{port}"],
                ["uv", "run", "mlx_lm.server", "--model", "/models/m", "--port", "{port}"],
                ["uv", "run", "--", "vllm", "serve", "/models/m", "--port", "{port}"],
                ["/usr/bin/nice", "-n", "5", "python3", "-I", "-m", "mlx_lm.server", "--model", "/models/m"]):
        assert HostSettings.from_table({"command": cmd}).command == tuple(cmd)
        assert modelpolicy.raw_runtime(cmd)
    for cmd in (["/opt/my-server", "--port", "{port}"], ["python3", "-I", "-m", "my_server"]):
        assert modelpolicy.raw_runtime(cmd) == ""
    assert capsys.readouterr().err == ""                                  # no warning for any of these


@pytest.mark.parametrize("cmd", [["sh", "-c", "exec mlx_lm.server --model evil/repo --port $0", "{port}"],
                                 ["/bin/bash", "-lc", "llama-server -hf evil/repo"],
                                 ["python3", "-c", "import os; os.execvp('mlx_lm.server', ['x'])"],
                                 ["env", "-S", "mlx_lm.server --model evil/repo"]])
def test_a_shell_script_is_the_owners_escape_hatch_and_is_warned_about_at_load(cmd, capsys):
    assert HostSettings.from_table({"command": cmd}).command == tuple(cmd)
    err = capsys.readouterr().err
    assert err.startswith("warning: local_model.command runs") and "HERA cannot see inside it" in err
    assert "none of the model checks apply" in err and "not told to stay offline" in err
    assert modelpolicy.raw_runtime(cmd) == ""                             # and it is not given the offline env


def test_a_shell_cannot_hide_a_runtime_that_is_its_own_argument():
    with pytest.raises(ValueError, match="not an absolute path"):
        HostSettings.from_table({"command": ["bash", "-c", 'exec "$0" "$@"', "mlx_lm.server", "--model", "evil/r"]})


_RPC = ["--rpc", "--rpc=192.168.1.20:50052", "--RPC", "--Rpc=10.0.0.2:50052", "--rpc_servers=10.0.0.2:1"]


@pytest.mark.parametrize("flag", _RPC)
def test_llama_cpp_rpc_offload_is_refused_in_every_spelling_in_extra_args(locked, flag):
    for pid in ("llama.cpp", "mlx", "vllm", None):
        with pytest.raises(ValueError, match="over the network.*outside HERA's gateway"):
            runtimes.validate_extra_args("x", [flag, "10.0.0.2:50052"], pid)
    with pytest.raises(ValueError, match="over the network"):
        HostSettings.from_table({"runtime": "llama.cpp", "model": "/m.gguf",
                                 "runtimes": {"llama.cpp": {"extra_args": [flag]}}})
    with pytest.raises(ValueError, match="over the network"):                  # again inside render_launch
        launch("llama.cpp", locked["llama.cpp"], override=PortOverride(extra_args=(flag,)))


@pytest.mark.parametrize("flag", _RPC)
def test_llama_cpp_rpc_offload_is_refused_in_every_spelling_in_a_raw_command(flag):
    for cmd in (["llama-server", "-m", "/m.gguf", flag, "10.0.0.2:50052"],
                ["env", "A=1", "llama-server", "-m", "/m.gguf", flag],
                ["/opt/my-server", flag]):
        with pytest.raises(ValueError, match="local_model.command: .*over the network"):
            HostSettings.from_table({"command": cmd})
    with pytest.raises(ValueError, match="may not set LLAMA_ARG_RPC"):
        HostSettings.from_table({"command": ["env", "LLAMA_ARG_RPC=10.0.0.2:50052", "llama-server", "-m", "/m.gguf"]})


def test_a_wrapped_runtime_starts_only_a_listed_model_with_its_real_path_and_offline(hera_home, tmp_path):
    model = write(tmp_path / "real", "m.gguf", gguf_bytes())
    link = tmp_path / "link.gguf"
    os.symlink(model, link)
    cmd = ["env", "OMP_NUM_THREADS=1", "/opt/llama-server", "-m", str(link), "--port", "{port}"]
    spawned = []
    with pytest.raises(HostStartError, match="local_model.command: .*no models.lock"):
        with _raw_host(tmp_path, cmd, spawned).lease():
            pass
    assert spawned == []
    add_entry(model)
    with pytest.raises(HostStartError, match="could not start"):
        with _raw_host(tmp_path, cmd, spawned).lease():
            pass
    (argv, env), = spawned
    assert argv[:5] == ["env", "OMP_NUM_THREADS=1", "/opt/llama-server", "-m", str(model.resolve())]
    assert {k: env[k] for k, _ in modelpolicy.OFFLINE_ENV} == dict(modelpolicy.OFFLINE_ENV)
    assert env["HF_HUB_OFFLINE"] == "1"


def test_an_unknown_raw_program_gets_no_offline_variables(hera_home, tmp_path):
    spawned = []
    with pytest.raises(HostStartError, match="could not start"):
        with _raw_host(tmp_path, ["/opt/my-server", "--port", "{port}"], spawned).lease():
            pass
    (_, env), = spawned
    assert not set(env) & {k for k, _ in modelpolicy.OFFLINE_ENV}


# ---- SEC.3b review fixes ---------------------------------------------------------------------------------------
# (1) no stray plain argument after a known runtime: vLLM's positional model would replace --model
@pytest.mark.parametrize("cmd", [
    ["vllm", "serve", "--model", "/locked", "/unlocked"],
    ["vllm", "serve", "--model", "/locked", "org/repo"],
    ["vllm", "serve", "/locked", "/unlocked"],
    ["vllm", "serve", "/locked", "--port={port}", "org/repo"],
    ["/opt/bin/vllm", "chat", "org/repo"],
    ["vllm", "org/repo"],
    ["python3", "-m", "vllm.entrypoints.openai.api_server", "--model", "/locked", "org/repo"],
    ["mlx_lm.server", "--model", "/locked", "org/repo"],
    ["env", "A=1", "llama-server", "-m", "/locked.gguf", "/unlocked.gguf"],
    ["llama-server", "/unlocked.gguf", "-m", "/locked.gguf"],
])
def test_a_stray_plain_argument_after_a_known_runtime_is_refused(cmd):
    with pytest.raises(ValueError, match="local_model.command: .*(stray argument|names no model straight after "
                                         "serve)"):
        HostSettings.from_table({"command": cmd})


def test_vllm_serve_takes_its_model_only_straight_after_serve_and_values_after_flags_are_kept():
    with pytest.raises(ValueError, match="names no model straight after serve.*replace --model"):
        HostSettings.from_table({"command": ["vllm", "serve", "--model", "/models/m"]})
    for cmd in (["vllm", "serve", "/models/m", "--port", "{port}", "--max-num-seqs", "8"],
                ["vllm", "serve", "/models/m", "--model", "/models/m", "--port={port}"],
                ["llama-server", "-m", "/models/m.gguf", "--temp", "-1", "--ctx-size", "4096"],
                ["/opt/my-server", "serve", "anything", "goes"]):                    # an unknown program
        assert HostSettings.from_table({"command": cmd}).command == tuple(cmd)


def test_a_stray_argument_is_refused_at_start_even_next_to_a_listed_model(hera_home, tmp_path):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    add_entry(model)
    other = write(tmp_path, "other.gguf", gguf_bytes(b"z"))
    assert modelpolicy.check_command(["vllm", "serve", str(model)], verify=True)[2] == str(model.resolve())
    for cmd in (["vllm", "serve", str(model), str(other)], ["vllm", "serve", "--model", str(model), str(other)],
                ["llama-server", "-m", str(model), str(other)]):
        with pytest.raises(ModelRefused, match="stray argument|straight after serve"):
            modelpolicy.check_command(cmd, verify=True)


@pytest.mark.parametrize("pid", ["mlx", "llama.cpp", "vllm"])
def test_a_stray_plain_argument_in_extra_args_is_refused_at_load_and_in_the_rendered_launch(locked, pid):
    for extra in (["org/repo"], ["/elsewhere/model"], ["--seed", "4", "org/repo"], ["--x=1", "org/repo"]):
        with pytest.raises(ValueError, match="stray argument"):
            runtimes.parse_overrides({pid: {"extra_args": extra}})
        with pytest.raises(ValueError, match="stray argument"):
            launch(pid, locked[pid], override=PortOverride(extra_args=tuple(extra)))
    assert launch(pid, locked[pid], override=PortOverride(extra_args=("--seed", "4"))).argv[-2:] == ("--seed", "4")
    with pytest.raises(ModelRefused, match="stray argument"):               # the rendered argv itself
        modelpolicy.check_rendered(("vllm", "serve", "/m", "--port", "1", "org/repo"), runtime="vllm")
    modelpolicy.check_rendered(("vllm", "serve", "/m", "--port", "1"), runtime="vllm")


# (2) refused variable names glued into an option
@pytest.mark.parametrize("cmd, name", [
    (["docker", "run", "-eHF_HUB_OFFLINE=0", "some-image"], "HF_HUB_OFFLINE"),            # any program
    (["/opt/launcher", "--env=HF_HUB_OFFLINE=0", "llama-server", "-m", "/m.gguf"], "HF_HUB_OFFLINE"),
    (["nice", "--env=HF_HUB_OFFLINE=0", "llama-server", "-m", "/m.gguf"], "HF_HUB_OFFLINE"),
    (["/opt/launcher", "-eHF_HOME=/x", "mlx_lm.server", "--model", "/m"], "HF_HOME"),
    (["/opt/launcher", "-teVLLM_USE_MODELSCOPE=True", "vllm", "serve", "/m"], "VLLM_USE_MODELSCOPE"),
    (["/opt/launcher", "-E", "hf_token=x", "vllm", "serve", "/m"], "hf_token"),
    (["/opt/launcher", "--env", "HF_HUB_OFFLINE", "mlx_lm.server", "--model", "/m"], "HF_HUB_OFFLINE"),
    (["/opt/launcher", "-e", "LLAMA_ARG_HF_REPO", "llama-server", "-m", "/m.gguf"], "LLAMA_ARG_HF_REPO"),
    (["/opt/launcher", "--preserve-env=PATH,HF_ENDPOINT", "mlx_lm.server", "--model", "/m"], "HF_ENDPOINT"),
    (["/opt/launcher", "--setenv=TRANSFORMERS_OFFLINE=0", "vllm", "serve", "/m"], "TRANSFORMERS_OFFLINE"),
])
def test_a_refused_variable_glued_into_an_option_is_refused(cmd, name):
    with pytest.raises(ValueError, match=f"local_model.command: .*may not set {name}"):
        HostSettings.from_table({"command": cmd})


def test_harmless_glued_variables_and_paths_that_mention_hf_are_kept():
    for cmd in (["/opt/launcher", "-eOMP_NUM_THREADS=4", "llama-server", "-m", "/models/HF_x/m.gguf"],
                ["mlx_lm.server", "--model", "/models/hf_cache_copy", "--port", "{port}"]):
        assert HostSettings.from_table({"command": cmd}).command == tuple(cmd)


# (3) privilege and remote wrappers in front of a runtime are refused
@pytest.mark.parametrize("cmd, name", [
    (["sudo", "llama-server", "-m", "/m.gguf"], "sudo"),
    (["/usr/bin/sudo", "-E", "mlx_lm.server", "--model", "/m"], "sudo"),
    (["doas", "-u", "llm", "vllm", "serve", "/m"], "doas"),
    (["docker", "run", "--gpus", "all", "image", "vllm", "serve", "/m"], "docker"),
    (["podman", "run", "image", "llama-server", "-m", "/m.gguf"], "podman"),
    (["ssh", "gpu-box", "vllm", "serve", "/m"], "ssh"),
    (["env", "A=1", "sudo", "python3", "-m", "mlx_lm.server", "--model", "/m"], "sudo"),
    (["uv", "run", "pkexec", "llama-server", "-m", "/m.gguf"], "pkexec"),
])
def test_privilege_and_remote_wrappers_in_front_of_a_runtime_are_refused(cmd, name):
    with pytest.raises(ValueError, match=f"local_model.command: .*HERA does not start a model server through "
                                         f"{name}.*Remove {name} and run the model server directly"):
        HostSettings.from_table({"command": cmd})


# (4) more ways to run a script HERA cannot see inside: the same warning
@pytest.mark.parametrize("cmd", [
    ["env", "-vS", "mlx_lm.server --model evil/repo"],
    ["env", "--split-string=mlx_lm.server --model evil/repo"],
    ["bash", "start-model.sh"],
    ["/bin/sh", "-s"],
    ["python3", "-"],
    ["python3", "-I", "-", "--port", "{port}"],
    ["perl", "-e", "exec q(server)"],
    ["perl", "-lne", "print"],
    ["ruby", "-e", "exec 'server'"],
    ["node", "-e", "require('child_process')"],
    ["node", "--eval=require('child_process')"],
])
def test_more_script_forms_are_the_escape_hatch_with_the_same_warning(cmd, capsys):
    assert HostSettings.from_table({"command": cmd}).command == tuple(cmd)
    err = capsys.readouterr().err
    assert err.startswith("warning: local_model.command runs") and "HERA cannot see inside it" in err
    assert "none of the model checks apply" in err and "not told to stay offline" in err
    assert modelpolicy.raw_runtime(cmd) == ""


def test_plain_programs_and_modules_are_not_the_escape_hatch(capsys):
    for cmd in (["python3", "-I", "-m", "my_server", "--port", "{port}"], ["env", "-v", "/opt/my-server"],
                ["perl", "server.pl"], ["/opt/my-server", "--port", "{port}"]):
        assert modelpolicy.escape_hatch(cmd) == ""


# (5) python -m <mlx_*, vllm*, llama_cpp.server> is a known runtime
@pytest.mark.parametrize("cmd, match", [
    (["python3", "-m", "mlx_vlm.server", "--mod", "org/repo"], "abbreviates --model"),
    (["python3", "-m", "mlx_vlm.server", "--model", "org/repo"], "not an absolute path"),
    (["python", "-m", "mlx_lm", "server", "--model", "/m"], "stray argument"),
    (["python3", "-m", "vllm.entrypoints.api_server", "--model", "org/repo"], "not an absolute path"),
    (["python3", "-m", "llama_cpp.server", "--model", "org/repo"], "not an absolute path"),
    (["python3", "-m", "llama_cpp.server", "--mod", "/m.gguf"], "abbreviates --model"),
    (["python3", "-m", "llama_cpp.server", "--port", "{port}"], "names no model"),
    (["python3", "-m", "llama_cpp.server", "--model", "/m.gguf", "--config_file", "/c.json"], "selects"),
    (["python3", "-m", "llama_cpp.server", "--model", "/m.gguf", "--hf_model_repo_id", "org/r"], "selects"),
    (["env", "MODEL=/other.gguf", "python3", "-m", "llama_cpp.server", "--model", "/m.gguf"], "MODEL=...: llama_cpp"),
    (["env", "CONFIG_FILE=/c.json", "python3", "-m", "llama_cpp.server", "--model", "/m.gguf"], "CONFIG_FILE"),
])
def test_python_m_mlx_vllm_and_llama_cpp_server_modules_get_the_runtime_rules(cmd, match):
    with pytest.raises(ValueError, match="local_model.command: .*" + match):
        HostSettings.from_table({"command": cmd})


def test_a_python_m_runtime_starts_only_a_listed_model_and_is_told_to_stay_offline(hera_home, tmp_path):
    assert modelpolicy.raw_runtime(["python3", "-m", "mlx_vlm.server"]) == "mlx"
    assert modelpolicy.raw_runtime(["python3", "-m", "vllm.entrypoints.openai.api_server"]) == "vllm"
    assert modelpolicy.raw_runtime(["python3", "-m", "llama_cpp.server"]) == "llama-cpp-python"
    folder = tmp_path / "vlm"
    add_entry(write(folder, "model.safetensors", safetensors_bytes()))
    spawned = []
    with pytest.raises(HostStartError, match="could not start"):
        with _raw_host(tmp_path, ["python3", "-m", "mlx_vlm.server", "--model", str(folder), "--port", "{port}"],
                       spawned).lease():
            pass
    (argv, env), = spawned
    assert argv[4] == str(folder.resolve()) and env["HF_HUB_OFFLINE"] == "1"
    with pytest.raises(ModelRefused, match="this runtime takes one local model file"):
        modelpolicy.check_command(["python3", "-m", "llama_cpp.server", "--model", str(folder)], verify=True)


# (6) wrapper options that fetch code at launch
@pytest.mark.parametrize("cmd", [
    ["uv", "run", "--with", "mlx-lm", "mlx_lm.server", "--model", "/m"],
    ["uv", "run", "--with=mlx-lm", "mlx_lm.server", "--model", "/m"],
    ["uv", "run", "--with-requirements", "r.txt", "mlx_lm.server", "--model", "/m"],
    ["uv", "run", "--index-url", "https://example.invalid/simple", "vllm", "serve", "/m"],
    ["uvx", "--from", "git+https://example.invalid/mlx-lm", "mlx_lm.server", "--model", "/m"],
    ["uvx", "--from", "mlx-lm", "mlx_lm.server", "--model", "/m"],
    ["uvx", "--extra-index-url", "https://example.invalid/simple", "vllm", "serve", "/m"],
    ["pipx", "run", "--spec", "https://example.invalid/vllm.zip", "vllm", "serve", "/m"],
    ["pipx", "run", "--sp", "https://example.invalid/vllm.zip", "vllm", "serve", "/m"],
    ["pipx", "run", "--pip-args=--index-url=https://example.invalid", "vllm", "serve", "/m"],
])
def test_wrapper_options_that_fetch_code_at_launch_are_refused(cmd):
    with pytest.raises(ValueError, match="local_model.command: .*fetches code .* when the model server starts"):
        HostSettings.from_table({"command": cmd})


# (7) the digest reads the descriptor it checked; one lock around every rewrite of models.lock
def test_the_digest_opens_without_following_a_link_and_checks_the_descriptor(hera_home, tmp_path, monkeypatch):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    add_entry(model)
    flags_seen = []
    real_open = os.open

    def spy(path, flags, *a, **k):
        if Path(path) == model:
            flags_seen.append(flags)
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(modelpolicy.os, "open", spy)
    if hasattr(os, "O_NOFOLLOW"):
        real_lstat = os.lstat
        monkeypatch.setattr(modelpolicy.os, "lstat", lambda p, *a, **k: pytest.fail("checked by path")
                            if str(p) == str(model) else real_lstat(p, *a, **k))
    assert check_model_file(model)[0] == sha(gguf_bytes())
    monkeypatch.undo()
    assert flags_seen and all(f & getattr(os, "O_NOFOLLOW", 0) == getattr(os, "O_NOFOLLOW", 0) for f in flags_seen)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo (POSIX)")
def test_a_fifo_named_like_a_model_is_refused_without_waiting(hera_home, tmp_path):
    os.mkfifo(tmp_path / "m.gguf")
    with pytest.raises(ModelRefused, match="not a regular file"):
        add_entry(tmp_path / "m.gguf")


def test_a_second_writer_waits_for_the_lock_and_none_loses_an_entry(hera_home, tmp_path, monkeypatch):
    from hera import compat
    if compat.lock_backend() is None:
        pytest.skip("no file-lock support on this platform")
    import threading
    files = [write(tmp_path, f"m{i}.gguf", gguf_bytes(bytes([65 + i]))) for i in range(8)]
    errors = []

    def add(f):
        try:
            add_entry(f)
        except Exception as e:                                   # noqa: BLE001 (reported below)
            errors.append(e)
    threads = [threading.Thread(target=add, args=(f,)) for f in files]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(json.loads((hera_home / "models.lock").read_text())["models"]) == 8


def test_a_held_lock_refuses_add_and_remove_and_changes_nothing(hera_home, tmp_path, monkeypatch):
    from hera import compat
    if compat.lock_backend() is None:
        pytest.skip("no file-lock support on this platform")
    digest, _ = add_entry(write(tmp_path, "a.gguf", gguf_bytes(b"a")))
    before = (hera_home / "models.lock").read_bytes()
    monkeypatch.setattr(modelpolicy, "LOCK_WAIT_S", 0.1)
    with compat.try_lock_exclusive(modelpolicy._guard_path(hera_home / "models.lock")):
        with pytest.raises(ModelRefused, match="another hera model command is changing models.lock"):
            add_entry(write(tmp_path, "b.gguf", gguf_bytes(b"b")))
        with pytest.raises(ModelRefused, match="another hera model command"):
            modelpolicy.remove_entry(digest)
    assert (hera_home / "models.lock").read_bytes() == before
    modelpolicy.remove_entry(digest)                                   # released: it works again
    assert json.loads((hera_home / "models.lock").read_text())["models"] == {}
