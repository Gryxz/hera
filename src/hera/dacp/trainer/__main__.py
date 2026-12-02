"""`python -m hera.dacp.trainer --entry train --backend fake`: run one trainer entry in the current directory."""
import argparse
import os
import sys

from hera.dacp.trainer import core


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="hera.dacp.trainer")
    p.add_argument("--entry", required=True, choices=core.ENTRIES)
    p.add_argument("--backend", required=True)
    p.add_argument("--model-dir", default=None)
    p.add_argument("--control-dir", default=None)
    a = p.parse_args(argv)
    return core.run(a.entry, a.backend, os.getcwd(), a.model_dir, a.control_dir)


if __name__ == "__main__":
    sys.exit(main())
