"""Local PyTorch DACP trainers for CUDA and the Linux CPU reference path."""
from __future__ import annotations

from array import array
import os
import time

from hera.dacp import eligibility
from hera.dacp.trainer import model_layout, real_common


def _attach(torch, model, job, a, b):
    nn = torch.nn

    class Adapter(nn.Module):
        def __init__(self, base, fixed, initial):
            super().__init__()
            self.base = base
            self.register_buffer("a", fixed)
            self.b = nn.Parameter(initial)

        def forward(self, x):
            base = self.base(x)
            delta = ((x.float() @ self.a.T) @ self.b.T) * (job.scale_milli / 1000)
            return base + delta.to(base.dtype)

    adapters = {}
    for name, layer, group, module in model_layout.target_modules(job.layer_from, job.layer_to, job.targets):
        parent = getattr(model.model.layers[layer], group)
        weight = getattr(parent, module)
        if type(weight) is not nn.Linear:
            raise ValueError("expected an unquantized linear projection")
        a_shape, a_data = a[f"{name}.a"]
        b_shape, b_data = b[f"{name}.b"]
        if (a_shape, b_shape) != ((job.rank, weight.in_features), (weight.out_features, job.rank)):
            raise ValueError("adapter shape differs from the model")
        fixed = torch.tensor(a_data.tolist(), dtype=torch.float32, device=weight.weight.device).reshape(a_shape)
        initial = torch.tensor(b_data.tolist(), dtype=torch.float32, device=weight.weight.device).reshape(b_shape)
        adapter = Adapter(weight, fixed, initial)
        setattr(parent, module, adapter)
        adapters[f"{name}.b"] = adapter
    return adapters


def _logits(torch, model, device, tokens, *, checkpoint=False):
    width = max(map(len, tokens))
    rows = torch.tensor([list(row) + [0] * (width - len(row)) for row in tokens], device=device)
    positions = torch.tensor([len(row) - 1 for row in tokens], device=device)

    def forward(ids):
        logits = model(ids, use_cache=False).logits
        return logits[torch.arange(len(tokens), device=device), positions].float()

    if checkpoint:
        return torch.utils.checkpoint.checkpoint(forward, rows, use_reentrant=False, preserve_rng_state=False)
    return forward(rows)


def _optimizer(torch, adapters, job):
    return torch.optim.AdamW([adapter.b for adapter in adapters.values()], lr=job.lr_e9 / 1e9,
                             betas=(job.beta1_e6 / 1e6, job.beta2_e6 / 1e6), eps=job.eps_e12 / 1e12,
                             weight_decay=job.wd_e9 / 1e9)


def _step(torch, model, device, optimizer, tokens, targets, micro, *, checkpoint=False):
    optimizer.zero_grad(set_to_none=True)
    losses = []
    for start in range(0, len(tokens), micro):
        selected = slice(start, start + micro)
        logits = _logits(torch, model, device, tokens[selected], checkpoint=checkpoint)
        labels = torch.tensor(targets[selected], device=device)
        loss = torch.nn.functional.cross_entropy(logits, labels)
        (loss * (len(labels) / len(tokens))).backward()
        losses.append(float(loss.detach().item()) * len(labels))
    optimizer.step()
    return sum(losses) / len(tokens)


