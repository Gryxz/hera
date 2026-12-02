"""Model loader policy and `models.lock` (SEC.3): which model files a local runtime may ever load.

The rule, in the order it is checked (`check_model_file`):

1. The file name must end in `.gguf` or `.safetensors`. Pickle formats (`.bin`, `.pt`, `.pth`, `.pkl`,
   `.pickle`, `.ckpt`) are refused by name, before the file is opened at all.
2. The file is read as plain bytes, in chunks, to compute its SHA-256. Nothing parses it: the only
   bytes looked at are the first 9, kept from the same read.
3. The digest must be listed in `<HERA_HOME>/models.lock`. A missing lock file allows nothing.
4. The first bytes must match the format: GGUF starts with `GGUF`; safetensors starts with an 8-byte
   little-endian header length followed by the JSON `{`. The extension, the bytes and the lock entry
   must all name the same format, and the size must match the entry.

Only after all four may a runtime be started on the file. A model folder (MLX, vLLM) passes when it
holds at least one weight file, every weight file passes the rule above, and it holds no pickle file,
no other weight-like file (`.npz`, `.h5`, `.onnx`, ...), no Python or native code and no symbolic link
of any kind. Anything else the runtime would load (a Hugging Face repo id, a URL, a relative path) is
refused: its bytes cannot be checked before the runtime parses them. The model is named by an absolute
path; `check_model` returns the resolved real path, and that path (never the configured string) is
what goes on the runtime's command line.

Nothing else on a command line may choose what is loaded: `flag_problem` refuses every model-,
adapter-, LoRA-, draft-model-, projector-, tokenizer-, repo-, URL-, download- and plugin-selecting flag,
in every spelling (`--flag=value`, `_` for `-`, any case) and, for runtimes parsed by Python's argparse
(MLX, vLLM), every abbreviation of one. It is a deny-list (see docs/MODELHOST.md for why), shared by
`extra_args` (runtimes.py) and a raw `command` (`check_command`). llama.cpp's `--rpc` (work sent to
other machines over the network, outside HERA's gateway) is refused the same way. The child of a runtime
port, and of a raw command that runs a known runtime, also gets `OFFLINE_ENV`, so a model that vanishes
after the check cannot turn into a download.

A raw command is searched for a known runtime executable (`mlx_lm.server`, `llama-server`, `vllm`, ...;
by base name) or `python -m` module (`mlx_*`, `vllm*`, `llama_cpp.server`) at any position, so a wrapper
(`env`, `uv run`, `python -m`) does not hide it; the model and flag rules apply to what follows it, and no
stray plain argument may follow it (vLLM lets one replace --model; `vllm serve` takes its model straight
after `serve`). In front of it, privilege and remote wrappers (`sudo`, `docker`, `ssh`, ...) and options
that fetch code at launch (`uv run --with`, `uvx --from`, `pipx run --spec`, ...) are refused. A token that
sets a Hugging Face, llama.cpp, vLLM, transformers or mlx_lm variable is refused, also when the name is glued
into an option (`-eHF_HUB_OFFLINE=0`, `--env=...`). A shell (`sh -c`, `bash x.sh`, `sh -s`), `python -c` /
`python -`, `env -S` (any cluster with S) or `perl/ruby/node -e` script is the owner's escape hatch: HERA
cannot see inside it, and says so with a warning at config load.

`trust_remote_code` can never be set: `check_no_remote_code` refuses any argv token, environment
variable name or value, or configuration key that mentions it (any case, `-` or `_`).

The lock file is JSON, written atomically, and holds no machine path; files are referenced by digest:

    {"version": 1,
     "notes": "...",
     "models": {"sha256:<64 hex>": {"name": "qwen3-8b-q4.gguf", "format": "gguf", "size": 123,
                                    "note": "optional"}}}

Add an entry with `hera model add <file or folder>` (`add_model`), or `add_entry(path, name=..., note=...)`
for one file; `hera model list` and `hera model remove` show and remove entries. Every read-modify-write
of the lock holds an exclusive lock (`compat.try_lock_exclusive` on `.models-lock.guard`). A model file is
opened once with O_NOFOLLOW and the descriptor is checked (fstat) and hashed. Standard library only;
no network; no clock.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Mapping

from .paths import hera_home

LOCK_NAME = "models.lock"
LOCK_VERSION = 1
FORMATS = ("gguf", "safetensors")
SUFFIX_FORMAT = {".gguf": "gguf", ".safetensors": "safetensors"}
PICKLE_SUFFIXES = (".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt")
CODE_SUFFIXES = (".py", ".pyc", ".so", ".dylib")
# Weights in a format HERA does not allow (a runtime might still load them): refused inside a model folder.
WEIGHT_LIKE_SUFFIXES = (".npz", ".npy", ".h5", ".hdf5", ".msgpack", ".onnx", ".tflite", ".pb", ".ot",
                        ".ggml", ".ggjt", ".llamafile", ".joblib", ".keras", ".nemo", ".mlmodel",
                        ".pdparams", ".params", ".zip", ".tar", ".tgz", ".gz", ".xz", ".zst", ".7z")
GGUF_MAGIC = b"GGUF"
CHUNK = 1 << 20
_HEAD = 9
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_ENTRY_KEYS = frozenset({"name", "format", "size", "note"})
_TOP_KEYS = frozenset({"version", "notes", "models"})
_REMOTE_CODE = "trust_remote_code"
DEFAULT_NOTES = ("Model files HERA's local runtimes may load, by SHA-256 digest. A file whose digest is not "
                 "here is refused before any runtime reads it. Only GGUF and safetensors are allowed. "
                 "Add a model with `hera model add <file or folder>` (or hera.modelpolicy.add_entry). "
                 "No paths are stored.")
HOW_TO_ADD = "add it with: hera model add <model file or folder> (or hera.modelpolicy.add_entry)"
DOWNLOAD_FIRST = ("HERA only adds a model that is already on this computer as normal files. Download it first "
                  "into a folder of its own, with the download tool that comes with MLX (for example: hf download "
                  "<repo id> --local-dir ~/models/<name>; older versions: huggingface-cli download), then run: "
                  "hera model add ~/models/<name>")


class ModelRefused(ValueError):
    """The model (or the launch) is not allowed. A ValueError, so every launch path that refuses a bad
    command already refuses this."""


def lock_path() -> Path:
    return hera_home() / LOCK_NAME


# ---- trust_remote_code --------------------------------------------------------------------------------
def _mentions_remote_code(text: str) -> bool:
    return _REMOTE_CODE in str(text).lower().replace("-", "_")


def check_no_remote_code(argv=(), env=(), config: Mapping | None = None) -> None:
    """Refuse any argv token, environment variable (name or value) or configuration key, at any depth,
    that mentions trust_remote_code. Its value does not matter: it can never be set."""
    for a in argv:
        if _mentions_remote_code(a):
            raise ModelRefused(f"{a!r}: trust_remote_code can never be set (it runs code shipped with a model)")
    for k, v in (env.items() if isinstance(env, Mapping) else env):
        if _mentions_remote_code(k) or _mentions_remote_code(v):
            raise ModelRefused(f"environment variable {k}: trust_remote_code can never be set")
    if config is not None:
        _check_config(config, "")


def _check_config(node, where: str) -> None:
    if isinstance(node, Mapping):
        for k, v in node.items():
            key = f"{where}.{k}" if where else str(k)
            if _mentions_remote_code(k):
                raise ModelRefused(f"{key}: trust_remote_code can never be set")
            _check_config(v, key)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _check_config(v, where)
    elif isinstance(node, str) and _mentions_remote_code(node):
        raise ModelRefused(f"{where or 'a setting'}: {node!r}: trust_remote_code can never be set")


# ---- reading a file without parsing it ---------------------------------------------------------------
def _suffix_format(path: Path) -> str:
    """The format the file name claims; refuses pickle formats and anything not GGUF or safetensors,
    without opening the file."""
    suffix = path.suffix.lower()
    if suffix in PICKLE_SUFFIXES:
        raise ModelRefused(f"{path.name}: {suffix} is a pickle format, which can run code when loaded; "
                           "only GGUF and safetensors are allowed")
    fmt = SUFFIX_FORMAT.get(suffix)
    if fmt is None:
        raise ModelRefused(f"{path.name}: only .gguf and .safetensors model files are allowed")
    return fmt


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_OPEN_FLAGS = _NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


def _open_no_follow(path, flags):
    """The `opener` for open(): never follows a final symbolic link (O_NOFOLLOW) and never waits on a
    FIFO (O_NONBLOCK). What was opened is then checked by fstat of the descriptor, not by its path."""
    return os.open(path, flags | _OPEN_FLAGS)


def _digest(path: Path) -> tuple[str, int, bytes]:
    """("sha256:<hex>", size, first bytes) from one streamed read of a regular file. The file is opened
    once without following a link, and the descriptor that is read is the one checked (fstat): a path
    re-pointed between a check and the open cannot slip another file in."""
    def is_link() -> ModelRefused:
        return ModelRefused(f"{path.name}: is a symbolic link; name the real file (a link can be re-pointed "
                            "after the check)")
    before = None
    if not _NOFOLLOW:                                    # OS: no O_NOFOLLOW (native Windows): lstat, then compare
        try:
            before = os.lstat(path)
        except OSError as e:
            raise ModelRefused(f"{path.name}: cannot read the model file ({type(e).__name__})") from None
        if stat.S_ISLNK(before.st_mode):
            raise is_link()
    h = hashlib.sha256()
    head = b""
    size = 0
    try:
        f = open(path, "rb", opener=_open_no_follow)
    except OSError as e:
        if os.path.islink(path):                         # O_NOFOLLOW refused it (ELOOP; EMLINK on FreeBSD)
            raise is_link() from None
        raise ModelRefused(f"{path.name}: cannot read the model file ({type(e).__name__})") from None
    try:
        with f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ModelRefused(f"{path.name}: not a regular file")
            if before is not None and (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
                raise ModelRefused(f"{path.name}: the file changed while it was opened; try again")
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                if len(head) < _HEAD:
                    head += chunk[:_HEAD - len(head)]
                h.update(chunk)
                size += len(chunk)
    except OSError as e:
        raise ModelRefused(f"{path.name}: cannot read the model file ({type(e).__name__})") from None
    return "sha256:" + h.hexdigest(), size, head


def sniff_format(head: bytes, size: int) -> str | None:
    """"gguf" | "safetensors" | None from the first bytes only (no parsing past the first JSON byte)."""
    if head[:4] == GGUF_MAGIC:
        return "gguf"
    if len(head) >= _HEAD and head[8:9] == b"{":
        n = int.from_bytes(head[:8], "little")
        if 2 <= n <= size - 8:
            return "safetensors"
    return None


# ---- the lock file ----------------------------------------------------------------------------------------
def _validate_lock(data) -> dict:
    if not isinstance(data, dict) or set(data) - _TOP_KEYS or data.get("version") != LOCK_VERSION:
        raise ModelRefused(f"{LOCK_NAME}: not a version {LOCK_VERSION} lock file (keys: version, notes, models)")
    notes = data.get("notes", "")
    if not (isinstance(notes, str) or (isinstance(notes, list) and all(isinstance(n, str) for n in notes))):
        raise ModelRefused(f"{LOCK_NAME}: notes must be text or a list of text")
    models = data.get("models", {})
    if not isinstance(models, dict):
        raise ModelRefused(f"{LOCK_NAME}: models must be a table of digest -> entry")
    for digest, e in models.items():
        if not _DIGEST.fullmatch(str(digest)):
            raise ModelRefused(f"{LOCK_NAME}: {digest!r} is not a sha256:<64 lowercase hex> digest")
        if not isinstance(e, dict) or set(e) - _ENTRY_KEYS or not {"name", "format", "size"} <= set(e):
            raise ModelRefused(f"{LOCK_NAME}: {digest}: an entry is {{name, format, size}} and an optional note")
        name = e["name"]
        if not isinstance(name, str) or not name or any(c in name for c in "/\\\0") or name.startswith("~"):
            raise ModelRefused(f"{LOCK_NAME}: {digest}: name must be a plain file name, never a path")
        if e["format"] not in FORMATS:
            raise ModelRefused(f"{LOCK_NAME}: {digest}: format must be one of {', '.join(FORMATS)}")
        if not isinstance(e["size"], int) or isinstance(e["size"], bool) or e["size"] < 0:
            raise ModelRefused(f"{LOCK_NAME}: {digest}: size must be a whole number of bytes")
        if not isinstance(e.get("note", ""), str):
            raise ModelRefused(f"{LOCK_NAME}: {digest}: note must be text")
    return data


def load_lock(path: Path | None = None) -> dict | None:
    """The validated lock, or None when there is no lock file (which allows nothing)."""
    path = path or lock_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ModelRefused(f"{LOCK_NAME}: cannot read it ({type(e).__name__})") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ModelRefused(f"{LOCK_NAME}: not valid JSON") from None
    return _validate_lock(data)


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=f".{LOCK_NAME}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return                                   # a platform without directory fsync
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _entry_for(path: Path, name: str, note: str) -> tuple[str, dict]:
    fmt = _suffix_format(path)
    digest, size, head = _digest(path)
    sniffed = sniff_format(head, size)
    if sniffed != fmt:
        raise ModelRefused(f"{path.name}: the file does not start like a {fmt} file")
    entry = {"name": name or path.name, "format": fmt, "size": size}
    if note:
        entry["note"] = note
    return digest, entry


LOCK_WAIT_S = 10.0                                   # how long a second `hera model` command waits its turn


def _guard_path(lock: Path) -> Path:
    """The file that is locked while models.lock is read and rewritten. Not models.lock itself: the
    rewrite replaces that file, so a lock on it would be on the old copy (".models-lock.guard")."""
    return lock.parent / ("." + lock.name.replace(".", "-") + ".guard")


def _update(lock: Path | None, change):
    """One read-modify-write of the lock, under an exclusive lock (compat.try_lock_exclusive), so two
    `hera model` commands at once cannot lose each other's entries. `change(models)` edits the table
    in place and returns the result; the lock is then rewritten once, atomically."""
    import time
    from . import compat
    lock = lock or lock_path()
    held = None
    if compat.lock_backend() is not None:                # none: run without, as compat says
        lock.parent.mkdir(parents=True, exist_ok=True)
        waited = 0.0
        while held is None:
            try:
                held = compat.try_lock_exclusive(_guard_path(lock))
            except compat.LockBusy:
                if waited >= LOCK_WAIT_S:
                    raise ModelRefused(f"another hera model command is changing {LOCK_NAME} right now; "
                                       "try again when it has finished") from None
                time.sleep(0.05)
                waited += 0.05
    try:
        data = load_lock(lock) or {"version": LOCK_VERSION, "notes": DEFAULT_NOTES, "models": {}}
        models = dict(data.get("models", {}))
        result = change(models)
        _write_atomic(lock, _validate_lock({**data, "models": models}))
        return result
    finally:
        if held is not None:
            held.close()


def _store(lock: Path | None, add=(), remove=()) -> None:
    """One atomic, locked rewrite of the lock: entries added, digests removed."""
    def change(models: dict) -> None:
        for digest in remove:
            models.pop(digest, None)
        for digest, entry in add:
            models[digest] = entry
    _update(lock, change)


def add_entry(file, *, name: str = "", note: str = "", lock: Path | None = None) -> tuple[str, dict]:
    """Add one model file to the lock (atomically) and return (digest, entry). The file must already
    be GGUF or safetensors by name and by its first bytes; only its digest, plain name, format and size
    are stored. Adding the same bytes again replaces the name and note."""
    digest, entry = _entry_for(Path(file), name, note)
    _store(lock, add=[(digest, entry)])
    return digest, entry


def add_model(model, *, lock: Path | None = None) -> tuple[Path, tuple[tuple[str, dict], ...]]:
    """`hera model add`: (the real path, its entries). A local .gguf or .safetensors file, or a model
    folder (every weight file in it, under the same rules as `check_model_dir`; each entry's note names
    the folder). Refused: a repo id or URL (download it first), a symbolic link, a pickle format, and a
    folder holding links, pickle files, code or other weight formats. Every file is read before the lock
    is written, once, atomically: a refusal adds nothing."""
    text = str(model)
    if not text or "\0" in text:
        raise ModelRefused("no model is named")
    if "://" in text:
        raise ModelRefused(f"{text!r} is a web address. " + DOWNLOAD_FIRST)
    path = Path(text).expanduser()
    if os.path.islink(path):
        raise ModelRefused(f"{path.name}: is a shortcut (a symbolic link), which can be re-pointed later; "
                           "add the real file or folder it points to. " + DOWNLOAD_FIRST)
    if not os.path.lexists(path):
        if not path.is_absolute() and not text.startswith((".", "~")) and text.count("/") == 1:
            raise ModelRefused(f"{text!r} looks like a model name on Hugging Face, not a file on this "
                               "computer. " + DOWNLOAD_FIRST)
        raise ModelRefused(f"{text!r}: no such file or folder on this computer")
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ModelRefused(f"{text!r}: cannot open it") from None
    if real.is_dir():
        try:
            files = _weight_files(real)
        except ModelRefused as e:
            if "link" in str(e):
                raise ModelRefused(f"{e}. A folder made by a download cache (such as Hugging Face's) holds "
                                   "such links. " + DOWNLOAD_FIRST) from None
            if "pickle" in str(e):
                raise ModelRefused(f"{e}. " + DOWNLOAD_FIRST) from None
            raise
        entries = tuple(_entry_for(p, "", f"part of the model folder {real.name}") for p in files)
    else:
        try:
            entries = (_entry_for(real, "", ""),)
        except ModelRefused as e:
            if "pickle" not in str(e):
                raise
            raise ModelRefused(f"{e}. Get the .safetensors or .gguf version of the model instead. "
                               + DOWNLOAD_FIRST) from None
    _store(lock, add=entries)
    return real, entries


def remove_entry(digest: str, *, lock: Path | None = None) -> dict:
    """Remove one digest from the lock (atomically, under the same lock as adding); its entry, or
    ModelRefused when it is not there."""
    def change(models: dict) -> dict:
        entry = models.pop(digest, None)
        if entry is None:
            raise ModelRefused(f"{digest} is not in {LOCK_NAME}")
        return dict(entry)
    return _update(lock, change)


# ---- the policy -----------------------------------------------------------------------------------------------
def check_model_file(file, *, lock: Path | None = None) -> tuple[str, dict]:
    """(digest, lock entry) when the file may be loaded; ModelRefused otherwise. No parser runs: the
    file is only streamed through SHA-256, and only its first 9 bytes are looked at, after the digest
    is found in the lock."""
    path = Path(file)
    fmt = _suffix_format(path)
    lock = lock or lock_path()
    data = load_lock(lock)
    if data is None:
        raise ModelRefused(f"{path.name}: there is no {LOCK_NAME} in HERA_HOME, so no model may be loaded; "
                           + HOW_TO_ADD)
    digest, size, head = _digest(path)
    entry = data["models"].get(digest)
    if entry is None:
        raise ModelRefused(f"{path.name}: its digest {digest} is not in {LOCK_NAME}; " + HOW_TO_ADD)
    if entry["format"] != fmt or entry["size"] != size:
        raise ModelRefused(f"{path.name}: does not match its {LOCK_NAME} entry (format or size)")
    if sniff_format(head, size) != fmt:
        raise ModelRefused(f"{path.name}: the file does not start like a {fmt} file")
    return digest, dict(entry)


def check_model_dir(folder, *, lock: Path | None = None) -> tuple[tuple[str, dict], ...]:
    """Every weight file in a model folder passes `check_model_file`; no pickle, other weight-like
    file, code or symbolic link (file or folder) anywhere in it."""
    return tuple(check_model_file(p, lock=lock) for p in _weight_files(Path(folder)))


def _weight_files(root: Path) -> list[Path]:
    """The GGUF and safetensors files of a model folder, sorted; ModelRefused when anything in it is a
    symbolic link, a pickle file, code or weights in another format, or when it holds no weights."""
    weights: list[Path] = []
    def unreadable(e: OSError) -> None:
        raise ModelRefused(f"{root.name}: a part of the model folder cannot be read ({type(e).__name__})")
    for dirpath, dirnames, filenames in os.walk(root, onerror=unreadable, followlinks=False):
        for d in dirnames:
            if os.path.islink(os.path.join(dirpath, d)):
                raise ModelRefused(f"{d}: a linked folder inside the model folder cannot be checked")
        for n in sorted(filenames):
            full = os.path.join(dirpath, n)
            if os.path.islink(full):
                raise ModelRefused(f"{n}: a symbolic link inside the model folder cannot be checked (it can "
                                   "be re-pointed after the check); copy the real file in")
            low = n.lower()
            if low.endswith(PICKLE_SUFFIXES):
                raise ModelRefused(f"{n}: the model folder holds a pickle file, which can run code when "
                                   "loaded; remove it (only GGUF and safetensors are allowed)")
            if low.endswith(CODE_SUFFIXES):
                raise ModelRefused(f"{n}: the model folder holds code; HERA never runs code shipped with a model")
            if low.endswith(WEIGHT_LIKE_SUFFIXES):
                raise ModelRefused(f"{n}: the model folder holds weights in a format HERA does not allow; "
                                   "remove it (only GGUF and safetensors are allowed)")
            if low.endswith(tuple(SUFFIX_FORMAT)):
                weights.append(Path(dirpath) / n)
    if not weights:
        raise ModelRefused(f"{root.name}: no .gguf or .safetensors file in the model folder")
    return sorted(weights)


_UNCHECKED = "a repo id or URL would be downloaded and loaded unchecked"


def resolve_model_path(model: str) -> Path:
    """The real, absolute path of a local model file or folder (symbolic links in the path resolved);
    ModelRefused for a URL, a repo id, a relative path or a path that does not exist."""
    if not isinstance(model, str) or not model or "\0" in model:
        raise ModelRefused("no model is named")
    if "://" in model:
        raise ModelRefused(f"{model!r} is a URL: HERA only loads model files listed in {LOCK_NAME} ({_UNCHECKED})")
    path = Path(model).expanduser()
    if not path.is_absolute():
        raise ModelRefused(f"{model!r} is not an absolute path to a local model file or folder: HERA only loads "
                           f"model files listed in {LOCK_NAME} (a relative path depends on the working folder; "
                           f"{_UNCHECKED})")
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ModelRefused(f"{model!r} is not a local model file or folder that exists: HERA only loads model "
                           f"files listed in {LOCK_NAME} ({_UNCHECKED})") from None


def check_model(model: str, *, file_only: bool, lock: Path | None = None) -> tuple[Path, tuple[str, ...]]:
    """(the resolved real path, the digests of what a runtime will load from it), or ModelRefused.
    `file_only`: the runtime takes one local file (llama.cpp). Otherwise a local file or model folder;
    never a repo id, URL or relative path. Put the returned path, not `model`, on the command line."""
    path = resolve_model_path(model)
    if path.is_dir():
        if file_only:
            raise ModelRefused(f"{path.name}: is a folder; this runtime takes one local model file")
        return path, tuple(d for d, _ in check_model_dir(path, lock=lock))
    return path, (check_model_file(path, lock=lock)[0],)


# ---- command-line flags that would choose what a runtime loads -----------------------------------------------
# The child of a runtime port never downloads: huggingface_hub (MLX, vLLM, transformers) and llama.cpp
# are told to stay offline, and ModelScope is kept off (it is only used when these say "true").
OFFLINE_ENV = (("HF_HUB_OFFLINE", "1"), ("TRANSFORMERS_OFFLINE", "1"), ("LLAMA_ARG_OFFLINE", "1"),
               ("MLXLM_USE_MODELSCOPE", "False"), ("VLLM_USE_MODELSCOPE", "False"))
MODEL_FLAGS = frozenset({"-m", "--model"})          # the model itself (a raw command: a locked local path)
ARGPARSE_RUNTIMES = ("mlx", "vllm", "llama-cpp-python")   # Python argparse: an unambiguous prefix IS the flag
# llama.cpp short spellings (tools/server/README.md, read 2026-11-23): model, draft, projector, vocoder,
# model URL, projector URL, Hugging Face repo/file (main, draft, vocoder) and Docker repo.
_REFUSED_SHORT = frozenset({"-m", "-md", "-mm", "-mv", "-mu", "-mmu", "-hf", "-hfr", "-hff", "-hfd", "-hfrd",
                            "-hfv", "-hfrv", "-hffv", "-hft", "-dr"})
# A long flag whose name holds any of these chooses (or fetches) something a runtime loads or imports.
_REFUSED_WORDS = ("model", "lora", "adapter", "draft", "mmproj", "vocoder", "control-vector", "repo", "url",
                  "hf-", "tokenizer", "revision", "plugin", "cls", "logits-processor", "middleware",
                  "executor-backend", "transfer-config", "download", "load-format", "loader", "speculative",
                  "preset", "docker")
_REFUSED_ENDINGS = ("-default", "-spec")             # llama.cpp presets that fetch a model (--fim-qwen-7b-spec)
_REFUSED_EXACT = frozenset({"--config"})             # vLLM: a YAML file of more arguments
_SAFE_LONG = frozenset({"--served-model-name", "--num-draft-tokens", "--no-mmproj"})   # names and counts only
# Long flags an argparse runtime would also accept abbreviated ("--mode" is mlx_lm.server's --model).
_ARGPARSE_GUARDED = ("--model", "--adapter-path", "--draft-model", "--num-draft-tokens", "--tokenizer",
                     "--revision", "--code-revision", "--tokenizer-revision", "--config", "--load-format",
                     "--download-dir", "--speculative-config", "--lora-modules", "--enable-lora",
                     "--hf-overrides", "--hf-config-path", "--hf-token", "--model-loader-extra-config",
                     "--tool-parser-plugin", "--reasoning-parser-plugin", "--worker-cls",
                     "--worker-extension-cls", "--logits-processors", "--middleware",
                     "--distributed-executor-backend", "--kv-transfer-config", "--qlora-adapter-name-or-path",
                     "--default-mm-loras", "--max-model-len", "--config-file", "--trust-remote-code")
_SELECTS = "selects (or downloads) a model, an adapter, a tokenizer or code for the runtime to load"
# llama.cpp --rpc <host:port,...> sends the model's work to other machines over the network, outside
# HERA's egress gateway. Every long flag naming rpc is refused, in every spelling.
NETWORK = "sends work to other machines over the network (llama.cpp RPC), outside HERA's gateway"
_PYTHON = re.compile(r"^(python|pypy)[0-9.]*(\.exe)?$")


def _flag_name(token: str) -> str | None:
    """The flag a token sets, normalised (`--a_b=x` -> `--a-b`, lower case); None for a value."""
    if not token.startswith("-") or token == "-":
        return None
    name = token.split("=", 1)[0].lower()
    if name.startswith("--"):
        name = "--" + name[2:].replace("_", "-")
    return name


def flag_problem(token: str, *, abbreviations: bool, end_of_options: bool = True) -> str:
    """Why this command-line token would choose what the runtime loads, or "" when it does not.
    `abbreviations`: the program parses with argparse, so any prefix of a guarded long flag counts.
    `end_of_options`: refuse a bare `--` (after it, a model could be named as a plain value)."""
    name = _flag_name(token)
    if name is None:
        return ""
    if name == "--":
        return ("ends the options, and what follows could name a model" if end_of_options or abbreviations
                else "")
    if not name.startswith("--"):
        return _SELECTS if name in _REFUSED_SHORT else ""
    if "rpc" in name[2:]:
        return NETWORK
    if name in _SAFE_LONG:
        return ""
    body = name[2:]
    if name in _REFUSED_EXACT or any(w in body for w in _REFUSED_WORDS) or body.endswith(_REFUSED_ENDINGS):
        return _SELECTS
    if abbreviations:
        hit = next((g for g in _ARGPARSE_GUARDED if g.startswith(name)), None)
        if hit == "--trust-remote-code":
            return f"abbreviates {hit}: trust_remote_code can never be set"
        if hit:
            return f"abbreviates {hit}, which selects what the runtime loads"
    return ""


def check_extra_args(extra, *, runtime: str | None = None) -> None:
    """Refuse any extra argument that would choose what the runtime loads: HERA passes the one model
    it checked, and nothing else may name one. `runtime` None means the strictest rule (every port)."""
    check_no_remote_code(extra)
    abbreviations = runtime is None or runtime in ARGPARSE_RUNTIMES
    for a in extra:
        why = flag_problem(a, abbreviations=abbreviations)
        if why == NETWORK:
            raise ModelRefused(f"{a!r} {why}; it can never be set")
        if why:
            raise ModelRefused(f"{a!r} {why}; HERA loads only local_model.model, checked against {LOCK_NAME}")
    stray = stray_positional(extra)           # straight after the template's last value: a plain one is stray
    if stray:
        raise ModelRefused(f"{stray!r} {_STRAY}")


# ---- raw commands: a known runtime behind a wrapper, environment assignments, shells ---------------------------
# NAME=VALUE tokens (for `env`, or a wrapper like it) that would steer where a runtime finds or downloads a
# model, or turn its offline switch back off. Matched in any case, also glued into an option
# (`-eHF_HUB_OFFLINE=0`, `--env=HF_HUB_OFFLINE=0`, `--preserve-env=A,HF_HOME`).
REFUSED_ENV_PREFIXES = ("LLAMA_ARG_", "HF_", "HUGGING_FACE_", "HUGGINGFACE_", "VLLM_", "TRANSFORMERS_", "MLXLM_")
_ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
_REFUSED_ENV_NAME = re.compile(r"^((?:" + "|".join(REFUSED_ENV_PREFIXES) + r")[A-Za-z0-9_]*)(?:=|,|$)", re.I)
_SHORT_CLUSTER = re.compile(r"^-[A-Za-z]+")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "ash", "mksh", "busybox"})
# Programs that would run the model server as another user, in a container or on another computer: HERA's
# checks are about this computer's files and this user's environment, so they are refused in front of a runtime.
PRIVILEGE_OR_REMOTE = frozenset({
    "sudo", "doas", "su", "runuser", "pkexec", "runas", "gosu", "su-exec", "setpriv", "chroot", "nsenter",
    "unshare", "systemd-run", "machinectl", "flatpak-spawn", "toolbox", "distrobox", "docker", "podman",
    "nerdctl", "lima", "limactl", "colima", "kubectl", "oc", "lxc", "incus", "wsl", "ssh", "mosh", "rsh",
    "sshpass", "srun", "sbatch", "salloc"})
# Wrapper options that fetch code (a package, an index, a requirements file) at launch: `uvx --from <url>`,
# `uv run --with <pkg>`, `pipx run --spec <url>`, ... (pipx parses with argparse: its abbreviations too).
_FETCH_EXACT = frozenset({"--from", "--spec", "--pip-args", "--requirement", "--requirements", "--script"})
_FETCH_PREFIXES = ("--with", "--index", "--extra-index", "--default-index", "--find-links", "--no-index")
_FETCH_ABBREVIATED = ("--spec", "--pip-args", "--index-url", "--from", "--with")
FETCHES = "fetches code (a package, an index or a requirements file) when the model server starts"
LLAMA_CPP_PYTHON = "llama-cpp-python"                # python -m llama_cpp.server (argparse; one model file)
VLLM_SUBCOMMANDS = frozenset({"serve", "run-batch", "bench", "chat", "complete", "collect-env"})
# Interpreters that run code given on the command line: (option letters, long options, subcommands).
_EVAL = {"perl": ("eE", (), ()), "ruby": ("e", (), ()), "lua": ("e", (), ()), "luajit": ("e", (), ()),
         "osascript": ("e", (), ()), "php": ("r", (), ()), "node": ("ep", ("--eval", "--print"), ()),
         "nodejs": ("ep", ("--eval", "--print"), ()), "bun": ("ep", ("--eval", "--print"), ()),
         "deno": ("", ("--eval",), ("eval",))}
_HATCH_TAIL = (": HERA cannot see inside it, so none of the model checks apply to what it starts, and its child "
               "is not told to stay offline")
_STRAY = ("is a stray argument: the runtime could take it as the model to load (vLLM lets a plain argument "
          "replace --model). Name the model once, as an absolute local path listed in " + LOCK_NAME +
          ", and put every other value straight after its flag")


def _base(token) -> str:
    name = os.path.basename(str(token)).lower()
    return name[:-4] if name.endswith(".exe") else name


def runtime_of(token, *, module: bool = False) -> str:
    """Which known runtime an executable (by base name) or, with `module`, a `python -m` module is:
    "mlx", "llama.cpp", "vllm", "llama-cpp-python"; "" for anything else. A module starting with mlx_
    or vllm counts (mlx_lm.server, mlx_vlm.server, vllm.entrypoints.openai.api_server), and so does
    llama_cpp.server."""
    name = _base(token)
    if module:
        if name.startswith("mlx_"):
            return "mlx"
        if name.startswith("vllm"):
            return "vllm"
        if name == "llama_cpp.server":
            return LLAMA_CPP_PYTHON
        return ""
    if name.startswith(("mlx_lm", "mlx_vlm")):
        return "mlx"
    if name in ("llama-server", "llama-cli"):
        return "llama.cpp"
    if name == "vllm" or name.startswith("vllm."):
        return "vllm"
    return ""


def _python_target(argv, i: int) -> tuple[int, str, str]:
    """After a Python interpreter at i - 1: (index after its own options and the module, script or code it
    runs, that module or script (lower case), how: "m" a module, "c" code, "s" a script, "" none or
    standard input (`python -`))."""
    while i < len(argv):
        a = str(argv[i])
        if a == "--":
            if i + 1 < len(argv) and argv[i + 1] != "-":
                return i + 2, _base(argv[i + 1]), "s"
            return i + 2, "", ""
        if a == "-":
            return i + 1, "", ""                                             # code read from standard input
        if not a.startswith("-"):
            return i + 1, _base(a), "s"                                      # the script
        if a.startswith("--"):
            # the one long interpreter option that takes a separate value
            i += 2 if a == "--check-hash-based-pycs" else 1
            continue
        letters = a[1:]
        step = 1
        for at, c in enumerate(letters):              # a cluster such as -uX dev or -Bm module
            rest = letters[at + 1:]
            if c in "mc":                             # -m <module> / -c <code> (or -mmodule)
                target = (rest if rest else (str(argv[i + 1]) if i + 1 < len(argv) else "")).lower()
                return i + (1 if rest else 2), target, c
            if c in "WX":                             # its value: the rest of the cluster, or the next token
                step = 1 if rest else 2
                break
        i += step
    return i, "", ""


def _program(argv) -> tuple[int, str, tuple]:
    """(index of the runtime's first argument, which runtime it is, the indices of the wrapper's tokens).

    The first known runtime (`runtime_of`) at ANY position, so `env`, `uv run`, `pipx run` or `python -m`
    in front does not hide it; flags (and the value after a `-m`/`--model` flag) are not taken for a
    program, and a Python interpreter's own options and its `-m <module>`, `-c <code>` or script are
    taken apart. With no known runtime: "", and the index after the program, or after a leading
    interpreter's module or script, as before. Wrapper tokens: those before the runtime, other than the
    program itself and an interpreter's own."""
    argv = [str(a) for a in argv]
    wrapper: list = []
    first_start = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("-"):
            n = 2 if _flag_name(a) in MODEL_FLAGS and "=" not in a and i + 1 < len(argv) else 1
            wrapper.extend(range(i, i + n))
            i += n
            continue
        if _PYTHON.match(_base(a)):
            j, target, how = _python_target(argv, i + 1)
            if first_start is None:
                first_start = j
            runtime = runtime_of(target, module=True) if how == "m" else runtime_of(target) if how == "s" else ""
            if runtime:
                return j, runtime, tuple(wrapper)
            i = j
            continue
        runtime = runtime_of(a)
        if runtime:
            return i + 1, runtime, tuple(wrapper)
        if i > 0:
            wrapper.append(i)
        i += 1
    if first_start is not None and argv and _PYTHON.match(_base(argv[0])):
        return first_start, "", ()
    return min(1, len(argv)), "", ()


