# Inference interface (INF.0)

Spec for INF.1–INF.4 and the parts W4.8, INF.5 and DEC.4 rely on. Built so far: `src/hera/inference/__init__.py`,
`src/hera/inference/router.py`, `src/hera/inference/adapters/{command,llamacpp,openai}.py` and
`src/hera/artifacts/outputs.py`. Sources:
`HERA-architecture-evolution.md` §4.4–4.5, §4.8, §8.2 and coordinator review (ARCH); `R3-inference-backends.md`
§7, §9 (R3); `docs/ARTIFACTS.md` §6–9; `docs/DHCA-v2.md` §5. Section 11 lists choices the sources did not fix.

## 1. What this is, and what it is not

One workload-agnostic way to say "run this model or command on these artifacts" and get back an **artifact
hash, never a value**. Inputs are hashes too, so every call is cacheable and replayable.

- `ModelProvider.complete` stays as it is for the agent loop; INF units change nothing in `providers/`.
- No streaming: the gateway reads the whole body (`max_response_bytes`), and so does every adapter.
- No new network code: remote calls use `Gateway.send`, loopback calls use `modelhost.py` (section 8).
- Not a scheduler: which *worker* runs a DHCA job is W4.2's; this router picks an *adapter* (section 7).

## 2. Workloads

`WORKLOADS = ("command", "chat", "score", "embed")`: exactly these, in this order (coordinator review).

| Workload | Meaning | Adapter (R3 §9) | Built by |
|---|---|---|---|
| `command` | sandboxed argv over a cwd tree artifact | `command` over `WorkerRuntime` | INF.4 |
| `chat` | one non-streaming chat completion, no tools | `openai` (wraps `OpenAICompatProvider`) | INF.2 |
| `score` | choice-token probabilities over 2–26 options | `llamacpp` (native `n_probs`) | INF.3 |
| `embed` | one vector per input | `openai` (`/v1/embeddings`) | declared; no unit builds it yet |

Anything else (`rerank`, `asr`, `classify`, `solve`, ...) is refused with `unknown_workload`. Non-LLM jobs
(ORT, solvers, GBT) are `command` jobs. Until an adapter declares `embed`, the router refuses it with
`no_adapter`.

## 3. Job spec v2

A job spec is an artifact: canonical JSON bytes, stored by hash, indexed with kind `config`, labelled from
its inputs. It is the "job spec artifact" of DHCA-v2 §5; there is no separate v1 on any wire.

```json
{"determinism":"exact","inputs":["<64 hex>"],"limits":{"max_output_bytes":2000000,"wall_s":300},
 "model_ref":null,"params":{"argv":["python","-m","pytest","-q"],"env":{}},"requires":{},"v":2,
 "workload":"command"}
```

**Fields** (all required; no others):

| Key | Type | Rule |
|---|---|---|
| `v` | int | exactly `2` |
| `workload` | string | one of `WORKLOADS` |
| `model_ref` | string or null | `null` for `command`; else `provider:<name>` (an exact key of `[providers]` in `hera.toml`) or `sha256:<64 hex>` (a `models.lock` digest, after SEC.3). Never a free model name |
| `inputs` | list of strings | 64 lower-case hex artifact ids, 1–256 entries, order significant (message order for chat) |
| `params` | object | workload-specific, table below |
| `requires` | object | optional keys `adapter`, `runtime` (strings), `min_mem_bytes`, `gpu_count` (ints), `accel` (string) |
| `limits` | object | ints only: `wall_s`, `cpu_s`, `memory_mb`, `max_output_bytes`, `max_tokens` (which apply: table below) |
| `determinism` | string | `exact`, `seeded` or `nondeterministic` |

**Labels are not a field.** The spec's label is its own artifact label, derived from its inputs; a caller
cannot declare one (ARCH §4.4 listed `labels`; it is left out so the hash never depends on a label).

**Per-workload params and limits:**

