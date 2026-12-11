"""Single entry point: `python run.py run --input <folder> --output <folder>`."""

from __future__ import annotations

import sys

from zenalyst.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
