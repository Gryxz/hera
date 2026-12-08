#!/usr/bin/env bash
# Runs the Dot workflow acceptance cases with a sandbox or exits before running them.
set -euo pipefail
cd "$(dirname "$0")/../.."
if [[ ! -x .venv/bin/python ]]; then
    echo "HERA's .venv with the dev extra is required." >&2
    exit 2
fi
.venv/bin/python - <<'PY'
from hera.sandbox import detect_mechanism

if detect_mechanism() == "none":
    raise SystemExit("Dot's HERA rehearsal requires Seatbelt or Bubblewrap.")
PY
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_dot_workflow.py