| Workload | `params` | `inputs` | `limits` used |
|---|---|---|---|
| `command` | `argv` (list of strings, 1–256), `env` (object string → string, may be empty) | exactly 1: the cwd tree (manifest id) | `wall_s`, `cpu_s`, `memory_mb`, `max_output_bytes` |
| `chat` | `roles` (list, same length as `inputs`, each `system`/`user`/`assistant`), optional `temperature_milli` (int 0–2000, default 0), optional `seed` (int) | 1–256, one per message | `max_tokens` (required), `wall_s`, `max_output_bytes` |
| `score` | `options` (2–26 unique strings matching `[A-Za-z0-9_.:-]{1,64}`) | exactly 1: the prompt | none; `determinism` must be `exact` |
| `embed` | none (`{}`) | 1–256, one text each | `wall_s`, `max_output_bytes` |

`seeded` requires `params.seed`. Message text, prompts and file contents are never inline, only as inputs.

**Canonical encoding** (same rules as the tree manifest, ARTIFACTS §3):
`json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")`, no whitespace,
no trailing newline, no BOM. Allowed JSON values: objects, lists, strings, integers, `true`/`false`, `null`.
**No floats anywhere** (they have no single canonical text); a bool where an int is expected is refused.
Strings are stored as given (no Unicode normalisation), at most 4096 characters each. Whole spec ≤ 65,536 bytes.

**Strict parse.** `parse_job_spec(data)` decodes, checks every rule above, re-encodes, and refuses unless the
re-encoding equals `data` byte for byte. Unknown key, missing key, wrong type, a `stream` key anywhere in
`params`, or a rule broken → `InferenceRefused("bad_spec")`; a workload outside the enum →
`InferenceRefused("unknown_workload")`.

**Hash.** `job_spec_hash(spec) = sha256(encode_job_spec(spec)).hexdigest()`. It is the spec's artifact id, the
DHCA `offer`'s job spec hash, and **the result cache key** (section 6).

## 4. Types and signatures

In `src/hera/inference/__init__.py` (INF.1). Stdlib only; no `privacy/`, `oracle/`, network or clock import.

```python
SPEC_VERSION, MAX_SPEC_BYTES, DETERMINISM = 2, 65_536, ("exact", "seeded", "nondeterministic")
REFUSALS = ("bad_spec", "unknown_workload", "no_adapter", "not_permitted", "model_unavailable",
            "requirement_unmet", "unhealthy", "not_supported", "unlabelled_input", "input_missing",
            "hash_mismatch", "no_sandbox", "blocked", "provider_error", "limit_exceeded")

@dataclass(frozen=True)
class JobSpec:                        # mappings are read-only views; encode_job_spec validates everything
    workload: str; model_ref: str | None; inputs: tuple[str, ...]
    params: Mapping[str, object]; requires: Mapping[str, object]; limits: Mapping[str, int]; determinism: str

def encode_job_spec(spec: JobSpec) -> bytes: ...     # validates, returns canonical bytes
def parse_job_spec(data: bytes) -> JobSpec: ...      # strict, see section 3
def job_spec_hash(spec: JobSpec) -> str: ...

class InferenceRefused(Exception):
    def __init__(self, code: str, detail: str = "") -> None: ...   # code in REFUSALS; detail never holds payload text

@dataclass(frozen=True)
class InferResult:
    spec_hash: str; workload: str
    output: str              # sha256 of the output artifact (kind worker-output)
    label: str               # RepoClass value of the output as indexed (never weaker than any input)
    adapter: str             # "openai" | "llamacpp" | "command"
    destination: str         # gateway destination name, or "local" (no gateway: modelhost or sandbox)
    runtime: str; runtime_version: str   # e.g. "openai_compat", "llama.cpp", "sandbox:bwrap"; version "" if unknown
    input_tokens: int; output_tokens: int; usage_reported: bool   # False: provider-flow estimate, or 0 (command)
    wall_ms: int             # measured by the coordinator with the injected monotonic clock
    cached: bool

@dataclass(frozen=True)
class ScoreResult:
    spec_hash: str
    output: str              # sha256 of the canonical score JSON (section 9), kind worker-output
    label: str; adapter: str; runtime_version: str     # adapter is always "llamacpp"
    options: tuple[str, ...] # caller order (as in the spec)
    order: tuple[str, ...]   # presented order: options[order...] were shown as A, B, C, ...
    ppm: tuple[int, ...] | None   # per option in CALLER order, parts per million, sums to 1_000_000; None if abstained
    abstained: bool
    reason: str              # "" or one of SCORE_ABSTAIN (section 9)
    wall_ms: int; cached: bool
```

