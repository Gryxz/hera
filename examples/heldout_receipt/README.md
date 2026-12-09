# Lost acknowledgement holdout

Astra proposed one hypothesis without concrete inputs: a checkpoint-only oracle can mistake durable acceptance for worker confirmation after a lost reply. Sol independently froze the accepted and stale identities, event order and observable contract in frozen.json before execution. Its workspace exhausted credits at that point. The coordinating agent completed the harness and ran it locally.

The test drives the real HERA scheduler's SQLite result acceptance, discards the first response, closes the connection, opens the database again, and retries both identities. Two synthetic response policies use the same storage path. Each preserved one accepted result and declined the stale identity. Only the identity-bound responder returned the original digest and acceptance timestamp to the retrying worker. The mutant emitted a receipt only on a new database insertion. A count-only oracle passed both. This verifies a blind spot in that oracle, not a defect demonstrated in the production worker transport.

HERA's accept_result boolean explicitly means newly accepted. The dispatcher collects worker results, then issues best-effort release; a worker can self-fence if release is lost. The experiment adds a synthetic receipt contract and does not model release as proof of delivery. The database was real and temporary; no worker or live benchmark was started.

Run from this checkout with the development environment's pytest: `PYTHONPATH=src python -m pytest -q -p no:cacheprovider tests/test_heldout_receipt.py`. Both holdout arms passed their expected observations. The combined focused suite, including scheduler and parser checks, passed 128 tests.