def raw_runtime(argv) -> str:
    """The known runtime a raw command runs ("mlx", "llama.cpp", "vllm", "llama-cpp-python"), or "" (an
    unknown program)."""
    return _program(list(argv))[1]


def _env_splits_string(argv, i: int) -> bool:
    """`env` at i - 1 is given -S / --split-string (alone or in a cluster such as -vS) before its command."""
    while i < len(argv):
        b = argv[i]
        if b == "--":
            return False
        if b == "-" or _ENV_ASSIGNMENT.match(b):
            i += 1
            continue
        if not b.startswith("-"):
            return False                                             # the command
        if b.startswith("--"):
            name = _flag_name(b)
            if len(name) >= 3 and "--split-string".startswith(name):
                return True
            i += 2 if name in ("--unset", "--chdir") and "=" not in b else 1
            continue
        for k, ch in enumerate(b[1:]):
            if ch == "S":
                return True
            if ch in "uC":                                           # takes a value: the rest, or the next token
                i += 0 if k + 2 < len(b) else 1
                break
        i += 1
    return False


def escape_hatch(argv) -> str:
    """Why HERA cannot check what a raw command loads, when it runs a shell (any `sh`, `bash`, ...: `-c`,
    `-s`, a script file, standard input), `python -c` or `python -` code, `env -S` (or a cluster holding S),
    or `perl/ruby/node -e` code: "" when it does not. Allowed (the owner's choice); config load prints it."""
    argv = [str(a) for a in argv]
    for i, a in enumerate(argv):
        name = _base(a)
        if name in _SHELLS:
            shown = " ".join(argv[i:i + 2])
            return f"local_model.command runs a {name} script ({shown} ...)" + _HATCH_TAIL
        if name == "env" and _env_splits_string(argv, i + 1):
            return "local_model.command runs env -S (a string split into a command)" + _HATCH_TAIL
        if _PYTHON.match(name):
            _, _, how = _python_target(argv, i + 1)
            if how == "c":
                return "local_model.command runs Python code (python -c ...)" + _HATCH_TAIL
            if how == "":
                return "local_model.command runs Python code read from its input (python - ...)" + _HATCH_TAIL
        lang = re.sub(r"[0-9.]+$", "", name)
        if lang in _EVAL:
            letters, longs, subs = _EVAL[lang]
            for b in argv[i + 1:]:
                if b == "--":
                    break
                if not b.startswith("-") or b == "-":
                    if b in subs:
                        return f"local_model.command runs {lang} code ({name} {b} ...)" + _HATCH_TAIL
                    break
                if _flag_name(b) in longs or (not b.startswith("--") and any(c in b[1:] for c in letters)):
                    return f"local_model.command runs {lang} code ({name} {b} ...)" + _HATCH_TAIL
    return ""


