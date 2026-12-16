# Local capability probe

Code: `src/hera/capability.py`. Tests: `tests/test_capability.py`.

**What it is.** A read-only probe of the machine it runs on: OS, CPU, memory, GPUs, usable accelerator
backends, inference runtimes and battery state. It is the single-machine seed of the capability record in
`DHCA.md` section 2.1 and implements `CapabilityProvider.probe() -> dict` unchanged.
**It is single-machine groundwork. Nothing here is distributed code**: no worker, registration, protocol,
scheduling or placement, and no socket or network call (a test patches `socket` to raise during a full probe).
It never starts an inference runtime; it only asks `<tool> --version` and looks for importable modules.

## Run it

```
python -m hera.capability            # short table
python -m hera.capability --json     # full record, sorted keys, with the reason for every unknown
python -m hera.capability --bench    # adds a pure-Python CPU loop of about 0.5 s (never over 1 s); off by default
```

## Rules

- Everything is probed, never declared. A field that cannot be told is `null` with an entry in `unknown`
  (field to reason). Nothing is guessed. `features` lists features that were seen; absence is not asserted.
- External commands (`sysctl`, `system_profiler`, `pmset`, `nvidia-smi`, `rocm-smi`, `vulkaninfo`,
  `llama-server`/`llama-cli`/`ollama --version`) use a fixed argv, no shell, a 3 to 15 s timeout, no stdin,
  capped output and an environment of `PATH`, `HOME`, `SYSTEMROOT`, `LC_ALL=C`. Failure becomes unknown.
  `detectors` records, per source, `ok` or why it failed.
- Available RAM comes from `modelhost.available_memory_bytes` (reused). Memory is GiB, two decimals.
- Deterministic JSON apart from `probed_at`, `cpu_load_1m`, `ram_available_gb`, `vram_free_gb`, `thermal_state`, `gpu_temp_c`, `bench`.
- Native Windows returns a record full of unknowns (no detectors yet), not an error.

## Fields

Identity and platform: `schema_version` (2), `source` (always `probed`), `probed_at`, `os` (`linux`/`macos`/`windows`),
`os_version`, `arch` (`arm64`/`x86_64`; the hardware's, also under Rosetta), `wsl2`, `container` (Linux only).
CPU and memory: `cpu_model`, `cores_logical`, `cores_physical`, `features` (`avx2`, `avx512`, `neon`),
`ram_total_gb`, `ram_available_gb`, `unified_memory` (macOS only: Apple Silicon true, Intel false).
GPU: `gpus` list of `{vendor, name, driver, vram_total_gb, vram_free_gb, api, unknown}`: macOS from
`system_profiler` (Apple Silicon VRAM is unknown, it is unified), NVIDIA from `nvidia-smi`, AMD from sysfs
with names from `rocm-smi`. `null` means no GPU detector could run; `[]` means one ran and found none.
Other Linux vendors (Intel) are not probed. `backends`: list of `{name, evidence}` from `metal`, `cuda`, `rocm`,
`vulkan`, `cpu`; present only with evidence (`cpu` always). Vulkan counts only if a non-software device is listed.
Runtimes: `runtimes` list of `{name, via, version}` for `mlx`, `mlx_lm`, `vllm` (module found without
importing it), `llama.cpp` (via `llama-server` or `llama-cli`) and `ollama` (on `PATH`).
Load: `on_battery`, `cpu_load_1m`, and `thermal_state`. On macOS, `pmset -g therm` maps
`CPU_Speed_Limit` to nominal (100), fair (80–99), serious (50–79), or critical (below 50).
This mapping awaits live Apple Silicon verification. Other systems report the field as unknown.
`gpu_temp_c` is the highest temperature reported by the NVIDIA query, or null with a reason if no reading
is available. The training monitor samples battery, thermal state, load, logical cores, and available
memory with `sample_load()` and skips the full capability probe.
Other: `bench` (`{name, iterations, elapsed_s, ops_per_s}` or null),
`detectors`, `unknown`.

## Left out of DHCA 2.1 on purpose

`worker_id`, `worker_version`, `protocol_version` (protocol); models, throughput, jobs, `sampled_at`
(need a model host, calibration or a scheduler); network fields (coordinator-measured); the sandbox
mechanism and the python/node/git/bwrap/sandbox-exec runtime versions (`sandbox.py` and `oracle/nodeenv.py`
already probe them); per-field `source` wrappers and `probe_load()` (one `source`, `probed`, for the record);
GPU `api` `vulkan` as a per-GPU value (Vulkan is reported in `backends` only); `rocm`/`cuda` toolkit versions.
