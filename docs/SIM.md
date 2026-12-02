# Scheduler simulator (SIM)

**Every number on this page is SIMULATED** from invented scenarios by `src/hera/dhca/sim.py`. None is
measured on real hardware. The scenarios, speeds, priors and policy constants are invented or unmeasured.
`tests/test_dhca_sim.py` regenerates every table below and fails if a table here no longer matches the code.

Reproduce: `python -m hera.dhca.sim --scenario all`, and `python -m hera.dhca.sim --scenario flaky_worker --seeds 20`.
`--trace POLICY` prints the event log of one run. The same seed and scenario give a byte-identical trace,
also across processes and Python hash seeds.

## What is simulated

Three policies, all built on the pure functions in `src/hera/dhca/policies.py`. The real scheduler (W4.2,
W4.2c) imports the same functions, so the simulator and the scheduler cannot drift apart.

| Policy | Rule | Source |
|---|---|---|
| `tuple_rank` | One global FIFO queue. Each job goes to the first idle worker in its ranked list. The rank is an integer tuple: backend rank, then free-memory headroom in 1 GiB buckets, then benchmark in 10% bands, then `worker_id`. | DHCA §3 |
| `ec_rank` | Batch plan at t = 0: largest job first, each to `argmin E[C_ij]`, with `E = (T + (1-r)D)/r` in integer ms and `r` from a Beta posterior (per-mille). Lost jobs are re-ranked using the recorded backlog. | ARCH §5.1, §5.2, §5.4 |
| `late_backup` | `ec_rank`, plus at most one LATE backup per task on an idle worker when `TTE = (1-prog)/rate > E[C_j] + margin`. Checked only at coordinator ticks. | ARCH §5.6 |

Ties are always broken by `worker_id` (and by `job_id` when ordering jobs).

Model, all integer arithmetic:
- 8 jobs with 30–120 s of reference work, 20 MB of transfer each and 8 GiB minimum memory. All arrive at t = 0.
- Lease detection D = 30 s, verify 2 s, tick 5 s, margin 5 s, minimum elapsed time before a backup 10 s.
  Every worker starts with the prior Beta(8,1).
- Speed 0 means the worker is asleep. A silence of D or longer loses the attempt and makes the worker
  unreachable until it wakes. A shorter nap only stalls the attempt.
- Flaky crashes are drawn from SHA-256 of (seed, job, worker, attempt number). The draw is the same for every policy.

## Results (SIMULATED)

### control (sanity check)
Two equal workers. The three policies give the same result, as they should.
```
scenario control (SIMULATED, seed 1): two equal workers, nothing goes wrong
policy        makespan_ms   mean_ms  lost  backups
tuple_rank         272820    193762     0        0
ec_rank            272820    193762     0        0
late_backup        272820    193762     0        0
```

### speed gap
**Headline (SIMULATED): `ec_rank` finishes in 124.0 s and `tuple_rank` in 302.2 s, so `ec_rank` is 59% shorter.**
At t = 0, `tuple_rank` sends the third job (90 s of reference work) to the 0.3x machine because the two
faster workers are busy. "Busy, so take the next worker in the frozen list" is the rule as written.
`ec_rank` waits for the fast machine instead. No task straggles, so LATE adds nothing.
```
scenario speed_gap (SIMULATED, seed 1): desk is 3x the reference machine, lap 1x, old (cpu) 0.3x; no failures
policy        makespan_ms   mean_ms  lost  backups
tuple_rank         302205    112792     0        0
ec_rank            124040     95292     0        0
late_backup        124040     95292     0        0
```

### flaky worker
**Headline (SIMULATED): over 20 seeds, `ec_rank` averages 254.8 s and `tuple_rank` 243.4 s, so `ec_rank` is 4.7% longer.**
`ec_rank` wins on seed 1 (208.5 s against 216.1 s) but loses on average.
- With Beta(8,1) the reliability estimate falls slowly: two crashes take it to 727 per-mille. The static plan
  keeps work queued on the flaky 2x machine.
- `tuple_rank` is work-conserving. The reliable machine pulls the next job as soon as it is idle.
```
scenario flaky_worker (SIMULATED, seed 1): desk is 2x but crashes 35% of attempts; lap is 1x and reliable
policy        makespan_ms   mean_ms  lost  backups
tuple_rank         216080    143514     1        0
ec_rank            208500    145420     1        0
late_backup        208500    145420     1        0
```
```
scenario flaky_worker (SIMULATED, seeds 1..20): makespan_ms over seeds
policy            mean       min       max  lost
tuple_rank      243350    185060    307100    40
ec_rank         254794    208500    338120    45
late_backup     255511    208500    343020    45
```