def _refused_env_name(argv) -> tuple[str, str]:
    """(token, variable name) of the first token that sets (or passes on) a refused variable, also glued
    into an option; ("", "") when none does."""
    prev = ""
    for a in argv:
        cands = []
        if _ENV_ASSIGNMENT.match(a):
            cands.append(a)
        elif a.startswith("-") and a != "-":
            if "=" in a:
                cands.append(a.split("=", 1)[1])                         # --env=NAME=VALUE, -e=NAME
            if not a.startswith("--"):
                c = _SHORT_CLUSTER.match(a)
                if c:
                    cands += [a[k:] for k in range(1, c.end() + 1)]      # -eNAME=VALUE, -teNAME=VALUE
        elif prev.startswith("-") and "=" not in prev and (prev in ("-e", "-E") or "env" in (_flag_name(prev) or "")):
            cands.append(a)                                              # --env NAME (passed on as it is)
        prev = a
        for c in list(cands):
            cands += c.split(",")[1:]                                    # --preserve-env=A,HF_HOME
        for c in cands:
            m = _REFUSED_ENV_NAME.match(c)
            if m:
                return a, m.group(1)
    return "", ""


def _check_assignments(argv) -> None:
    token, name = _refused_env_name(argv)
    if name:
        shown = f"{name}=..." if token.startswith(name) else repr(token)
        raise ModelRefused(f"{shown}: a raw command may not set {name}; variables starting "
                           f"{', '.join(REFUSED_ENV_PREFIXES)} choose where a runtime finds or downloads a "
                           "model, or turn off HERA's offline setting")


