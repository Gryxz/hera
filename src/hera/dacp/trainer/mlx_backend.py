"""Local MLX trainer for frozen-A, trainable-B DACP adapters."""
from __future__ import annotations

from array import array
import time

from hera.dacp import eligibility
from hera.dacp.trainer import model_layout, real_common


def _load(model_dir):
    import mlx_lm

    root = model_layout.local_model(model_dir)
    model, tokenizer = mlx_lm.load(str(root), trust_remote_code=False,
                                   tokenizer_config={"trust_remote_code": False, "local_files_only": True})
    model.freeze()
    model.eval()
    return model, tokenizer


def _attach(model, job, a, b):
    import mlx.core as mx
    import mlx.nn as nn

    class Adapter(nn.Module):
        def __init__(self, base, fixed, initial):
            super().__init__()
            self.base, self.a, self.b = base, fixed, initial
            self.freeze()
            self.unfreeze(keys=["b"], recurse=False)

        def __call__(self, x):
            delta = ((x.astype(mx.float32) @ self.a.T) @ self.b.T) * (job.scale_milli / 1000)
            base = self.base(x)
            return base + delta.astype(base.dtype)

    wrapped = {}
    for name, layer, group, module in model_layout.target_modules(job.layer_from, job.layer_to, job.targets):
        parent = getattr(model.layers[layer], group)
        weight = getattr(parent, module)
        if type(weight) is not nn.Linear or weight.weight.dtype != mx.float16:
            raise ValueError("expected an unquantized fp16 linear projection")
        a_shape, a_data = a[f"{name}.a"]
        b_shape, b_data = b[f"{name}.b"]
        if (a_shape, b_shape) != ((job.rank, weight.weight.shape[1]), (weight.weight.shape[0], job.rank)):
            raise ValueError("adapter shape differs from the model")
        adapter = Adapter(weight, mx.array(a_data.tolist(), dtype=mx.float32).reshape(a_shape),
                          mx.array(b_data.tolist(), dtype=mx.float32).reshape(b_shape))
        setattr(parent, module, adapter)
        wrapped[f"{name}.b"] = adapter
    return wrapped


def _predict(model, tokens, forward=None):
    import mlx.core as mx

    width = max(map(len, tokens))
    batch = [list(row) + [0] * (width - len(row)) for row in tokens]
    logits = (model if forward is None else forward)(mx.array(batch))
    return logits[mx.arange(len(batch)), mx.array([len(row) - 1 for row in tokens])].astype(mx.float32)


def _update(model, optimizer, loss_grad, tokens, labels, micro):
    import mlx.core as mx
    from mlx.utils import tree_map

    total_grad = None
    losses = []
    for start in range(0, len(tokens), micro):
        loss, grads = loss_grad(model, tokens[start:start + micro], labels[start:start + micro])
        total_grad = grads if total_grad is None else tree_map(lambda left, right: left + right, total_grad, grads)
        mx.eval(total_grad)
        losses.append(float(loss.item()))
    optimizer.update(model, tree_map(lambda grad: grad / len(losses), total_grad))
    mx.eval(model.parameters(), optimizer.state)
    return sum(losses) / len(losses)


def _optimizer(model, job, *, checkpoint_gradients=False):
    import mlx.core as mx
    import mlx.nn as nn
    import mlx.optimizers as optim
    from mlx.nn.utils import checkpoint

    def forward_tokens(tokens):
        return model(mx.stop_gradient(tokens))

    forward = checkpoint(model, forward_tokens) if checkpoint_gradients else None

    def loss(net, tokens, labels):
        return nn.losses.cross_entropy(_predict(net, tokens, forward), mx.array(labels), reduction="mean")

    optimizer = optim.AdamW(learning_rate=job.lr_e9 / 1e9, betas=[job.beta1_e6 / 1e6, job.beta2_e6 / 1e6],
                            eps=job.eps_e12 / 1e12, weight_decay=job.wd_e9 / 1e9, bias_correction=True)
    return optimizer, nn.value_and_grad(model, loss)


def _trial(model, job, optimizer, loss_grad, batch, steps):
    import mlx.core as mx

    start = time.monotonic_ns()
    for _ in range(steps):
        _update(model, optimizer, loss_grad, [(0,) * job.seq_cap] * batch, [job.label_ids[0]] * batch, batch)
    return max(1, time.monotonic_ns() - start), mx.get_peak_memory()