def _cpu_memory():
    page = os.sysconf("SC_PAGE_SIZE")
    return tuple(os.sysconf(key) * page // 2**20 for key in ("SC_PHYS_PAGES", "SC_AVPHYS_PAGES"))


def _cpu_peak():
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


class Backend:
    def __init__(self, device=None):
        if device not in (None, "cpu", "cuda"):
            raise ValueError("invalid torch device")
        self.requested_device = device
        self.name = "torch-cpu"

    def layout(self, model_dir, layer_from, layer_to, targets):
        from safetensors import safe_open

        root = model_layout.local_model(model_dir)
        names = {f"model.layers.{layer}.{group}.{module}.weight": name
                 for name, layer, group, module in model_layout.target_modules(layer_from, layer_to, targets)}
        layout = []
        for file, weights in model_layout.weight_files(root, list(names)).items():
            with safe_open(str(root / file), framework="np", device="cpu") as header:
                keys = set(header.keys())
                for weight in weights:
                    model_layout.ensure_unquantized(weight, keys)
                    out, inn = header.get_slice(weight).get_shape()
                    layout.append([names[weight], out, inn])
        return sorted(layout)

    def _device(self, torch):
        use_cuda = self.requested_device == "cuda" or (
            self.requested_device is None and torch.cuda.is_available())
        self.name = "torch-cuda" if use_cuda else "torch-cpu"
        return torch.device("cuda:0" if use_cuda else "cpu")

    def _load(self, model_dir):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        root = model_layout.local_model(model_dir)
        device = self._device(torch)
        dtype = torch.float16 if device.type == "cuda" else torch.float32
        model = AutoModelForCausalLM.from_pretrained(root, dtype=dtype, local_files_only=True,
                                                     trust_remote_code=False, use_safetensors=True).to(device)
        model.requires_grad_(False)
        model.eval()
        tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True, trust_remote_code=False)
        return model, tokenizer, device

    def train(self, model_dir, job, a, b, examples, control):
        import torch
        import torch.utils.checkpoint

        device = self._device(torch)
        seed = int(job.seed[:8], 16)
        if device.type == "cuda":
            torch.manual_seed(seed)
        else:
            torch.random.default_generator.manual_seed(seed)
        model, _, device = self._load(model_dir)
        adapters = _attach(torch, model, job, a, b)
        optimizer = _optimizer(torch, adapters, job)
        if device.type == "cuda":
            torch.cuda.reset_peak_memory_stats(device)
        losses, tok_count, yielded = [], 0, False
        micro, checkpoint = 1, True
        for step, batch in enumerate(real_common.batches(examples, job)):
            started = time.monotonic()
            tokens = [example.tokens for example in batch]
            optimizer.param_groups[0]["lr"] = real_common.warmup(job, step)
            losses.append(_step(torch, model, device, optimizer, tokens,
                                [job.label_ids[example.label] for example in batch], micro, checkpoint=checkpoint))
            tok_count += sum(map(len, tokens))
            if step == 0:
                if device.type == "cuda":
                    free = torch.cuda.mem_get_info(device)[0] // 2**20
                    peak = torch.cuda.max_memory_allocated(device) // 2**20
                else:
                    free, peak = _cpu_memory()[1], _cpu_peak()
                settings = eligibility.settings(job.batch, free, peak, peak)
                micro, checkpoint = settings["micro_batch"], settings["grad_checkpoint"]
            state = control()
            if state == "yield" and step + 1 >= job.min_steps:
                yielded = True
                break
            if state == "throttle":
                time.sleep(time.monotonic() - started)
        peak = torch.cuda.max_memory_allocated(device) // 2**20 if device.type == "cuda" else _cpu_peak()
        return dict(b={name: (tuple(adapter.b.shape), array("f", adapter.b.detach().cpu().flatten().tolist()))
                       for name, adapter in adapters.items()},
                    steps_done=len(losses), examples=len(losses) * job.batch, tok_count=tok_count,
                    loss_first_e6=round(losses[0] * 1e6), loss_last_e6=round(losses[-1] * 1e6),
                    peak_mem_mb=peak, yielded=yielded, compute_dtype="fp16" if device.type == "cuda" else "fp32")

    def evaluate(self, model_dir, job, a, candidates, sets):
        import torch

        model, _, device = self._load(model_dir)
        adapters = _attach(torch, model, job, a, candidates[0])
        labels = torch.tensor(job.label_ids, device=device)

        def measure(example):
            logits = _logits(torch, model, device, [example.tokens])
            label = torch.tensor([job.label_ids[example.label]], device=device)
            loss = torch.nn.functional.cross_entropy(logits, label)
            correct = torch.argmax(logits[0, labels])
            return float(loss.item()), int(correct.item()) == example.label

        results = []
        with torch.no_grad():
            for index, candidate in enumerate(candidates):
                for name, adapter in adapters.items():
                    shape, values = candidate[name]
                    if tuple(adapter.b.shape) != shape:
                        raise ValueError("candidate shape differs from the model")
                    adapter.b.copy_(torch.tensor(values.tolist(), dtype=torch.float32, device=device).reshape(shape))
                results.append(real_common.scores(index, sets, measure))
        return results

    def preflight(self, model_dir, job):
        import torch

        device = self._device(torch)
        cuda = device.type == "cuda"
        dtype = torch.float16 if cuda else torch.float32
        matrix = torch.ones((512, 512), device=device, dtype=dtype)
        device_ok = bool(torch.isfinite(matrix @ matrix).all().item())
        started = time.monotonic_ns()
        model, tokenizer, _ = self._load(model_dir)
        load_ms = (time.monotonic_ns() - started) // 1_000_000
        a, b = {}, {}
        for name, out, inn in self.layout(model_dir, job.layer_from, job.layer_to, job.targets):
            a[f"{name}.a"] = ((job.rank, inn), array("f", [0.01]) * (job.rank * inn))
            b[f"{name}.b"] = ((out, job.rank), array("f", [0]) * (out * job.rank))
        adapters = _attach(torch, model, job, a, b)
        optimizer = _optimizer(torch, adapters, job)
        if cuda:
            torch.cuda.reset_peak_memory_stats(device)
        tokens, target = (0,) * job.seq_cap, job.label_ids[0]
        started = time.monotonic_ns()
        for _ in range(3):
            _step(torch, model, device, optimizer, [tokens], [target], 1)
        if cuda:
            torch.cuda.synchronize(device)
        elapsed = max(1, time.monotonic_ns() - started)
        _step(torch, model, device, optimizer, [tokens, tokens], [target, target], 2)
        if cuda:
            torch.cuda.synchronize(device)
            free, total = (size // 2**20 for size in torch.cuda.mem_get_info(device))
            peak = torch.cuda.max_memory_allocated(device) // 2**20
        else:
            total, free = _cpu_memory()
            peak = _cpu_peak()
        return dict(device_ok=device_ok, mem_total_mb=total, mem_free_mb=free, model_load_ms=load_ms,
                    steps_per_ks=3 * 10**12 // elapsed, tok_per_s=3 * job.seq_cap * 10**9 // elapsed,
                    peak_mem_mb=peak, compute_dtype="fp16" if cuda else "fp32",
                    vocab_probe=real_common.probe_hash(tokenizer.encode(model_layout.PROBE_TEXT,
                                                                       add_special_tokens=False)))

    def tokenize(self, model_dir, texts):
        from transformers import AutoTokenizer

        root = model_layout.local_model(model_dir)
        tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True, trust_remote_code=False)
        return [tokenizer.encode(text, add_special_tokens=False) for text in texts]
