"""Distributed heterogeneous compute (DHCA v2): pure scheduling policies and a simulator.

`policies` holds the ranking rules the real scheduler will import, so the simulator and the
scheduler cannot drift. `sim` is a deterministic discrete-event simulator over invented scenarios;
its numbers are simulated, never measured."""
