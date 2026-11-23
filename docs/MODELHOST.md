# Local model host supervisor (S5b)

Code: `src/hera/modelhost.py`. Tests: `tests/test_modelhost.py`, with the fake model process
`tests/fake_model_server.py`, `tests/test_runtimes.py`, `tests/test_hostcheck.py`. Runtime ports: `src/hera/runtimes.py`.
Conformance check: `src/hera/hostcheck.py`. CLI: `hera host status | start | stop | reset | runtimes | check`.

The supervisor starts, health-checks, leases, evicts, reloads and restarts **a child process that
speaks the OpenAI-compatible HTTP protocol on 127.0.0.1**. It knows nothing about the model. Which
runtime that child is (MLX, llama.cpp, Ollama, vLLM) is data: see "Runtime ports" below. The real MLX
worker and the Mac memory measurement are S5. Everything here is tested against the fake server, on any
machine; **no runtime port has been run against its real runtime yet**.

## What it does

- **Start.** Computes the context cap first (no room: state `no_room`, nothing is started). Refuses
  if anything already accepts connections on 127.0.0.1:`port` (it never adopts a process HERA did not
  start: content sent to a local destination skips the privacy gate, so a squatter on the port would
  receive private repository text). Spawns the command in its own session with stdin closed, stdout
  and stderr appended to `<home>/logs/modelhost.log` (never a pipe) and a scrubbed environment, then
  polls the readiness path on 127.0.0.1 until 200 (`GET /v1/models` for a raw command; the runtime
  port's own path, usually `/health`, for a port). A child that exits during startup, or is not healthy
  within `startup_timeout_s`, is killed and reaped (`HostStartError`). **Then it checks who answered**:
  the listener on the port must belong to the child's process group and be bound to 127.0.0.1 only
  (see "The port race"). Anything else kills the child and refuses.
- **Lease.** `lease()` is how a generation gets the model: it loads or reloads it if needed, replaces
  a dead or hung child (subject to the restart budget), marks the host busy so nothing can evict it,
  and yields the URL and the context cap. One lease at a time: a second one raises `HostBusy`
  at once (it never waits). `evict`, `before_sandbox_job` and `reset` raise `HostBusy` during a lease.
- **Evict.** SIGTERM to the child's whole process group, `5 s` of grace, then SIGKILL; the leader is
  reaped and the group is swept once more so no grandchild outlives it. Idempotent when nothing is loaded.
- **Strict alternation.** Reload takes about 3 s, so the model is evicted before every sandbox job
  (`before_sandbox_job`) and after `idle_evict_seconds` without use (`tick()`), and only one local
  generation runs at a time.
- **Health and restarts.** During a lease a loaded child gets `GET /v1/models` with `health_timeout_s`;
  `health_failures_to_restart` failures in a row kill it (event `hang`). A child that exited (event
  `crash`) is noticed by the next lease or by `tick()`; `tick()` only records it, the restart waits for
  the next lease. More than `max_restarts` restarts (after a crash, a hang or a failed start) within
  `restart_window_s` put the host in state `failed`: every lease raises `HostUnavailable` until a person
  runs `hera host reset`. The `failed` state is kept in `<home>/logs/modelhost.failed`, so it also holds
  for the next `hera run`.
- **No background threads.** `tick()` is called by whoever drives the host; tests drive it with a fake clock.

States: `evicted`, `starting`, `ready`, `failed`, `no_room`.

## How HERA uses it

- `[local_model].command` or `[local_model].runtime` set: `build_providers` builds one `ModelHost` and attaches it to every
  provider of tier `local`, kind `openai_compat`, whose URL is exactly `http://127.0.0.1:<port>` (scheme
  http, host literally `127.0.0.1`, the same port). A local provider pointing at that port without a
  command is unchanged. A command with no matching provider is reported in `built.absent` (key
  `[local_model].command`) and by `hera providers list`.
- A provider with a host takes a lease around each `complete()`, refuses (`ProviderError`, nothing sent,
  nothing recorded) a request whose estimated prompt tokens (request bytes / 3, which over-counts)
  plus `max_tokens` exceed the lease's context cap (the reply occupies the context too), always sends `chat_template_kwargs: {"enable_thinking": <setting>}` unless the
  caller passed its own, and turns `HostUnavailable`, `HostStartError` and `HostBusy` into `ProviderError`,
  so the orchestrator's provider-error handling applies and the coordinator never crashes because the host did.
- `sandbox.run` calls `before_each_job` hooks. `run_task` and `continue_task` install one that evicts every
  attached host before each sandbox job of the run: the verifications, the baseline run and the agent's
  `run_command` tool. A hook that fails is ignored; a job never fails because of the host. If a lease is
  active when a job starts (a second thread), the host is left alone and `evict_skipped` is logged.
  Not covered: sandbox jobs of commands that never go through `run_task` / `continue_task`
  (`hera verify`, `hera checks freeze`). No host is loaded in those processes.
- `hera run`, `hera task continue` and `hera providers check` evict the host in a `finally` block.

## Settings (`[local_model]` in hera.toml)

Every value is validated when the configuration is loaded: numbers must be finite and in range (a bool is
not a number), unknown keys are refused, and the error names the key.

| Key | Default | Meaning |
|---|---|---|
| `host_memory_limit_gb` | 9.0 | memory limit for the host (0 to 1024) |
| `max_context_tokens` | 12000 | upper bound on the context cap |
| `enable_thinking` | false | sent as `chat_template_kwargs.enable_thinking` (must be a bool) |
| `command` | `[]` | argv of the child; `{port}` and `{context}` are replaced. Empty: no supervised host |
| `port` | 8091 | 1024 to 65535 |
| `fixed_overhead_gb` | 8.0 | memory the model needs regardless of context |
| `kv_kb_per_token` | 81 | memory per context token, in KB |
| `min_context_tokens` | 2048 | below this many tokens the host does not load (`no_room`) |
| `reserve_gb` | 0.5 | free memory kept back when free memory is lower than the limit |
| `idle_evict_seconds` | 60 | idle time before eviction |
| `evict_before_sandbox` | true | evict before each sandbox job |
| `startup_timeout_s` | 60 | how long to wait for the first healthy answer |
| `health_timeout_s` | 2 | timeout of one health check |
| `health_failures_to_restart` | 3 | failed checks in a row before a kill and restart |
| `max_restarts` | 3 | restarts allowed within the window |
| `restart_window_s` | 600 | the window |
| `runtime` | unset | `"mlx"`, `"llama.cpp"`, `"ollama"`, `"vllm"`, `"external"` or `"auto"`: build the command from a runtime port. Not together with `command` |
| `model` | `""` | what the runtime loads: a Hugging Face repo id or local path (mlx, vllm), the path of a local GGUF file (llama.cpp, never downloaded), or unused (ollama names it per request). Required for `auto` and for every port that takes it on its command line |
| `model_format` | `"auto"` | `mlx`, `gguf`, `hf`, `ollama` or `auto`: ports that cannot run that format are incompatible |
| `model_thinks` | `true` | does the model think by default? A port that cannot turn thinking off is refused for a thinking model, at load. Unknown models are assumed to think |
| `host` | `"127.0.0.1"` | only that literal value is accepted; anything else is refused at load |
| `[local_model.runtimes."<port>"]` | none | per-port `executable` (replaces the program name, e.g. an absolute path) and `extra_args` (appended; `--host`, `--port`, `--uds`, `--bind`, `--listen` and `-H` are refused). The port name is quoted for `llama.cpp` |

Without `runtime` nothing changes: a raw `command` behaves exactly as before and the new keys are refused.
`command` and `runtime` together are refused. With `runtime` set, `command` reads as a marker
(`hera-runtime:<port>`) that is never run: the provider registry attaches the host when it is non-empty.

The child gets only `PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR` and `SYSTEMROOT` (when set), plus
`HERA_MODELHOST_PORT` and `HERA_MODELHOST_CONTEXT`. No API key and nothing else from the parent environment.
If the real worker needs another variable (for example a model cache directory) that is a setting to add in S5.

## The context cap

Peak memory of the 9B model is `8.0 GB + 81 KB x context tokens` (decimal units: 1 GB = 1e9 bytes, 1 KB = 1e3
bytes). With the effective limit `min(host limit, free memory - reserve)` (just the host limit when free memory
is unknown):

    cap = floor((effective limit - overhead) x 1e9 / (kv x 1e3)), at most max_context_tokens;
    0 if that is below min_context_tokens  (no room: nothing is started)

| Limit | Cap |
|---|---|
| 8.5 GB | 6172 |
| 9.0 GB | 12345 (12000 with the default `max_context_tokens`) |
| 9.5 GB | 18518 |
| 10.5 GB | 30864 |

Free memory: Linux reads `MemAvailable` from `/proc/meminfo`; macOS sums free, inactive and speculative
pages from `vm_stat` (page size from its header line); anything else, or any failure, is "unknown".

## Runtime ports

`src/hera/runtimes.py` is a registry of frozen `RuntimePort` records, one per runtime: how to detect it
(the existing capability probe, not a second one), the OS and backends it needs, the launch argv template
(`{model} {host} {port} {context}`), the readiness path, the OpenAI base path, how thinking is turned off,
how a memory limit is enforced (or that it cannot be), whether it binds 127.0.0.1 by default and what forces it,
quirks, the sources and the date they were read, and a list of `unverified` fields. `hera host runtimes`
prints them for the machine it runs on; `python -c "from hera import runtimes; print(runtimes.describe(runtimes.MLX))"`
prints one record.

**Honest status: every flag below was read from the runtime's own documentation or source on 2026-11-18, and
no port has been run against its real runtime.** The first real runs are the owner's Mac (MLX) and the owner's
PC under WSL2 (llama.cpp, or vLLM). Treat a flag as a claim until `hera host check` passes on the machine.
docs.vllm.ai was not reachable from the build environment, so the vLLM facts come from its GitHub source and docs.

| Port | Platforms | Launch (HERA fills the placeholders) | Thinking off | Memory limit | Read from (2026-11-18) | Unverified |
|---|---|---|---|---|---|---|
| `mlx` | macOS, Apple silicon, Metal | `mlx_lm.server --model {model} --host 127.0.0.1 --port {port}` | request `chat_template_kwargs {"enable_thinking": false}` and launch `--chat-template-args '{"enable_thinking": false}'` | not enforceable (no flag; the server sets MLX's wired limit itself) | github.com/ml-explore/mlx-lm `mlx_lm/server.py`, `mlx_lm/SERVER.md` (mlx-lm 0.32.2 current) | Linux builds of mlx exist, not covered; non-MLX models |
| `llama.cpp` | macOS, Linux (Metal, CUDA, HIP, Vulkan, CPU builds) | `llama-server -m {model} --host 127.0.0.1 --port {port} --ctx-size {context} --parallel 1 --jinja` | request `chat_template_kwargs {"enable_thinking": false}` (a `--reasoning off` flag exists in the current README and is not used: an older build would refuse to start) | not enforceable (`--fit` and `--ctx-size` bound it; HERA passes the cap) | github.com/ggml-org/llama.cpp `tools/server/README.md`, `docs/build.md` (master) | which GPU backend the installed build has; flags are from master, the installed build may differ |
| `ollama` | macOS, Linux | `ollama serve` with env `OLLAMA_HOST=127.0.0.1:{port}`, `OLLAMA_CONTEXT_LENGTH={context}`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1` | documented switch is request `reasoning_effort: "none"`, which HERA's provider does not send: **refused for models that think** (`model_thinks = false` allows it) | not enforceable | github.com/ollama/ollama `docs/faq.mdx`, `context-length.mdx`, `api/openai-compatibility.mdx`, `capabilities/thinking.mdx`, `gpu.mdx` | a root health endpoint (`/v1/models` is used); that a second `ollama serve` on another port is a supported setup |
| `vllm` | Linux incl. WSL2, CUDA or ROCm | `vllm serve {model} --host 127.0.0.1 --port {port} --max-model-len {context} --gpu-memory-utilization {fraction}` | request `chat_template_kwargs {"enable_thinking": false}` and launch `--default-chat-template-kwargs '{"enable_thinking": false}'` | flag `--gpu-memory-utilization`, the memory limit divided by the GPU's total memory, capped at 0.95; refused if the GPU is unknown | github.com/vllm-project/vllm `vllm/entrypoints/common/cli_args.py`, `vllm/config/{cache,model}.py`, `docs/features/{reasoning_outputs,tool_calling}.md`, `docs/getting_started/installation` (vllm 0.34.0 current) | whether the `--host` default (None) binds every interface (HERA always passes `--host` and verifies the listener); start-up time; Intel and Apple backends |
| `external` | any | none: HERA never starts it | request `chat_template_kwargs` (whether the server honours it depends on the server) | not enforceable | github.com/ollama/ollama `docs/api/openai-compatibility.mdx` (the shape only) | thinking and binding depend on the server behind the port |

Readiness: `mlx`, `llama.cpp` and `vllm` are polled on `/health` (llama-server answers 503 while loading while
`/v1/models` can already answer); `ollama` and `external` on `/v1/models`. The OpenAI base path is `/v1` for all.
Native Windows is refused for every port (below). Where a port has a context flag or variable (`llama.cpp`,
`vllm`, `ollama`) HERA passes the context cap; `mlx_lm.server` has none, so its cap is enforced on the request side only.
The context cap formula (`fixed_overhead_gb`, `kv_kb_per_token`) is still the 9B MLX baseline; **retune it per
machine** (a 12 GB NVIDIA card is not the Mac).

### How a port is chosen

- `runtime = "mlx"` (or any port) is used as written. Explicit configuration always wins over auto-selection.
  It is refused at load only for what is certain: a bad key, a non-loopback host, a missing model, a port
  that cannot turn thinking off for a model that thinks. A hardware mismatch the probe could see is not
  checked for an explicit port (the probe cannot see everything); `hera host runtimes` shows it.
- `runtime = "auto"` runs the capability probe at the first start and takes the best *installed, compatible* port,
  by the machine's best accelerator: metal: mlx, llama.cpp, ollama; cuda or rocm: llama.cpp, vllm, ollama;
  vulkan or cpu: llama.cpp, ollama. That order is a judgement (the simplest runtime that fits a single-user
  quantised model first), not a measurement; edit `PREFERENCE` with evidence. `external` is never auto-picked.
  With nothing usable, `auto` refuses and names every reason ("vLLM needs CUDA or ROCm; this machine has metal only").
  An unknown probe result counts against a port (default-deny).
- `select_ports(record, model)` is pure and deterministic: same record, same ranking.

### Thinking off

HERA requires thinking off on every call. A port counts as able to turn it off when its switch is applied by the
supervisor at launch (a flag or variable) or is a request field HERA's local provider really sends
(`runtimes.PROVIDER_SENDS`, proven against the request the fake server receives). Otherwise it is **refused for a
model that thinks by default**, never run with thinking silently on. Today that is Ollama: its documented switch
is `reasoning_effort`, and sending it needs a change in `providers/openai_compat.py` that was out of scope here.
`hera host check` proves the result per machine: it fails if any reply carries reasoning.

### Ollama

Ollama is usually a daemon (the desktop app, systemd) that manages its own models on port 11434. Two ways, decided:

1. `runtime = "ollama"`: HERA starts its **own dedicated** `ollama serve` as the one child on HERA's port, with the
   host, context length and slot count in its environment. It is a normal child: lease, evict (the whole process
   group), restart budget, listener check. The model must already be pulled; HERA never pulls. The child's
   environment is scrubbed, so `OLLAMA_MODELS` and GPU variables are not passed.
2. `runtime = "external"` with `port = 11434`: an Ollama (or LM Studio, or any OpenAI-compatible server) the owner
   already runs. HERA does not start, stop, evict or restart it and cannot tell what process listens there: the
   owner vouches for it. Repository text sent to it skips the privacy gate like any local destination, so only
   point it at software you trust. A lease only confirms that the endpoint answers; eviction before a sandbox job
   is a no-op, so its memory is **not** freed for the job.

If the dedicated Ollama is configured on a port that an Ollama daemon already holds, the start is refused with a hint
to use `external`.

### The port race

Before: HERA checked that nothing listened on the port, spawned the child, and polled health; a process that bound
the port between the check and the child's bind could answer the health probe, and HERA would have sent it prompts.
Now, after the child is healthy and before anything is sent (`ModelHost._verify_listener`, `listener_owner`):

- the port is chosen only from configuration (`port`, default 8091), never at random or by the child;
- on Linux the listener sockets on the port are read from `/proc/net/tcp` and `tcp6` and matched to the socket
  inodes held by the child's process group; on macOS `lsof` lists them and each pid's process group is compared;
- every listener must belong to the child's group and be bound to 127.0.0.1 or `::1`. A listener that is not
  provably the child's (a stranger, or a socket HERA cannot read) or is bound to another address kills the child and
  refuses with a clear message (`port_taken` event); only `GET` probes ever reached the other process;
- when the platform cannot tell (no `/proc`, no `lsof`), a runtime port refuses (default-deny); a raw `command`
  goes on as before and logs `owner_unverified`;
- a child that exits during startup while the port is held says so.

What remains: the check is a point in time. A process that takes the port after the child died, within one
lease, is not noticed until the next health check; a server that deliberately leaves its process group
(`setsid`) is refused as foreign; the macOS path is untested here (no Mac); and a child that daemonises and
double-forks out of its group cannot be verified. The orphan after a SIGKILL of HERA is unchanged (next start is
refused as `port_in_use`).

### Native Windows and the OS calls

Everything that differs by platform in `modelhost.py` is a small private function (`_spawn_kwargs`, `_killpg`,
`_platform_name`, `_read_proc_meminfo`, `_run_vm_stat`, `listener_owner`), so a later port swaps those and
nothing else. Importing the module is safe on native Windows (a test removes `os.uname`, `os.killpg` and
`signal.SIGKILL` and imports it). `hera host start`, `check` and a lease there are refused with "run HERA under
WSL2". macOS and Linux behaviour is unchanged.

### `hera host runtimes` and `hera host check`

`hera host runtimes [--json]` lists each port as `available`, `not installed` or `incompatible` with the reason,
and which one `auto` would pick. It runs the capability probe and starts nothing; it works without a `hera.toml`.

`hera host check [--json]` runs against the live local endpoint the supervisor starts (or the configured external
one), through the local provider and its loopback destination only: the model list (the host's own GET to
127.0.0.1); a plain chat completion; a tool call and the result sent back in the format the agent uses
(assistant `tool_calls`, then a `tool` message); `max_tokens` honoured; and thinking really off (no `reasoning`,
`reasoning_content`, `thinking` or `reasoning_details` field and no `<think>` block in any reply of the run).
It prints PASS or FAIL per item, never reply text. Exit 0 all pass, 1 any fail, 2 configuration (no local provider
points at the host, not initialised), 3 the host could not start. It needs `hera init`, a `[local_model]` and a
provider of tier `local` at `http://127.0.0.1:<port>/v1/chat/completions` (see `config/hera.example.toml`).

### First real runs: what to do on each machine

Nothing below has been run by the author. Run exactly these two commands on each machine and paste back their
full output (they print no prompts or replies) plus, if `check` fails, the last 30 lines of
`<HERA_HOME>/logs/modelhost.log` (server output; read it before pasting).

- **Mac, MLX.** Install `mlx-lm` in the Python HERA uses and make `mlx_lm.server` available on `PATH`. In
  `hera.toml`: `[local_model]` with `runtime = "mlx"`, `model = "<the MLX repo id or path>"`, `model_format = "mlx"`
  and a local provider as in the example. Then:
  `hera host runtimes` then `hera host check`.
- **PC, WSL2.** Inside WSL2 (Ubuntu) with the NVIDIA driver visible (`nvidia-smi` works there). Either
  llama.cpp: `runtime = "llama.cpp"`, `model = "/home/<you>/models/<file>.gguf"`, `model_format = "gguf"`, a
  `llama-server` build with CUDA on `PATH` (or `[local_model.runtimes."llama.cpp"] executable = "..."`); or
  vLLM: `runtime = "vllm"`, `model = "<Hugging Face repo id or path>"`, `model_format = "hf"`,
  `[local_model.runtimes.vllm] extra_args = ["--enable-auto-tool-choice", "--tool-call-parser", "<parser for the model>"]`
  and a larger `startup_timeout_s`. Retune `fixed_overhead_gb` and `kv_kb_per_token` for the card. Then:
  `hera host runtimes` then `hera host check`.

A failed item is a finding, not a bug in the machine: it says which flag or assumption in `runtimes.py` was wrong.

## Files

- `<home>/logs/modelhost.log`: what the child prints (stdout and stderr). HERA writes nothing else there.
- `<home>/logs/modelhost.jsonl`: one JSON line per supervisor event: `{"time", "event", "pid", "detail"}`.
  Events: `runtime`, `start`, `ready`, `evict` (with the reason: `idle`, `before sandbox job`, `run ended`, ...),
  `crash`, `hang`, `restart`, `failed`, `no_room`, `port_in_use`, `port_taken`, `owner_unverified`,
  `runtime_refused`, `platform_refused`, `external_down`, `start_failed`, `reset`, `evict_skipped`, `evict_failed`. Details are small facts (ports, exit codes, reasons). **No request or response content
  ever goes in either log**, and a test checks it.
- `<home>/logs/modelhost.failed`: exists while the host is `failed`.

## The CLI

`hera host status` prints the state, pid, port, context cap, free memory, restarts in the window, whether
something is already listening on the port, and the last error (and the runtime, when one is configured). `start` loads the model once, prints the
URL and the context cap, and evicts it again. `stop` evicts. `reset` clears `failed`. Exit status 2 when no
command is configured, 3 when the host cannot start.

The supervisor lives inside one process and does not adopt anything, so there is no state to share between
commands: `start` is a load check, `stop` only affects a host loaded by the same process, and `hera run`
loads the model by itself when a local provider needs it.

## Known limits

- **The model server is not sandboxed in this step.** It has network access and sees the repository text sent
  to it, so it must be trusted software. Sandboxing it with loopback-only networking is future work:
  Seatbelt can allow a local bind, but bwrap's network namespace would cut the coordinator off from it.
- The port race is narrowed, not abolished: see "The port race" for what is checked and what remains.
- The memory limit is **not enforced** on the child by the supervisor. It only decides the context cap, the
  `HERA_MODELHOST_CONTEXT` value and (vLLM only) the `--gpu-memory-utilization` fraction. For every other port the
  runtime cannot enforce it, so the supervisor's own cap is the only guard.
- An `external` endpoint is trusted by the owner's word; HERA cannot verify what listens there.
- **No Mac measurement was made.** The numbers are the baseline's; the fake server uses no memory.
- If the coordinator is killed hard (SIGKILL), the child is orphaned and keeps the port. The next start is
  refused as `port_in_use` and the child has to be stopped by hand. A normal exit, an exception or Ctrl-C
  evicts it (a `finally` block and an `atexit` hook).
- The prompt is estimated (request bytes / 3), not tokenised; a prompt of unusually dense text could
  still exceed the cap. The estimate plus `max_tokens` is what is compared with the cap.
- The health check proves the process answers `GET /v1/models`, not that it can generate.
- A model server built on Python's `http.server` does a reverse lookup of 127.0.0.1 (`socket.getfqdn`)
  after binding and before listening. On GitHub's macOS runners that lookup was measured at about 35 s,
  so the port refuses connections for that long (the fake server skips the lookup for this reason). On a
  normal Mac it is usually instant; if `hera host start` times out, check that lookup and raise
  `startup_timeout_s`.
