"""T33 safetensors header checks and opt-in MLX checks."""
import json
import os
import struct

import pytest

from hera.dacp.trainer import mlx_backend


def _checkpoint(directory, *, quantized=False, config=None):
    (directory / "config.json").write_text(json.dumps(config or {"model_type": "llama"}))
    header = {"model.layers.2.self_attn.q_proj.weight": {"dtype": "F16", "shape": [8, 4]}}
    if quantized:
        header["model.layers.2.self_attn.q_proj.scales"] = {"dtype": "F16", "shape": [8, 1]}
    data = json.dumps(header).encode("ascii")
    # Header-only files exercise shape discovery without loading tensors or requiring Metal.
    (directory / "model-00001-of-00001.safetensors").write_bytes(struct.pack("<Q", len(data)) + data)
    weight_map = {name: "model-00001-of-00001.safetensors" for name in header}
    (directory / "model.safetensors.index.json").write_text(json.dumps({"weight_map": weight_map}))


def test_layout_uses_stored_shapes_without_metal(tmp_path):
    _checkpoint(tmp_path)
    assert mlx_backend.Backend().layout(tmp_path, 2, 2, ["q_proj"]) == [["l2.q_proj", 8, 4]]


def test_layout_refuses_a_quantized_model(tmp_path):
    _checkpoint(tmp_path, quantized=True)
    with pytest.raises(ValueError, match="quantized"):
        mlx_backend.Backend().layout(tmp_path, 2, 2, ["q_proj"])
    _checkpoint(tmp_path, config={"model_type": "llama", "quantization": {}})
    with pytest.raises(ValueError, match="quantized"):
        mlx_backend.Backend().layout(tmp_path, 2, 2, ["q_proj"])


@pytest.fixture
def mlx_model(monkeypatch):
    from array import array
    from dataclasses import replace
    from types import SimpleNamespace

    mx = pytest.importorskip("mlx.core")
    nn = pytest.importorskip("mlx.nn")
    from hera.dacp import records

    if os.environ.get("HERA_TEST_REAL_GPU") != "1":
        original_device = mx.default_device()
        mx.set_default_device(mx.cpu)
        monkeypatch.setattr(mx, "device_info", lambda: {"memory_size": 2**30})
    else:
        original_device = None
    job = replace(records.example_job(), layer_from=0, layer_to=0, targets=("q_proj",), rank=1,
                  label_ids=(1, 2), steps_h=10, min_steps=2, batch=2, seq_cap=4, lr_e9=100_000_000)

    class Attention(nn.Module):
        def __init__(self):
            super().__init__()
            self.q_proj = nn.Linear(4, 4, bias=False)
            self.q_proj.weight = mx.zeros((4, 4), dtype=mx.float16)

    class Layer(nn.Module):
        def __init__(self):
            super().__init__()
            self.self_attn = Attention()

    class TinyModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.layers = [Layer()]
            self.freeze()

        def __call__(self, tokens):
            one_hot = mx.eye(4, dtype=mx.float16)[tokens]
            return self.layers[0].self_attn.q_proj(one_hot)

    fresh = []
    tokenizer = SimpleNamespace(encode=lambda text, **kw: [1, 2])

    def load(_):
        model = TinyModel()
        fresh.append(model)
        return model, tokenizer

    monkeypatch.setattr(mlx_backend, "_load", load)
    monkeypatch.setattr(mlx_backend.Backend, "layout", lambda *args: [["l0.q_proj", 4, 4]])
    a = {"l0.q_proj.a": ((1, 4), array("f", [1] * 4))}
    b = {"l0.q_proj.b": ((4, 1), array("f", [0] * 4))}
    try:
        yield mx, job, fresh, a, b
    finally:
        if original_device is not None:
            mx.set_default_device(original_device)


def test_zero_b_reproduces_base_logits(mlx_model):
    mx, job, fresh, a, b = mlx_model
    model, _ = mlx_backend._load(None)
    tokens = mx.array([[0, 1]])
    before = model(tokens)
    mlx_backend._attach(model, job, a, b)
    assert mx.allclose(before, model(tokens), atol=1e-5).item()


def test_frozen_a_is_not_changed_and_only_b_trains(mlx_model):
    from mlx.utils import tree_flatten
    from hera.dacp.tensorfile import Example

    _, job, fresh, a, b = mlx_model
    data = [Example(i, 0, (0, 1)) for i in range(job.batch * job.steps_h)]
    result = mlx_backend.Backend().train(None, job, a, b, data, lambda: "")
    adapter = fresh[0].layers[0].self_attn.q_proj
    assert [name for name, _ in tree_flatten(adapter.trainable_parameters())] == ["b"]
    assert adapter.a.flatten().tolist() == [1] * 4
    assert result["steps_done"] == 10 and result["loss_last_e6"] < result["loss_first_e6"]
    assert result["b"]["l0.q_proj.b"][0] == (4, 1)


def test_preflight_reports_device_ok(mlx_model):
    mx, job, _, _, _ = mlx_model
    if os.environ.get("HERA_TEST_REAL_GPU") != "1" or not mx.metal.is_available():
        pytest.skip("requires opt-in to real MLX hardware")
    info = mlx_backend.Backend().preflight(None, job)
    assert len(info) == 9 and info["device_ok"] and info["compute_dtype"] == "fp16"


def test_evaluate_reports_requested_sets(mlx_model):
    from hera.dacp.tensorfile import Example

    _, job, _, a, b = mlx_model
    row = Example(0, 0, (0, 1))
    (score,) = mlx_backend.Backend().evaluate(None, job, a, [b], {"probe": [row], "heldout": [row]})
    assert score["probe_n"] == 1 and score["heldout_pass"] == (True,)
