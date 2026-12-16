# Elm v2 replay admissibility

The v1 reply envelope could spend only 32 of the reviewer-only arm's 64 machine transitions. V2 allows two distinct traces of up to 16 events per case. Each event charges one candidate transition and one reference transition. The combined arm takes a prefix of whole proposals within its 32-transition review allocation. A later trace cannot displace an earlier one. Both prompt variants use the same envelope.

From a clean checkout with the existing pytest environment:

```sh
export PYTHONPATH=src
python3 -m pytest -q -p no:cacheprovider tests/test_tagged_ack_fair.py && python3 -m examples.tagged_ack_fair.compare
```

| Arm | Search transitions | Replay transitions | Total on the synthetic control |
| --- | ---: | ---: | ---: |
| Search only | 64 | 0 | 64 |
| Replay only | 0 | 64 | 64 |
| Combined | 32 | 32 | 64 |

The six tests passed from a clean source export. They count calls to the transition function, test a one-transition remainder, reject malformed and repeated proposals before scoring, and distinguish missing collection, abstention, and a replayed restart fault. The capacity test deliberately spends the allowance on the correct control. These synthetic traces measure capacity. Search still finds both planted faults using 142 of 192 transitions and abstains on the control.

The freeze is `1917637f96dba46ebf4a136132e3686feededdfc`. The tests are in `2c7c96fcd63d81160ad861cdcdbd41db59766b3b`. Export only the chosen file under public/ to a future eligible reviewer. All other files are local. The importer accepts the existing family, arm, packet_sha256 and raw JSON envelope using family elm-ack-v2. The offline command reports both prompts as uncollected. Client privacy, subscription eligibility, resolved model consistency, and matched collection remain unverified. Future collection needs separate authorization. A trial on this fixture can measure recall under the combined split and control claims, with full-search discovery already at saturation.
