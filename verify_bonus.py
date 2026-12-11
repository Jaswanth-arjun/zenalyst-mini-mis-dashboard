"""Verify the bonus rule engine against bonus/expected_july_standard_records.csv.

Usage:  python verify_bonus.py [--data .] [--rules bonus/rules_sample.md]
"""

from __future__ import annotations

import argparse
import csv
import shutil
import tempfile
from pathlib import Path

from zenalyst.pipeline import run_pipeline

COLUMNS = ["source", "source_id", "txn_date", "party_id", "direction", "amount",
           "category", "reference", "flags"]


def _read(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default=".")
    parser.add_argument("--rules", default="bonus/rules_sample.md")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    data = Path(args.data).resolve()
    out = Path(tempfile.mkdtemp(prefix="zenalyst_bonus_"))
    try:
        result = run_pipeline(data, out, rules_path=data / args.rules)
        produced = [row for row in _read(out / "standard_records.csv")
                    if row["txn_date"].startswith("2026-07")]
        expected = _read(data / "bonus" / "expected_july_standard_records.csv")
        print(f"wrote {result.get('standard_records', 0)} records; "
              f"July rows ours={len(produced)} expected={len(expected)}")

        ours = {(r["source"], r["source_id"]): r for r in produced}
        key = {(r["source"], r["source_id"]): r for r in expected}
        missing = sorted(set(key) - set(ours))
        extra = sorted(set(ours) - set(key))
        print(f"missing rows={len(missing)} extra rows={len(extra)}")
        for item in missing[:10]:
            print("  MISSING", item)
        for item in extra[:10]:
            print("  EXTRA  ", item)

        field_hits = {column: 0 for column in COLUMNS}
        mismatches = []
        for identity in sorted(set(ours) & set(key)):
            for column in COLUMNS:
                if ours[identity][column] == key[identity][column]:
                    field_hits[column] += 1
                elif len(mismatches) < 20:
                    mismatches.append((identity, column, ours[identity][column],
                                       key[identity][column]))
        total = max(len(key), 1)
        print("\nfield accuracy (over expected rows):")
        for column in COLUMNS:
            print(f"  {column:<12} {field_hits[column]:>4}/{total}  "
                  f"{field_hits[column] / total:.2%}")
        for identity, column, mine, theirs in mismatches:
            print(f"  {identity} {column}: ours={mine!r} key={theirs!r}")

        row_exact = sum(1 for identity in set(ours) & set(key)
                        if all(ours[identity][c] == key[identity][c] for c in COLUMNS))
        print(f"\nrows identical: {row_exact}/{len(key)}")
        return 0 if missing == extra == [] and row_exact == len(key) else 1
    finally:
        if args.keep:
            print(f"kept output at {out}")
        else:
            shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
