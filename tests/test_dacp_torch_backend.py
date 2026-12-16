"""T34 tests using a tiny locally generated model and optional CUDA."""
from array import array
from dataclasses import replace
import os
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from hera.dacp import records
from hera.dacp.tensorfile import Example


def test_layout_is_sorted_and_reads_no_weights(tmp_path, monkeypatch):
    import json
    from hera.dacp.trainer import torch_backend

    (tmp_path / "config.json").write_text("{}")
    names = {f"model.layers.{i}.self_attn.q_proj.weight" for i in range(2, 11)}
    (tmp_path / "model.safetensors.index.json").write_text(json.dumps(
        {"weight_map": dict.fromkeys(names, "model-piece.safetensors")}))
    paths = []

    class Header:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def keys(self):
            return names

        def get_slice(self, key):
            assert key in names
            return SimpleNamespace(get_shape=lambda: [4, 2])

        def get_tensor(self, key):
            pytest.fail("layout tried to load tensor data")

    def safe_open(path, **kwargs):
        paths.append((Path(path).name, kwargs.get("device")))
        return Header()

    monkeypatch.setitem(sys.modules, "safetensors", SimpleNamespace(safe_open=safe_open))
    layout = torch_backend.Backend("cpu").layout(tmp_path, 2, 10, ["q_proj"])
    assert layout[:2] == [["l10.q_proj", 4, 2], ["l2.q_proj", 4, 2]]
    assert paths == [("model-piece.safetensors", "cpu")]


@pytest.fixture
def tiny(tmp_path):
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    tokenizers = pytest.importorskip("tokenizers")
    pytest.importorskip("safetensors")
    config = transformers.LlamaConfig(vocab_size=16, hidden_size=8, intermediate_size=16, num_hidden_layers=2,
                                      num_attention_heads=2, num_key_value_heads=2, max_position_embeddings=32)
    generator = torch.random.default_generator
    rng_state = generator.get_state()
    try:
        generator.manual_seed(12345)
        transformers.LlamaForCausalLM(config).save_pretrained(tmp_path, safe_serialization=True)
    finally:
        generator.set_state(rng_state)
    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({"[UNK]": 0, "test": 1}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    transformers.PreTrainedTokenizerFast(tokenizer_object=tokenizer, unk_token="[UNK]").save_pretrained(tmp_path)
    job = replace(records.example_job(), layer_from=0, layer_to=1, targets=("q_proj", "v_proj"), rank=2,
                  label_ids=(1, 2), steps_h=10, min_steps=2, batch=2, seq_cap=4, lr_e9=100_000_000)
    return tmp_path, torch, job


def _state(layout, rank):
    a = {f"{name}.a": ((rank, inn), array("f", [0.2]) * (rank * inn)) for name, _, inn in layout}
    b = {f"{name}.b": ((out, rank), array("f", [0.0]) * (out * rank)) for name, out, _ in layout}
    return a, b


def test_layout_matches_wrapped_module_shapes(tiny):
    from hera.dacp.trainer import torch_backend

    path, torch, job = tiny
    backend = torch_backend.Backend("cpu")
    layout = backend.layout(path, job.layer_from, job.layer_to, job.targets)
    model, _, _ = backend._load(path)
    a, b = _state(layout, job.rank)
    tokens = torch.tensor([[0, 1]])
    with torch.no_grad():
        original = model(tokens, use_cache=False).logits
        adapters = torch_backend._attach(torch, model, job, a, b)
        adapted = model(tokens, use_cache=False).logits
    assert torch.allclose(original, adapted, atol=1e-5)
    assert [(name, tuple(module.b.shape)) for name, module in adapters.items()] == [
        (f"{name}.b", (out, job.rank)) for name, out, _ in layout]
    assert all(parameter.requires_grad == name.endswith(".b") for name, parameter in model.named_parameters())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="CPU preflight uses Linux memory counters")
def test_cpu_preflight_returns_nine_keys_without_cuda(tiny, monkeypatch):
    from hera.dacp.trainer import torch_backend

    path, torch, job = tiny
    backend = torch_backend.Backend("cpu")
    original = backend._load
    model, tokenizer, device = original(path)
    monkeypatch.setattr(backend, "_load", lambda _: (model, tokenizer, device))

    def unavailable(*args, **kwargs):
        pytest.fail("CPU preflight queried CUDA")

    for name in ("is_available", "mem_get_info", "max_memory_allocated", "reset_peak_memory_stats", "synchronize"):
        monkeypatch.setattr(torch.cuda, name, unavailable)
    info = backend.preflight(path, job)
    assert len(info) == 9 and info["device_ok"] and info["compute_dtype"] == "fp32"
    assert backend.name == "torch-cpu"


def test_delta_layout_matches_state(tiny):
    from hera.dacp.trainer import torch_backend

    path, torch, job = tiny
    backend = torch_backend.Backend("cpu")
    a, b = _state(backend.layout(path, job.layer_from, job.layer_to, job.targets), job.rank)
    data = [Example(i, 0, (0, 1, 2)) for i in range(job.steps_h * job.batch)]
    result = backend.train(path, job, a, b, data, lambda: "")
    assert {name: shape for name, (shape, _) in result["b"].items()} == {name: shape for name, (shape, _) in b.items()}
    assert result["steps_done"] == 10 and result["loss_last_e6"] < result["loss_first_e6"]
    assert any(any(values) for _, values in result["b"].values())
    scores = backend.evaluate(path, job, a, [result["b"]], {"heldout": data[:1], "probe": data[:1]})
    assert len(scores) == 1 and scores[0]["probe_n"] == scores[0]["heldout_n"] == 1


def test_preflight_reports_cuda(tiny):
    from hera.dacp.trainer import torch_backend

    path, torch, job = tiny
    if os.environ.get("HERA_TEST_REAL_GPU") != "1" or not torch.cuda.is_available():
        pytest.skip("requires opt-in to CUDA hardware")
    backend = torch_backend.Backend("cuda")
    info = backend.preflight(path, job)
    assert len(info) == 9 and info["device_ok"] and info["compute_dtype"] == "fp16"
    assert backend.name == "torch-cuda"


def test_cuda_training_noise_and_loss(tiny):
    from hera.dacp import aggregate
    from hera.dacp.trainer import torch_backend

    path, torch, job = tiny
    if os.environ.get("HERA_TEST_REAL_GPU") != "1" or not torch.cuda.is_available():
        pytest.skip("requires opt-in to CUDA hardware")
    backend = torch_backend.Backend("cuda")
    a, b = _state(backend.layout(path, job.layer_from, job.layer_to, job.targets), job.rank)
    data = [Example(i, 0, (0, 1, 2)) for i in range(job.steps_h * job.batch)]
    first, second = [backend.train(path, job, a, b, data, lambda: "") for _ in range(2)]
    assert all(item["loss_last_e6"] < item["loss_first_e6"] for item in (first, second))
    one, two = (aggregate.sub(item["b"], b) for item in (first, second))
    distance = aggregate.norm(aggregate.sub(one, two))
    print(f"CUDA repeat relative L2: {distance / max(aggregate.norm(one), 1e-12):.8g}")
