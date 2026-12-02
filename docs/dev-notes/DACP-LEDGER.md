# DACP ledger

| Ticket | Status | Commit | Notes |
|---|---|---|---|
| T01 | done | (see git log) | boundary tests pass vacuously for third-party/pure rules, as the ticket says |
| T02 | done | (see git log) | record codec; protocol.py gained aliases only; tests: 11 in test_dacp_records.py |
| T03 | done | (see git log) | nine records. Ticket types `n_candidates` as SMALL while design 4.2 says 1..9: followed the ticket. Records use `kw_only=True` dataclasses because optional fields sit mid-list. |
| T04 | done | (see git log) | HDT1 codec; reference vector matches (112 bytes, expected SHA-256) |
| T05 | done | (see git log) | HTK1 codec in tensorfile.py; `select` also refuses negative positions (a negative index would wrap) |
