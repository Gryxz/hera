"""The DHCA worker program (DHCA v2 sections 4, 7 and 8).

`runtime` runs one job: fetch the input tree by hash, verify it, run the command in the sandbox in a
disposable workspace, return the outputs as artifacts, and self-fence when the lease ran out. It opens
no network connection and imports no network library; the listener (W4.4b) is a separate module."""