In `interfaces.py` (INF.1; the diff only adds; existing protocols stay byte-identical). The dataclasses are
imported under `TYPE_CHECKING` so `interfaces.py` gains no runtime import:

```python
class InferenceBackend(Protocol):
    """One adapter bound to one destination. ARCH §4.5's arguments ride in a JobSpec: the key is what runs."""
    name: str                # adapter name
    destination: str         # gateway destination name, or "local"
    def health(self) -> dict: ...                  # {"ok": bool, "reason": str}; no network call for "local"
    def capabilities(self) -> dict: ...            # section 7; ints, strings, bools and lists only
    def infer(self, spec: "JobSpec", *, task_id: str | None = None) -> "InferResult": ...
    def score(self, spec: "JobSpec", *, task_id: str | None = None) -> "ScoreResult": ...

class OutputRecorder(Protocol):
    """Checks parents, stores output bytes and labels them. Lives in artifacts/outputs.py (section 5).
    Both methods raise InferenceRefused("unlabelled_input") if a parent has no labels row or no class."""
    def check_parents(self, label_inputs: Sequence[str]) -> str: ...  # derived class; before any run, send or lookup
    def record_output(self, data: bytes, *, label_inputs: Sequence[str], origin: str) -> tuple[str, str]: ...
        # returns (artifact hash, label class as indexed)
```

`infer` with `workload == "score"`, or `score` with any other workload, or a workload the adapter does not
declare → `InferenceRefused("not_supported")` before any work. Adapters take `clock`, `recorder`, `store` and
`cache` in their constructor (injected; tests pass fakes). `wall_ms = round((clock() - t0) * 1000)` around the
run only; a cache hit reports the lookup time.

## 5. Output labels and artifacts

**Rule: an output's label is never weaker than any input's.** The label parents of a job are
`artifact:<spec_hash>`, `artifact:<h>` for every input, and `artifact:<digest>` when `model_ref` is a
`sha256:` digest. Before anything runs, every parent must have a `labels` row with a class; one without →
`unlabelled_input`, nothing runs or is sent. The output's class is the strictest parent class (public <
personal < proprietary < sensitive), its findings the union of the parents' findings, `derived_from` the
parent ids: the same rule as `privacy.labels.derive`.

**How bytes become an artifact** (the reference recorder):
1. `store.put(data)` → `h` (`h == sha256(data)`).
2. `artifacts.index.record(conn, store, h, kind="worker-output", label=<strictest>, origin=origin)`, with
   `origin` `local:inference` for local runs, `worker:<worker_id>` for outputs received from a worker. An
   already-indexed `h` keeps its kind and origin; its label is only ever raised.
3. Write the `artifact:<h>` labels row with the index's final class (the v8 mirror trigger refuses any
   other), findings = existing ∪ parents', `derived_from` = parent ids. `scanned_at` stays NULL (the gateway
   scans on every send; W4.5 scans before any transfer).

**Where the recorder lives.** Labelling is privacy authority, and SEC.1 forbids `inference/` to import
`privacy/`. The recorder is `src/hera/artifacts/outputs.py`, built in INF.1 (artifacts already imports
`privacy.labels`). Its rules: an unlabelled parent is refused; output class = strictest parent; an existing
label is only ever raised. `inference/` never imports `artifacts/outputs.py`: the caller injects it, and
adapters never compute or write a label themselves.

