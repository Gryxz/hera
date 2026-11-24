"""SEC.3b: `hera model add | list | remove`, the owner's way to fill models.lock. Invented model files only."""
import json
import os

import pytest

from hera import cli, modelpolicy
from hera.modelpolicy import check_model, check_model_file
from test_models_lock import PICKLE, gguf_bytes, safetensors_bytes, sha, write


def run(capsys, *args):
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def lock_models(home):
    p = home / "models.lock"
    return json.loads(p.read_text())["models"] if p.exists() else {}


def test_add_a_gguf_file_prints_name_format_size_and_fingerprint_and_stores_no_path(hera_home, tmp_path, capsys):
    data = gguf_bytes()
    model = write(tmp_path / "private-folder", "qwen3-8b-q4.gguf", data)
    code, out, err = run(capsys, "model", "add", str(model))
    assert code == 0 and err == ""
    assert "qwen3-8b-q4.gguf" in out and "format: gguf" in out and f"{len(data)} bytes" in out and sha(data) in out
    assert lock_models(hera_home) == {sha(data): {"name": "qwen3-8b-q4.gguf", "format": "gguf", "size": len(data)}}
    text = (hera_home / "models.lock").read_text()
    assert "private-folder" not in text and str(tmp_path) not in text
    assert check_model_file(model)[0] == sha(data)                    # HERA may now load it


def test_add_an_mlx_model_folder_adds_every_weight_file_and_the_folder_then_passes(hera_home, tmp_path, capsys,
                                                                                     monkeypatch):
    folder = tmp_path / "models" / "Qwen3-8B-4bit"
    a, b = safetensors_bytes(b"a"), safetensors_bytes(b"b")
    write(folder, "model-00001-of-00002.safetensors", a)
    write(folder, "model-00002-of-00002.safetensors", b)
    write(folder, "config.json", b"{}")
    write(folder, "tokenizer.json", b"{}")
    monkeypatch.chdir(tmp_path / "models")                            # a relative path is fine for adding
    code, out, _ = run(capsys, "model", "add", "Qwen3-8B-4bit")
    assert code == 0
    assert "model folder Qwen3-8B-4bit: 2 file(s)" in out and sha(a) in out and sha(b) in out
    assert "format: safetensors" in out
    models = lock_models(hera_home)
    assert set(models) == {sha(a), sha(b)}
    assert {m["note"] for m in models.values()} == {"part of the model folder Qwen3-8B-4bit"}
    path, digests = check_model(str(folder), file_only=False)
    assert path == folder.resolve() and set(digests) == {sha(a), sha(b)}


@pytest.mark.parametrize("suffix", [".bin", ".pt", ".pth", ".pkl", ".ckpt"])
def test_pickle_formats_are_refused_with_a_download_first_message(hera_home, tmp_path, capsys, suffix):
    model = write(tmp_path, "pytorch_model" + suffix, PICKLE)
    code, out, err = run(capsys, "model", "add", str(model))
    assert code == 2 and out == ""
    assert "pickle format, which can run code" in err and "Download it first" in err
    assert lock_models(hera_home) == {}


def test_a_folder_with_a_pickle_file_adds_nothing(hera_home, tmp_path, capsys):
    folder = tmp_path / "m"
    write(folder, "model.safetensors", safetensors_bytes())
    write(folder, "pytorch_model.bin", PICKLE)
    code, _, err = run(capsys, "model", "add", str(folder))
    assert code == 2 and "pickle file" in err and "Download it first" in err
    assert lock_models(hera_home) == {}                               # not even the good file


