"""Command-line entry point.

    run --input <folder_with_CSVs> --output <output_folder> [--rules <rules.md>]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .pipeline import run_pipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run",
        description="Zenalyst Mini MIS Dashboard: reconcile SAP, Tally and bank data.",
    )
    parser.add_argument("--input", required=True, help="folder that holds the CSV/JSON inputs")
    parser.add_argument("--output", required=True, help="folder for matches.csv, exceptions.csv, mis_summary.json")
    parser.add_argument("--rules", help="optional plain-English rules file (bonus rule engine)")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "run":          # tolerate `run --input ...` as a subcommand
        argv = argv[1:]
    args = build_parser().parse_args(argv)

    input_dir = Path(args.input)
    if not input_dir.is_dir():
        print(f"error: input folder not found: {input_dir}", file=sys.stderr)
        return 2

    result = run_pipeline(input_dir, args.output, args.rules)
    print(f"database          : {result['db']}")
    print(f"invoices          : {result['rows']['invoices']}")
    print(f"vouchers          : {result['rows']['vouchers']}")
    print(f"bank lines        : {result['rows']['bank_lines']}")
    print(f"match rows        : {result['matches']}")
    print(f"exceptions        : {result['exceptions']}")
    print(f"months in MIS     : {result['months']}")
    if "standard_records" in result:
        print(f"standard records  : {result['standard_records']}")
    print(f"output folder     : {Path(args.output).resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