**Hidden checks and receipts never leave.** An input holding hidden-check or receipt content sent to any
non-local destination is refused, whatever the grants. This is enforced outside `inference/`, in the
gate/gateway path (the rule W4.4a builds, its DONE 5, applied to every non-local destination), so INF.2
merges after W4.4a.

**What each output artifact holds** (bytes chosen so the same answer gives the same hash):

| Workload | Output bytes |
|---|---|
| `chat` | the reply text, UTF-8, exactly as `ModelReply.text` (not the HTTP body: ids and timestamps would change the hash) |
| `embed` | canonical JSON `{"count":N,"data":"<base64>","dim":D,"format":"f32le"}`, row-major float32 little-endian |
| `score` | canonical JSON of section 9 |
| `command` | canonical JSON `{"exit":int|null,"stderr":"<hash>","stdout":"<hash>","timed_out":bool,"tree":"<hash>"|null,"truncated":bool}`; stdout, stderr and the output tree are themselves `worker-output` artifacts with the same label |

Output over `limits.max_output_bytes` (default 2,000,000, as the gateway's) → `limit_exceeded`, nothing stored.

## 6. Result cache: the job-spec hash is the key

`ResultCache` in `inference/__init__.py` (INF.1): one file per entry,
`HERA_HOME/inference/results/<class>/<name>`, content = the output hash (64 hex, no newline), written to a
temp name then renamed. No schema change.

- **Partition.** `<class>` is the class `check_parents` returns. It is called before the lookup (so an
  unlabelled input is refused even on a would-be hit), and the lookup reads only that class's partition.
- **Name.** `<name>` is `<spec_hash>`. For a `provider:<name>` model ref, which is mutable config, it is
  `<spec_hash>.<fp>` until SEC.3, where `fp` = SHA-256 of the canonical JSON `{"kind","model","url"}` of
  that provider entry (kind, effective URL, model id). The adapter computes `fp` and passes it in.
- **Lookup** only for `exact` or `seeded`; `nondeterministic` jobs always run and never write an entry.
- **Hit** = entry present, well formed, and `store.has(output)`; anything else is a miss, overwritten after
  the run. On a hit nothing runs or is sent; the adapter calls `record_output(store.get(output), ...)` again,
  so the label is raised if any parent got stricter. `cached=True`.
- **Written** after a successful run only: never for a refusal, an error or a score abstention.
- Every adapter uses one helper, `cached_or_run(cache, cls, spec_hash, fp, determinism, run)`.

## 7. Adapters, registration, routing

**Registration is a fixed table, not a plugin system.** `inference/adapters/__init__.py` (INF.2) holds
`ADAPTER_MODULES = {"command": ".command", "llamacpp": ".llamacpp", "openai": ".openai"}`, imported lazily by
these fixed names; a module not present yet makes that adapter absent with reason `not built`, so INF.3 and
INF.4 add a file and edit nothing else. No entry points, no module path from config. Each adapter module
defines `NAME`, `WORKLOADS` (a constant subset of the enum) and `build(...) -> list[InferenceBackend]`:

| Adapter | `WORKLOADS` | Instances built from | `destination` |
|---|---|---|---|
| `openai` | `("chat",)` (`embed` added by the unit that builds it) | each usable `ProviderSet` entry of kind `openai_compat` (incl. W4.8's worker provider) | the provider's name |
| `llamacpp` | `("score",)` | `ProviderSet.host` (the supervised `ModelHost`), if set | `"local"` |
| `command` | `("command",)` | an injected `WorkerRuntime` | `"local"` |

**Capabilities and the snapshot.** `capabilities()` returns `{"adapter", "destination", "workloads":
[sorted], "models": [sorted model_refs], "runtime", "runtime_version", "slots", "accel", "gpu_count",
"mem_bytes", "healthy"}` (unknown values `null`; `healthy` from `health()` when the snapshot is taken). The
capability snapshot is the list of these dicts; its hash is the SHA-256 of its canonical JSON after sorting by
`(adapter, destination)`. INF.5's optional fields (`adapters`, `slots`, `resident_models`) feed the same keys
for remote workers; a missing optional field never drops a backend by itself.

**Router** (`inference/router.py`, INF.1). Pure: no I/O, clock or randomness; no `privacy/`, `oracle/` or
network import.

```python
@dataclass(frozen=True)
class Route: adapter: str; destination: str; snapshot_hash: str
def route(spec: JobSpec, snapshot: Sequence[Mapping], permitted: AbstractSet[str]) -> Route: ...  # or raises InferenceRefused
```

`permitted` is the set of destinations the privacy gate allows for this job's label, computed by the caller
*before* routing (`PrivacyGate` runs before the router; `"local"` is always in it). Steps, in order; the step
that empties the candidate set names the refusal:
1. workload not in `WORKLOADS` → `unknown_workload`.
2. keep entries whose `workloads` contains it → else `no_adapter`.
3. keep `healthy` ones → else `unhealthy`.
4. keep destinations in `permitted` → else `not_permitted`.
5. keep entries whose `models` contains `model_ref` (`command`: `model_ref` must be null) → else `model_unavailable`.
6. keep entries meeting every `requires` key (`adapter`, `runtime` equal; `gpu_count`, `min_mem_bytes` at
   least; a `null` capability value = not met, default-deny) → else `requirement_unmet`.
7. keep adapters listed in `PREFERENCE[workload]`, and for `score` only `"local"` → else `no_adapter`.
8. sort by `(PREFERENCE[workload].index(adapter), destination != "local", destination, adapter)` and take the first.

`PREFERENCE = {"command": ("command",), "chat": ("openai",), "embed": ("openai", "llamacpp"),
"score": ("llamacpp",)}`. Same spec, same snapshot (in any order) and same `permitted` → same `Route`.

## 8. What goes through the gateway, what through modelhost

| Call | Path | Recorded in |
|---|---|---|
| `chat`/`embed` to a remote API | `provider.complete` → `Gateway.send` (gate, scanners, default-deny, `max_response_bytes`, timeout) | cost ledger, transmission log |
| `chat` to a worker-served model (W4.8) | same; the gateway treats the worker as remote. On the worker, `worker/serve.py` forwards to `127.0.0.1` only through the `modelhost.py` loopback helper | cost ledger, transmission log |
| `chat` to the local host | `provider.complete` with the `ModelHost` lease; a loopback destination (`_decide_local`), as today | ledger (local tier) |
| `score` | `ModelHost.n_probs_completion`, 127.0.0.1 only; never remote in v1 | output artifact only |
| `command` | `WorkerRuntime.run` → `sandbox.run`, local | output artifacts |
| `command` on a DHCA worker | not this adapter: W4 protocol, `Gateway.send` with `purpose="dhca:*"` | DHCA tables |

`inference/` imports no `socket`, `http`, `urllib` or `ssl` (test). A gateway refusal surfaces as `blocked` (with
the gateway's fixed reason), a provider failure as `provider_error`; neither carries payload text. Hidden-check
or receipt inputs to any non-local destination are refused in the gate/gateway path, grants or not (section 5).

## 9. Scoring: llama.cpp-native only

Chat-endpoint logprobs are unverified for most servers (R3 §7), so `score` exists only on the `llamacpp`
adapter, over loopback, through E0's `ModelHost.n_probs_completion` (it sends `n_probs` and
`logprobs`/`top_logprobs` together). If E0's real run shows that helper cannot get per-token probabilities,
INF.3 adds a `/completion` helper to `modelhost.py` (its MAY TOUCH allows that); nothing else changes.

1. **Order.** `order = sorted(options, key=lambda o: hmac_sha256(key, bytes.fromhex(spec_hash) + b"\0" + o.encode()))`,
   `key` injected (coordinator secret; tests pass an invented one). Letters A, B, C, ... are assigned in `order`.
2. **Prompt** sent: the prompt artifact's text, `\n`, one line `<letter>) <option>` per option in `order`, then
   `Answer with one letter only. Answer:`. `n_probs=20`, `max_tokens=1`, temperature 0, thinking off.
3. **Read** the first generated token's candidates in the four shapes `probe.first_token_candidates` reads.
   Mass of a letter = sum over candidates whose `token.strip()` equals it, of `exp(logprob)` (key `logprob`)
   or `prob` (key `prob`).
4. **Renormalise over the option letters only**: `p_k = m_k / Σ m`. Other tokens are ignored, not "other".
5. **ppm**: `floor(p_k * 1e6)`, then hand out the remainder by largest fractional part, ties by presented
   order; report in caller order. No temperature scaling here (DEC.2 does that).
6. **Abstain, never guess.** `SCORE_ABSTAIN = ("no_token_probs", "option_token_missing", "http_error",
   "host_unavailable")`: no probabilities in the reply; any letter with zero mass; non-200; `HostError` or
   `HostBusy`. An abstention still returns a `ScoreResult` (`ppm=None`) with an output artifact, is not
   cached, and the decision caller falls back to its rule default. A prompt that is not UTF-8 → `bad_spec`.
7. **Score JSON** (canonical): `{"abstained":bool,"options":[...],"order":[...],"ppm":[...]|null,"reason":"..."}`.

## 10. Acceptance lists (test-checkable)

Common to all four: no real model or provider call, invented data only, no clock read in pure functions,
`tests/test_network_isolation.py` unedited, `inference/` imports nothing from `privacy/`, `oracle/`,
`experiments/promotion` (AST check in each unit's tests until SEC.1 lands).

**INF.1 — protocols, job spec, cache, router, recorder** (adds `src/hera/artifacts/outputs.py`;
`tests/test_inference_router.py`)
1. `interfaces.py` diff only adds lines; every existing protocol's source is unchanged.
2. `WORKLOADS == ("command", "chat", "score", "embed")`.
3. `encode(parse(b)) == b` for a canonical example of each workload; spaces, unsorted keys, a trailing
   newline or upper-case hex → `bad_spec`.
4. Float value, bool for int, unknown key, `v != 2`, 257 inputs, 65,537 bytes, `stream` in params,
   `seeded` without `seed`, `score` not `exact` → `bad_spec`; `"workload":"rerank"` → `unknown_workload`.
5. `job_spec_hash(s) == sha256(encode_job_spec(s)).hexdigest()`.
6. Same spec + snapshot + permitted → same `Route`; a shuffled snapshot → same `Route` and `snapshot_hash`.
7. Each refusal of section 7 steps 1–7 produced by a hand-built snapshot, with that code.
8. `score` never routes to `openai` even if a snapshot entry falsely lists it; a destination outside `permitted` is never chosen.
9. `router.py` imports no `privacy`, `oracle`, `time`, `datetime`, `random`, `socket`, `http`, `urllib`.
10. `ResultCache`: round trip; missing, short or non-hex entry → miss; `nondeterministic` → no entry written.
11. Cache partitions: an entry written under one class is never found by a lookup under another; for a
    `provider:` ref, changing the provider's kind, URL or model id changes the entry name (miss).
12. `outputs.py`: unlabelled parent → `unlabelled_input` (both methods); `check_parents` returns the
    strictest parent class; output indexed `worker-output` with that class; an existing stricter label is
    kept and a weaker one never written.
13. No module under `inference/` imports `artifacts.outputs` (AST check).

**INF.2 — OpenAI-compatible adapter** (`tests/test_inference_openai.py`)
1. `providers/openai_compat.py` untouched; the existing provider tests pass unchanged.
2. Recorded-response test (fake gateway transport): `chat` returns `InferResult` whose `output` is the
   SHA-256 of the reply text, indexed `worker-output`, origin `local:inference`, label = strictest input.
3. A sensitive input to a remote destination: `blocked`, transport spy sees zero sends, no output artifact.
4. An input with no labels row: `unlabelled_input` before any send.
5. `score(...)` → `not_supported`; `capabilities()["workloads"] == ["chat"]` (plus `embed` only if built).
6. Same `exact` spec twice → one send, second result `cached=True`; remote call writes a ledger row.
7. `adapters/__init__.py` lists exactly the three names; a missing module → absent with `not built`.
8. Seeded hidden-check marker in an input to a remote destination, with a declassified grant present →
   `blocked` by the gateway, zero sends, marker in no output, log or error text (after W4.4a).
9. Changed provider fingerprint → cache miss and a new send.

**INF.3 — llama.cpp native `score`** (`tests/test_inference_llamacpp.py`; fake at the `n_probs_completion`
seam or a loopback server defined in the test file, invented replies only)
1. Only `ModelHost.n_probs_completion` is called (spy); no gateway call; destination `"local"`.
2. Hand-computed case with extra non-option tokens: `ppm` matches, sums to 1,000,000, caller order.
3. Missing letter → `option_token_missing`; no probabilities → `no_token_probs`; HTTP 500 → `http_error`;
   `HostError` → `host_unavailable`; each with `ppm=None` and no cache entry.
4. Fixed key + spec → the fixed expected `order`; `order` is in the result and the output JSON; `ppm`
   unchanged in caller order when only the key changes and the fake answers by option, not by letter.
5. All four reply shapes parse; `logprob` and `prob` keys both handled.
6. `infer(...)` → `not_supported`; second identical non-abstained call → zero host calls.
7. Output label = strictest of prompt and spec labels; the recorder is injected (no import of `artifacts.outputs`).

**INF.4 — command adapter + cache** (`tests/test_inference_command.py`)
1. Runs over an injected `WorkerRuntime` locally (spy sees argv, cwd artifact, limits from the spec).
2. Input bytes not matching their hash → `hash_mismatch`; sandbox mechanism `none` → `no_sandbox`; zero runs.
3. Same `exact` spec hash and class → cached output returned, zero executions, `cached=True`.
4. A changed input hash → a different spec hash → runs again; an input raised to a stricter class → new
   partition → runs again.
5. Output JSON canonical; stdout, stderr and tree are `worker-output` with the strictest input label.
6. `chat`/`score` specs → `not_supported`.

**W4.8 relies on:** worker models are `openai` instances with the worker as destination; no `score` on workers in v1.

## 11. Decisions taken here (not fixed by the inputs)

1. `infer`/`score` take a `JobSpec` instead of ARCH §4.5's loose arguments (same content, so the hash is exact).
2. `labels` left out of the job spec; `requires.max_seconds` became `limits.wall_s`; no floats in specs.
3. Job spec artifact kind is `config` (W1.0 reserves `manifest` for trees; ARCH said `manifest`).
4. `model_ref` is `provider:<name>` until SEC.3's `models.lock` digests exist; the cache name adds a
   provider-config fingerprint meanwhile.
5. Chat output bytes are the reply text, not the HTTP body.
6. Labelling goes through an injected `OutputRecorder` in `artifacts/outputs.py`, built in INF.1.
7. Cache: file per entry under `HERA_HOME/inference/results/<class>/`, `exact`/`seeded` only.
8. Score: E0's chat-endpoint helper first; option letters A–Z; probabilities as ppm integers; abstentions not cached.
9. `embed` is declared but built by no unit yet.

Coordinator review applied 2026-11-23.

**Amendment 2026-11-23 (coordinator review of INF.1):** in section 5 step 3, an output's `derived_from` = the ids already on its label row ∪ the new parent ids (one hash can be derived from different parents). `cached_or_run` does not record on a cache hit: each adapter (INF.2, INF.4) re-records the hit through the OutputRecorder, with a test.