def test_a_shortcut_is_refused_and_so_is_a_download_cache_folder(hera_home, tmp_path, capsys):
    real = write(tmp_path / "real", "m.gguf", gguf_bytes())
    os.symlink(real, tmp_path / "link.gguf")
    code, _, err = run(capsys, "model", "add", str(tmp_path / "link.gguf"))
    assert code == 2 and "shortcut (a symbolic link)" in err and "Download it first" in err
    os.symlink(tmp_path / "real", tmp_path / "linked-folder")
    code, _, err = run(capsys, "model", "add", str(tmp_path / "linked-folder"))
    assert code == 2 and "shortcut" in err
    # the Hugging Face cache: snapshot files are links into a blobs folder
    snap = tmp_path / "hub" / "snapshots" / "abc"
    blob = write(tmp_path / "hub" / "blobs", "0123", safetensors_bytes())
    snap.mkdir(parents=True)
    os.symlink(blob, snap / "model.safetensors")
    code, _, err = run(capsys, "model", "add", str(snap))
    assert code == 2 and "symbolic link" in err and "download cache" in err and "Download it first" in err
    assert lock_models(hera_home) == {}


@pytest.mark.parametrize("name", ["mlx-community/Qwen3-8B-4bit", "https://example.invalid/m.gguf",
                                  "hf://mlx-community/Qwen3-8B-4bit"])
