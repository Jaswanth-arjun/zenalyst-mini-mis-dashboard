"""Verify the pipeline against answer_key_july/.

Runs the pipeline on the July-September data in a temporary folder, then:
  * filters our output to July exactly as the answer key does,
  * prints precision / recall / F1 for the links,
  * prints precision / recall / F1 for the exceptions,
  * prints a field-by-field diff of the July MIS figures.

Usage:  python verify_july.py [--data .] [--keep]
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import tempfile
from pathlib import Path

from zenalyst.parsing import parse_date
from zenalyst.pipeline import run_pipeline

KEY_DIR = "answer_key_july"


def _read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _july(value: str) -> bool:
    return (value or "").startswith("2026-07")


def prf(predicted: set, expected: set) -> tuple[float, float, float]:
    if not expected and not predicted:
        return 1.0, 1.0, 1.0
    true_positive = len(predicted & expected)
    precision = true_positive / len(predicted) if predicted else 0.0
    recall = true_positive / len(expected) if expected else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def compare_matches(ours: list[dict], expected: list[dict], dates: dict[str, str]):
    def as_pair(row):
        left = (row["left_source"], row["left_id"])
        right = (row["right_source"], row["right_id"])
        return tuple(sorted([left, right]))

    def in_scope(row) -> bool:
        if row["left_source"] == "sap":
            return _july(dates.get(f"tally:{row['right_id']}", ""))
        voucher_july = _july(dates.get(f"tally:{row['left_id']}", ""))
        bank_july = _july(dates.get(f"bank:{row['right_id']}", ""))
        return voucher_july or bank_july

    predicted = {as_pair(r) for r in ours if in_scope(r)}
    actual = {as_pair(r) for r in expected}
    return predicted, actual


def compare_exceptions(ours: list[dict], expected: list[dict]):
    def key(row):
        return (row["source"], row["record_id"], row["exception_type"])

    return {key(r) for r in ours}, {key(r) for r in expected}


def print_diff(ours: dict, expected: dict) -> bool:
    ok = True
    fields = ["revenue", "expenses", "net_cash_flow", "closing_bank_balance",
              "receivables_outstanding", "payables_outstanding",
              "unreconciled_count", "unreconciled_amount"]
    print("\nMIS 2026-07")
    for field in fields:
        mine, theirs = ours.get(field), expected.get(field)
        match = mine is not None and theirs is not None and abs(float(mine) - float(theirs)) < 0.01
        ok &= match
        print(f"  {'OK ' if match else 'BAD'} {field:<26} ours={mine!s:>18}  key={theirs!s:>18}")
    mine_top = [(v["vendor"], v["net_amount"]) for v in ours.get("top_5_vendors", [])]
    key_top = [(v["vendor"], v["net_amount"]) for v in expected.get("top_5_vendors", [])]
    top_ok = mine_top == key_top
    ok &= top_ok
    print(f"  {'OK ' if top_ok else 'BAD'} {'top_5_vendors'}")
    if not top_ok:
        print(f"      ours={mine_top}")
        print(f"      key ={key_top}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default=".", help="folder with the input CSVs")
    parser.add_argument("--keep", action="store_true", help="keep the temporary output folder")
    args = parser.parse_args()

    data = Path(args.data).resolve()
    key = data / KEY_DIR
    out = Path(tempfile.mkdtemp(prefix="zenalyst_verify_"))
    try:
        result = run_pipeline(data, out)
        print(f"pipeline wrote {result['matches']} match rows to {out}")

        # month lookup straight from the source files (no DB dependency)
        dates: dict[str, str] = {}
        for row in _read_csv(data / "tally_vouchers.csv"):
            dates[f"tally:{row['Voucher No']}"] = parse_date(row["Date"])
        for row in _read_csv(data / "bank_statement.csv"):
            dates[f"bank:{row['Txn ID']}"] = parse_date(row["Txn Date"])

        ours_matches = _read_csv(out / "matches.csv")
        expected_matches = _read_csv(key / "matches.csv")
        predicted, actual = compare_matches(ours_matches, expected_matches, dates)
        precision, recall, f1 = prf(predicted, actual)
        print("\nLINKS (sap<->tally, tally<->bank)")
        print(f"  predicted={len(predicted)}  expected={len(actual)}  tp={len(predicted & actual)}")
        print(f"  precision={precision:.4f}  recall={recall:.4f}  F1={f1:.4f}")
        missing = sorted(actual - predicted)
        extra = sorted(predicted - actual)
        for item in missing[:15]:
            print(f"  MISSING {item}")
        for item in extra[:15]:
            print(f"  EXTRA   {item}")

        ours_exc = [row for row in _read_csv(out / "exceptions.csv")
                    if _july(dates.get(f"{row['source']}:{row['record_id']}", ""))]
        expected_exc = _read_csv(key / "exceptions.csv")
        predicted_exc, actual_exc = compare_exceptions(ours_exc, expected_exc)
        e_precision, e_recall, e_f1 = prf(predicted_exc, actual_exc)
        print("\nEXCEPTIONS")
        print(f"  predicted={len(predicted_exc)}  expected={len(actual_exc)}  tp={len(predicted_exc & actual_exc)}")
        print(f"  precision={e_precision:.4f}  recall={e_recall:.4f}  F1={e_f1:.4f}")
        for item in sorted(actual_exc - predicted_exc):
            print(f"  MISSING {item}")
        for item in sorted(predicted_exc - actual_exc):
            print(f"  EXTRA   {item}")

        ours_mis = json.loads((out / "mis_summary.json").read_text())
        key_mis = json.loads((key / "mis_summary.json").read_text())
        mis_ok = print_diff(ours_mis.get("2026-07", {}), key_mis.get("2026-07", {}))

        print("\nRESULT:",
              "links OK" if f1 == 1.0 else f"links F1={f1:.4f}",
              "|", "exceptions OK" if e_f1 == 1.0 else f"exceptions F1={e_f1:.4f}",
              "|", "MIS OK" if mis_ok else "MIS differs")
        return 0 if (f1 == 1.0 and e_f1 == 1.0 and mis_ok) else 1
    finally:
        if args.keep:
            print(f"kept output at {out}")
        else:
            shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
