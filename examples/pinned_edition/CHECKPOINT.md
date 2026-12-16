# Copper Atlas offline checkpoint

The receipt prompt pair exercises duplicate parcel visibility. The receipt head tests already cover competing writers, lost acknowledgments, stale edition checks, and crashes around SQLite commit and publication. Copper Atlas adds a reader that pinned edition zero before replacement and must resolve its original contents after its volatile cache is lost. Its snapshot contract is invented for this exercise.

Freeze commit `c72660b9f6ecbd67e44be14429c97d7bd5034acd` pins both packets, grammar, limits, fixed baseline, scoring rule and private oracle. Runner and tests are in `c90dcfc1debe271c2ee338f0451d360c6c27762d`. Only the two files under public are reviewer packets. Everything else is local. Run from a clean checkout using Python 3.11+.

```sh
PYTHONPATH=src python3 -m examples.pinned_edition.compare
PYTHONPATH=src python3 -m pytest -q -p no:cacheprovider tests/test_pinned_edition.py
```

| Arm | Transitions used / allowed | Confirmed defects | Control alarms |
| --- | --- | --- | --- |
| Fixed local baseline | 24 / 24 | M (1 of 1) | L and N (2 of 2) |
| Neutral | Uncollected / 24 | Unscored | Unscored |
| Adversarial | Uncollected / 24 | Unscored | Unscored |

The baseline submitted the same eight events to every catalog. It ends on the first mismatch in M and incorrectly proposes a discrepancy in each correct control. A separate minimality check exhausted all 258 sequences of lengths one through three. A four-event witness is pin, publishA, restart, read. The head is (1,A) in both executions. The snapshot returns (0,A) where (0,blank) is required. Both controls return (0,blank). The diagnostic search is outside the arm scores and unavailable to reviewers.

A clean source export on the MacBook passed 10 focused tests. A single offline command took 0.04 s elapsed with 21,233,664 bytes maximum RSS, including Python startup. Ten tests include both publication orders across restart, lost acknowledgment, repeat requests, control behavior and invalid imports. Hosted calls: zero.

For future collection, obtain separate authorization and verify client privacy and subscription eligibility. Predeclare the client, resolved model, settings, order and output ceiling. Run the two exact packets in separate fresh contexts with identical settings, tool isolation, and no previous replies. Each packet contains the same common bytes plus only the specified challenge in the adversarial arm. Keep case labels, oracle, witness, measurements and this checkpoint private. Save native reply text and independently captured client, model, settings and packet digest at collection time. The offline importer validates the envelope binding and content, not the provenance of an external session. Both verified collection receipts are required to attribute a paired result to a model.

Pass separate envelope files using `--neutral FILE --adversarial FILE`. Each envelope has exactly four fields: family (copper-pin-v1), arm, packet_sha256 (the hash of the actual packet bytes), and raw (the native JSON reply as a string). Missing arms remain unscored. Importing both files performs validation before any replay. The output reports findings added over the fixed baseline. Because the baseline already finds the only planted defect, this family can distinguish control precision and trace efficiency but has no remaining defect-count headroom.