def test_a_repo_id_or_web_address_is_refused_with_a_download_first_message(hera_home, tmp_path, capsys,
                                                                          monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    code, out, err = run(capsys, "model", "add", name)
    assert code == 2 and out == ""
    assert "Download it first" in err and "hera model add ~/models/<name>" in err
    assert lock_models(hera_home) == {}


def test_a_missing_path_and_other_formats_are_refused(hera_home, tmp_path, capsys):
    code, _, err = run(capsys, "model", "add", str(tmp_path / "gone.gguf"))
    assert code == 2 and "no such file or folder" in err
    code, _, err = run(capsys, "model", "add", str(write(tmp_path, "w.npz", b"x")))
    assert code == 2 and "only .gguf and .safetensors" in err
    code, _, err = run(capsys, "model", "add", str(write(tmp_path, "fake.gguf", b"not a gguf at all" * 3)))
    assert code == 2 and "does not start like a gguf file" in err
    assert lock_models(hera_home) == {}


def test_list_shows_the_entries_and_an_empty_list_says_how_to_add(hera_home, tmp_path, capsys):
    code, out, _ = run(capsys, "model", "list")
    assert code == 0 and "No models are allowed yet" in out and "hera model add" in out
    data = gguf_bytes()
    run(capsys, "model", "add", str(write(tmp_path, "tiny.gguf", data)))
    code, out, _ = run(capsys, "model", "list")
    assert code == 0 and "tiny.gguf" in out and "gguf" in out and sha(data)[:19] in out
    assert "1 allowed model file(s)" in out


def test_remove_asks_first_and_keeps_the_entry_unless_the_owner_says_yes(hera_home, tmp_path, capsys, monkeypatch):
    data = gguf_bytes()
    run(capsys, "model", "add", str(write(tmp_path, "tiny.gguf", data)))
    prefix = sha(data)[7:15]
    asked = []
    monkeypatch.setattr("builtins.input", lambda q: asked.append(q) or "n")
    code, out, _ = run(capsys, "model", "remove", prefix)
    assert code == 1 and "Nothing removed" in out and "tiny.gguf" in asked[0]
    assert sha(data) in lock_models(hera_home)

    def no_input(q):
        raise EOFError
    monkeypatch.setattr("builtins.input", no_input)                     # no one to answer: nothing removed
    assert run(capsys, "model", "remove", prefix)[0] == 1 and sha(data) in lock_models(hera_home)
    monkeypatch.setattr("builtins.input", lambda q: "yes")
    code, out, _ = run(capsys, "model", "remove", "sha256:" + prefix)
    assert code == 0 and "Removed tiny.gguf" in out and lock_models(hera_home) == {}
    with pytest.raises(modelpolicy.ModelRefused, match="not in models.lock"):
        check_model_file(tmp_path / "tiny.gguf")


def test_remove_with_yes_does_not_ask_and_a_bad_prefix_removes_nothing(hera_home, tmp_path, capsys, monkeypatch):
    a, b = gguf_bytes(b"a"), gguf_bytes(b"b")
    run(capsys, "model", "add", str(write(tmp_path, "a.gguf", a)))
    run(capsys, "model", "add", str(write(tmp_path, "b.gguf", b)))

    def boom(q):
        raise AssertionError("asked")
    monkeypatch.setattr("builtins.input", boom)
    assert run(capsys, "model", "remove", "abc")[0] == 2                  # too short
    assert run(capsys, "model", "remove", "zzzzzzzz")[0] == 2             # not hex
    code, _, err = run(capsys, "model", "remove", "ffffff" if not sha(a)[7:].startswith("ffffff") else "000000")
    assert code == 2 and "no allowed model" in err
    assert len(lock_models(hera_home)) == 2
    code, out, _ = run(capsys, "model", "remove", sha(a)[7:20], "--yes")
    assert code == 0 and "Removed a.gguf" in out and set(lock_models(hera_home)) == {sha(b)}


def test_remove_refuses_a_prefix_that_matches_more_than_one_model(hera_home, tmp_path, capsys):
    good = {"name": "x.gguf", "format": "gguf", "size": 1}
    (hera_home / "models.lock").write_text(json.dumps({"version": 1, "notes": "", "models": {
        "sha256:" + "ab" * 32: good, "sha256:" + "ababab" + "cd" * 29: {**good, "name": "y.gguf"}}}))
    code, _, err = run(capsys, "model", "remove", "ababab", "--yes")
    assert code == 2 and "more than one model matches" in err and "x.gguf" in err and "y.gguf" in err
    assert len(lock_models(hera_home)) == 2


def test_add_and_remove_wait_for_another_model_command_and_say_so_plainly(hera_home, tmp_path, capsys, monkeypatch):
    from hera import compat
    if compat.lock_backend() is None:
        pytest.skip("no file-lock support on this platform")
    a = gguf_bytes(b"a")
    run(capsys, "model", "add", str(write(tmp_path, "a.gguf", a)))
    monkeypatch.setattr(modelpolicy, "LOCK_WAIT_S", 0.1)
    with compat.try_lock_exclusive(modelpolicy._guard_path(hera_home / "models.lock")):
        code, out, err = run(capsys, "model", "add", str(write(tmp_path, "b.gguf", gguf_bytes(b"b"))))
        assert code == 2 and out == "" and "Not added: another hera model command is changing models.lock" in err
        code, out, err = run(capsys, "model", "remove", sha(a)[7:20], "--yes")
        assert code == 2 and "another hera model command" in err
    assert set(lock_models(hera_home)) == {sha(a)}
    assert run(capsys, "model", "add", str(tmp_path / "b.gguf"))[0] == 0
    assert set(lock_models(hera_home)) == {sha(a), sha(gguf_bytes(b"b"))}


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW (POSIX)")
def test_add_reads_the_file_by_descriptor_not_by_a_second_path_lookup(hera_home, tmp_path, capsys, monkeypatch):
    model = write(tmp_path, "m.gguf", gguf_bytes())
    want = os.stat(model)
    real_open, real_fstat = os.open, os.fstat
    opened, checked = [], []

    def spy_open(path, flags, *a, **k):
        fd = real_open(path, flags, *a, **k)
        if str(path) == str(model.resolve()):
            opened.append((fd, flags))
        return fd

    def spy_fstat(fd):
        st = real_fstat(fd)
        checked.append((fd, st.st_ino))
        return st
    monkeypatch.setattr(modelpolicy.os, "open", spy_open)
    monkeypatch.setattr(modelpolicy.os, "fstat", spy_fstat)
    code, out, _ = run(capsys, "model", "add", str(model))
    monkeypatch.undo()
    assert code == 0 and sha(gguf_bytes()) in out
    (fd, flags), = opened                                              # opened once, never following a link
    assert flags & os.O_NOFOLLOW and (fd, want.st_ino) in checked      # and that descriptor is what was checked