def _fetch_problem(token: str) -> bool:
    name = _flag_name(token)
    if not name or not name.startswith("--") or name == "--":
        return False
    return (name in _FETCH_EXACT or name.startswith(_FETCH_PREFIXES)
            or (len(name) >= 4 and any(f.startswith(name) for f in _FETCH_ABBREVIATED)))


def _check_wrapper(argv, start: int, wrapper) -> None:
    """The tokens in front of a known runtime: no privilege or remote wrapper (sudo, docker, ssh, ...), no
    option that fetches code at launch, no flag that selects a model or sends work over the network, no
    `env` option (it can clear or unset the environment, so HERA's offline setting, or split a string
    into more arguments) and no environment file."""
    programs = [k for k in range(start) if k == 0 or (k in wrapper and not argv[k].startswith("-"))]
    for k in programs:
        name = _base(argv[k])
        if name in PRIVILEGE_OR_REMOTE:
            raise ModelRefused(f"{argv[k]!r}: HERA does not start a model server through {name} (as another "
                               "user, in a container or on another computer), because its checks only cover "
                               f"this computer and this user. Remove {name} and run the model server directly")
    for k in programs:
        if _base(argv[k]) != "env":
            continue
        for a in argv[k + 1:start]:
            if a.startswith("-"):
                raise ModelRefused(f"{a!r}: env options in front of a runtime can unset HERA's offline setting "
                                   "or hide arguments; only NAME=VALUE assignments are allowed there")
            if not _ENV_ASSIGNMENT.match(a):
                break
    for k in wrapper:
        a = argv[k]
        name = _flag_name(a)
        if name and "env-file" in name:
            raise ModelRefused(f"{a!r}: an environment file in front of a runtime could turn off HERA's offline "
                               "setting")
        if _fetch_problem(a):
            raise ModelRefused(f"{a!r} {FETCHES}; HERA cannot check code fetched then. Install the runtime "
                               "first and run it without this option")
        why = flag_problem(a, abbreviations=False, end_of_options=False)
        if why == NETWORK:
            raise ModelRefused(f"{a!r} {why}; it can never be set")
        if why:
            raise ModelRefused(f"{a!r} {why}; a raw command may name only one model, an absolute local path "
                               f"listed in {LOCK_NAME}")


