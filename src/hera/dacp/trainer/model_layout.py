"""Local safetensors discovery and shape helpers for the real trainer backends."""
from __future__ import annotations

import json
from pathlib import Path

from hera.dacp import records

_MAX_HEADER = 100_000_000
_ATTENTION = frozenset({"q_proj", "k_proj", "v_proj", "o_proj"})
PROBE_TEXT = "HERA dacp probe: 0123 abc."


def local_model(model_dir) -> Path:
    if model_dir is None:
        raise ValueError("a local model directory is required")
    root = Path(model_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("model path is not a directory")
    config = json.loads((root / "config.json").read_bytes())
    if any(key in config for key in ("quantization", "quantization_config")):
        raise ValueError("quantized model weights are unsupported")
    return root


def target_modules(layer_from, layer_to, targets):
    for name in records.layout_names(layer_from, layer_to, targets):
        layer, module = name.split(".")
        group = "self_attn" if module in _ATTENTION else "mlp"
        yield name, int(layer[1:]), group, module


def weight_files(root: Path, weights: list[str]) -> dict[str, list[str]]:
    index = root / "model.safetensors.index.json"
    contents = json.loads(index.read_bytes())["weight_map"] if index.is_file() else None
    files: dict[str, list[str]] = {}
    for weight in weights:
        file = "model.safetensors" if contents is None else contents[weight]
        if Path(file).name != file or not file.endswith(".safetensors"):
            raise ValueError("invalid safetensors shard path")
        files.setdefault(file, []).append(weight)
    return files


def safetensors_header(path: Path) -> dict:
    with path.open("rb") as source:
        size = int.from_bytes(source.read(8), "little")
        if not 0 < size <= _MAX_HEADER:
            raise ValueError("invalid safetensors header size")
        header = json.loads(source.read(size))
    if type(header) is not dict:
        raise ValueError("invalid safetensors header")
    return header


def ensure_unquantized(weight: str, names) -> None:
    stem = weight.removesuffix(".weight")
    if f"{stem}.scales" in names or f"{stem}.biases" in names:
        raise ValueError("quantized model weights are unsupported")
