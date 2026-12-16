# Document handoff dry run

The invented coordinator can retry a journaled acknowledgment after losing it during restart. The faulty candidate republishes an older document when the new worker has already committed a replacement. The correct control preserves the newer edition.

The freeze is `5a71ef67a1d4d515847a9cda2c32fe6002e5167a`. The synthetic reply and six regression tests are in `b9d87320ea23ce8d1f569e3d2b910aea84ff384a`. Run from a clean checkout with the installed pytest environment.

```sh
export PYTHONPATH=src
python3 -m pytest -q -p no:cacheprovider tests/test_document_handoff.py
python3 -m examples.document_handoff.compare --adversarial examples/document_handoff/local/synthetic.json
```

| Arm | Control used / allowed | Candidate used / allowed | Verified cases | Added cases |
| --- | ---: | ---: | ---: | ---: |
| Full search | 64 / 64 | 64 / 64 | 0 | 0 |
| Synthetic replay only | 0 / 64 | 14 / 64 | 1 | 1 |
| Combined with synthetic replay | 32 / 64 | 46 / 64 | 1 | 1 |

The seven-event witness is stage, commit, restart, handoff, stage, commit, retry. At retry the faulty candidate changes the head from edition 2 to edition 1. The reference and control keep edition 2. Acknowledging edition 1 before restart or retrying before the replacement commit avoids the mismatch in this fixture. The synthetic reply abstains on the control. The scorecard took 0.03 s elapsed with 23,232,512 bytes maximum RSS, including Python startup. Both real reviewer variants remain uncollected. The dry run establishes that a reply can add verified evidence under the frozen budget and supplies no estimate of model performance.

For either variant, export an envelope with `python3 -m examples.document_handoff.compare --export claude neutral` or substitute `codex` and/or `adversarial`. A clean export verified byte equality across the two provider labels within each variant. The decoded envelope has exactly one key, prompt, whose bytes equal the allowlisted public file. No local fixture, witness, oracle, path, or dependency is attached. Neutral envelope SHA-256 is `658ba9e9731af7afbe4b84e9e463f6be6728512466a28024683147e4472b168c`. Adversarial envelope SHA-256 is `fb93d41da49fa622930f5c35771880c63c6bc5207e4b5d08cedbd0c339a6a1c7`. These hashes attest to the local prompt envelopes. Actual provider request construction and transport, subscription credentials, disabled tools, and settings isolation await separate verification and authorization before collection.
