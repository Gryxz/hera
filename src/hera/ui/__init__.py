"""Read-only interfaces over the state store (docs/dev-notes/HERA-UX-RUST-DECISIONS.md, DR-UX1 and DR-UX2).

Nothing in this package writes to the store, opens a connection to anything but the local SQLite file, or reads
a secret column."""