def stray_positional(tokens) -> str:
    """The first plain argument in `tokens` that does not come straight after a flag (which may take it as
    its value), or "". A flag written `--flag=value` takes no further value."""
    takes_value = False
    for a in tokens:
        name = _flag_name(a)
        if name is None:
            if not takes_value:
                return a
            takes_value = False
            continue
        takes_value = "=" not in a and name != "--"
    return ""


def check_rendered(argv, *, runtime: str) -> None:
    """A rendered runtime-port launch: after the executable (and `serve <model>` for vLLM), no stray plain
    argument (`stray_positional`)."""
    rest = list(argv[1:])
    if runtime == "vllm" and rest[:1] == ["serve"]:
        rest = rest[2:]
    bad = stray_positional(rest)
    if bad:
        raise ModelRefused(f"{bad!r} {_STRAY}")


def _check_lcp_assignments(argv, start: int) -> None:
    """llama_cpp.server reads its settings from the environment too (MODEL=..., CONFIG_FILE=...): no
    assignment in front of it may name one that chooses what it loads."""
    for a in argv[:start]:
        m = _ENV_ASSIGNMENT.match(a)
        if not m:
            continue
        as_flag = "--" + m.group(1).lower().replace("_", "-")
        if as_flag in ("--config-file", "--config") or flag_problem(as_flag, abbreviations=False):
            raise ModelRefused(f"{m.group(1)}=...: llama_cpp.server reads this setting from the environment, and "
                               "it chooses what the server loads; give the model with --model instead")