### straggler
**Headline (SIMULATED): `late_backup` is 4.3% shorter than `ec_rank` (359.4 s against 375.7 s), but 14% longer than `tuple_rank` (315.1 s).**
- `ec_rank` trusts the 3x benchmark and queues most work on the machine that slows to 0.4x.
- LATE averages progress over the whole run time, so it misses the slowdown of the job that was already
  running. It backs up two later jobs only.
```
scenario straggler (SIMULATED, seed 1): desk benchmarks 3x but runs at 0.4x from 20 s to 300 s (thermal or swap); lap is 1x
policy        makespan_ms   mean_ms  lost  backups
tuple_rank         315105    237355     0        0
ec_rank            375720    267143     0        0
late_backup        359445    254396     0        2
```

### sleeping laptop
**Headline (SIMULATED): `ec_rank` gives a 15% lower mean completion (249.8 s against 295.0 s) but a 3.3% longer makespan (428.6 s against 415.0 s).**
- The 10 s nap is shorter than D, so the lease survives and the attempt only stalls.
- The long sleep loses one attempt in every policy.
- At the unreachable event, `ec_rank` re-plans the queued jobs onto the desktop at once. When the laptop
  wakes at 400 s, nothing moves back to it.
- `tuple_rank` hands the laptop the last job when it wakes.
- The desktop is never idle, so LATE never fires.
```
scenario sleeping_laptop (SIMULATED, seed 1): lap (2.5x, most memory) naps 10 s at 10 s (lease survives), then sleeps from 45 s to 400 s; desk is 1.2x
policy        makespan_ms   mean_ms  lost  backups
tuple_rank         415020    294970     1        0
ec_rank            428640    249797     1        0
late_backup        428640    249797     1        0
```

## Reading (SIMULATED evidence only)

- **Speed differences:** `ec_rank` matters most when the machines differ in speed. `tuple_rank` ranks free
  memory above benchmark, and "busy, so take the next worker" can send big jobs to a slow machine.
- **Failures and wrong benchmarks:** a static plan that never takes work back from a busy worker loses to
  plain work-conserving dispatch. A scheduler built on `ec_rank` should re-rank when a worker becomes idle.
  That is a design question for W4.2, not settled here.
- **LATE backup (W4.11):** no clear gain. It helped in one scenario (straggler, −4.3% against `ec_rank`) and
  stayed behind `tuple_rank` there. This supports keeping W4.11 deferred.

## Deviations and limits

- **Backup cap:** `max_backups` allows at least one backup, even though 25% of a 2- or 3-worker pool rounds
  down to zero.
- **Failures:** only availability failures (crash or sleep, lease expiry) are modelled. A returned result is
  always accepted, so there is no correctness rejection and no spot check (§5.5).
- **Arrivals and capacity:** all jobs arrive at once, and `max_concurrent` is 1.
- **Hard filter:** only backend and memory headroom (15%) are modelled.
- **Backlog:** the recorded backlog Q_i uses planned times (benchmark), never live load.
- **Placeholder constants:** the backend rank table, priors, D, margin and tick are placeholders. Different
  values change the numbers above.

## DACP training rounds (SIMULATED)

`python -m hera.dacp.sim --scenario NAME` (also `python -m hera.dhca.sim --scenario NAME` for a name that starts
with `dacp-`) runs 30 rounds of the toy objective of `dacp/trainer/fake_backend.py` through the real DACP code:
seeds, the round state machine, screening, the probe, the spot check, clipping and aggregation, the round gate and
the final gate. **Every number is SIMULATED**, from invented workers on an invented loss; nothing is measured, no
network, store, sandbox or clock is involved, and the result is byte-identical on every platform.
Three workers, three slots, 1000 simulated ms per round, probe loss in millionths (start 321,816):

| Scenario | What happens (SIMULATED) |
|---|---|
| `dacp-honest` | one round rolled back (round 2), final loss 0, final gate `promote` |
| `dacp-corrupt` | sign-flipped x10 worker rejected by the probe in rounds 1, 2, 3, 5, 6, final loss 2, `promote` |
| `dacp-mixed` | nan caught by `finite`, replays by `receipt`, label flips by `probe` or `canary`; final loss 0 |
| `dacp-lazy` | a zero delta passes the probe, so only the spot check (every slot, every round) rejects it: `spot` in all 30 |
| `dacp-churn` | a sleeping or vanishing worker reopens or drops its slot; no round abandoned |
| `dacp-calibration` | as corrupt with `enforce = false`: rejections are logged as `would`, the clipped poison cancels the honest updates, the loss stays at 321,816 |

Limits: the spot check of scenarios other than `dacp-lazy` is left out by default (the keyed draw is a test flag);
every honest worker computes the same delta because the toy ignores the examples; the restart rule (zero momentum
after a rolled-back round) is needed: without it 29 of 30 honest rounds roll back.