class Backend:
    name = "mlx"

    def layout(self, model_dir, layer_from, layer_to, targets):
        root = model_layout.local_model(model_dir)
        names = {f"model.layers.{layer}.{group}.{module}.weight": name
                 for name, layer, group, module in model_layout.target_modules(layer_from, layer_to, targets)}
        layout = []
        for file, weights in model_layout.weight_files(root, list(names)).items():
            header = model_layout.safetensors_header(root / file)
            for weight in weights:
                model_layout.ensure_unquantized(weight, header)
                tensor = header[weight]
                if tensor["dtype"] != "F16" or len(tensor["shape"]) != 2:
                    raise ValueError("expected two-dimensional fp16 weights")
                out, inn = tensor["shape"]
                layout.append([names[weight], out, inn])
        return sorted(layout)

    def _load_attached(self, model_dir, job, a=None, b=None):
        model, tokenizer = _load(model_dir)
        if a is None:
            a, b = {}, {}
            for name, out, inn in self.layout(model_dir, job.layer_from, job.layer_to, job.targets):
                a[f"{name}.a"] = ((job.rank, inn), array("f", [0.01]) * (job.rank * inn))
                b[f"{name}.b"] = ((out, job.rank), array("f", [0.0]) * (out * job.rank))
        adapters = _attach(model, job, a, b)
        return model, tokenizer, adapters

    def train(self, model_dir, job, a, b, examples, control):
        import mlx.core as mx

        model, _, adapters = self._load_attached(model_dir, job, a, b)
        optimizer, loss_grad = _optimizer(model, job, checkpoint_gradients=True)
        mx.reset_peak_memory()
        losses, tok_count, yielded = [], 0, False
        # The first training step measures memory at micro-batch 1.
        micro = 1
        for step, batch in enumerate(real_common.batches(examples, job)):
            started = time.monotonic()
            optimizer.learning_rate = real_common.warmup(job, step)
            tokens = [example.tokens for example in batch]
            losses.append(_update(model, optimizer, loss_grad, tokens,
                                  [job.label_ids[example.label] for example in batch], micro))
            tok_count += sum(map(len, tokens))
            if step == 0:
                memory = mx.device_info()["memory_size"]
                peak = mx.get_peak_memory()
                settings = eligibility.settings(job.batch, max(0, memory - mx.get_active_memory()) // 2**20,
                                                peak // 2**20, peak // 2**20)
                micro = settings["micro_batch"]
                if not settings["grad_checkpoint"]:
                    _, loss_grad = _optimizer(model, job)
            state = control()
            if state == "yield" and step + 1 >= job.min_steps:
                yielded = True
                break
            if state == "throttle":
                time.sleep(time.monotonic() - started)
        return dict(b={name: (tuple(module.b.shape), array("f", module.b.flatten().tolist()))
                       for name, module in adapters.items()},
                    steps_done=len(losses), examples=len(losses) * job.batch, tok_count=tok_count,
                    loss_first_e6=round(losses[0] * 1e6), loss_last_e6=round(losses[-1] * 1e6),
                    peak_mem_mb=mx.get_peak_memory() // 2**20, yielded=yielded, compute_dtype="fp16")

    def evaluate(self, model_dir, job, a, candidates, sets):
        import mlx.core as mx
        import mlx.nn as nn

        model, _, adapters = self._load_attached(model_dir, job, a, candidates[0])
        labels = mx.array(list(job.label_ids))
        results = []

        def measure(example):
            logits = _predict(model, [example.tokens])[0]
            loss = nn.losses.cross_entropy(logits, mx.array(job.label_ids[example.label]))
            correct = mx.argmax(logits[labels])
            return float(loss.item()), int(correct.item()) == example.label

        for index, candidate in enumerate(candidates):
            for name, adapter in adapters.items():
                shape, values = candidate[name]
                if tuple(adapter.b.shape) != shape:
                    raise ValueError("candidate shape differs from the model")
                adapter.b = mx.array(values.tolist(), dtype=mx.float32).reshape(shape)
            results.append(real_common.scores(index, sets, measure))
        return results

    def preflight(self, model_dir, job):
        import mlx.core as mx

        with mx.stream(mx.gpu):
            matrix = mx.ones((512, 512), dtype=mx.float16)
            mx.eval(matrix @ matrix)
            started = time.monotonic_ns()
            model, tokenizer, _ = self._load_attached(model_dir, job)
            load_ms = (time.monotonic_ns() - started) // 1_000_000
            optimizer, loss_grad = _optimizer(model, job)
            mx.reset_peak_memory()
            elapsed, _ = _trial(model, job, optimizer, loss_grad, 1, 3)
            _, peak = _trial(model, job, optimizer, loss_grad, 2, 1)
            memory = mx.device_info()["memory_size"]
        return dict(device_ok=True, mem_total_mb=memory // 2**20,
                    mem_free_mb=max(0, memory - mx.get_active_memory()) // 2**20, model_load_ms=load_ms,
                    steps_per_ks=3 * 10**12 // elapsed, tok_per_s=3 * job.seq_cap * 10**9 // elapsed,
                    peak_mem_mb=peak // 2**20, compute_dtype="fp16",
                    vocab_probe=real_common.probe_hash(tokenizer.encode(model_layout.PROBE_TEXT, add_special_tokens=False)))

    def tokenize(self, model_dir, texts):
        from mlx_lm.utils import load_tokenizer

        root = model_layout.local_model(model_dir)
        tokenizer = load_tokenizer(root, {"trust_remote_code": False, "local_files_only": True})
        return [tokenizer.encode(text, add_special_tokens=False) for text in texts]