def check_command(argv, *, verify: bool, lock: Path | None = None) -> tuple:
    """A raw `[local_model] command`, under the same rules as a runtime port's extra arguments:
    trust_remote_code is never set, no flag selects an adapter, a draft model, a repo, a URL or code or
    sends work over the network (`--rpc`), no token sets (or, glued into an option, passes on) a Hugging
    Face, llama.cpp, vLLM, transformers or mlx_lm variable, and the model it names (`-m`/`--model <path>`,
    or `vllm serve <path>`) is an absolute local path. A known runtime is found at any position (behind
    `env`, `uv run`, `python -m`, ...) and the runtime rules apply to the arguments after it: no stray
    plain argument (only the value straight after a flag, and vLLM's model right after `serve`); in front
    of it no privilege or remote wrapper (`sudo`, `docker`, `ssh`, ...) and no option that fetches code at
    launch (`uv run --with`, `uvx --from`, `pipx run --spec`, ...).
    `verify` (at start): that model must pass `check_model`, and the returned argv carries its resolved
    real path in place of what was written. Without `verify` (at config load) nothing is read.
    The rest of the program is the owner's own: HERA cannot see what an unknown program loads, nor inside
    a shell, `python -c` or `-e` script (`escape_hatch`)."""
    argv = [str(a) for a in argv]
    check_no_remote_code(argv)
    start, runtime, wrapper = _program(argv)
    known = bool(runtime)
    if known:
        _check_wrapper(argv, start, wrapper)
    _check_assignments(argv)
    if runtime == LLAMA_CPP_PYTHON:
        _check_lcp_assignments(argv, start)
    out = argv[:start]
    named = 0

    def model_value(raw: str) -> str:
        nonlocal named
        named += 1
        if not verify:
            if "://" in raw or not Path(raw).expanduser().is_absolute():
                resolve_model_path(raw)                                  # raises with the reason
            return raw
        path, _ = check_model(raw, file_only=runtime in ("llama.cpp", LLAMA_CPP_PYTHON), lock=lock)
        return str(path)

    i = start
    sub = argv[start] if runtime == "vllm" and start < len(argv) and argv[start] in VLLM_SUBCOMMANDS else ""
    if sub:
        out.append(sub)
        i += 1
    if sub == "serve":
        if i >= len(argv) or argv[i].startswith("-"):
            raise ModelRefused("the vllm serve command names no model straight after serve: put the model path "
                               "there (vllm serve /path/to/model ...). vLLM lets a plain argument replace --model, so HERA only accepts the model "
                               "in that place")
        out.append(model_value(argv[i]))
        i += 1
    takes_value = False                                  # the token before was a flag that may take this one
    stray = ""                                           # refused after the loop: a refused flag is named first
    while i < len(argv):
        a = argv[i]
        name = _flag_name(a)
        if name is None:
            if known and not takes_value and not stray:
                stray = a
            out.append(a)
            takes_value = False
            i += 1
            continue
        if name in MODEL_FLAGS:
            takes_value = False
            if "=" in a:
                out.append(a.split("=", 1)[0] + "=" + model_value(a.split("=", 1)[1]))
                i += 1
                continue
            if i + 1 >= len(argv):
                raise ModelRefused(f"{a!r} names no model")
            out += [a, model_value(argv[i + 1])]
            i += 2
            continue
        why = flag_problem(a, abbreviations=runtime in ARGPARSE_RUNTIMES, end_of_options=known)
        if why == NETWORK:
            raise ModelRefused(f"{a!r} {why}; it can never be set")
        if why:
            raise ModelRefused(f"{a!r} {why}; a raw command may name only one model, an absolute local path "
                               f"listed in {LOCK_NAME}")
        out.append(a)
        takes_value = "=" not in a and name != "--"
        i += 1
    if stray:
        raise ModelRefused(f"{stray!r} {_STRAY}")
    if runtime in ("llama.cpp", LLAMA_CPP_PYTHON) and not named:
        flag = "-m" if runtime == "llama.cpp" else "--model"
        raise ModelRefused(f"the {'llama-server' if runtime == 'llama.cpp' else 'llama_cpp.server'} command names "
                           f"no model ({flag} <local .gguf file>)")
    if known and not named:
        raise ModelRefused(f"the {runtime} command names no model: it would load (and download) whatever a "
                           "request or its default names; give it a local model path listed in "
                           f"{LOCK_NAME}")
    return tuple(out)
