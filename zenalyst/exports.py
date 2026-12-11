"""Writers for the three deliverable files."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

MATCH_COLUMNS = ["match_id", "left_source", "left_id", "right_source", "right_id",
                 "match_type", "confidence", "reason"]
EXCEPTION_COLUMNS = ["source", "record_id", "exception_type", "note"]


def _voucher_order(conn: sqlite3.Connection) -> dict[str, tuple]:
    return {
        row["voucher_no"]: (row["voucher_date"], row["voucher_no"])
        for row in conn.execute("SELECT voucher_no, voucher_date FROM vouchers")
    }


def write_matches(conn: sqlite3.Connection, path: Path) -> int:
    """One row per link, with a match_id shared by all links of one settlement."""
    order = _voucher_order(conn)
    bank_order = {
        row["txn_id"]: (row["txn_date"], row["txn_id"])
        for row in conn.execute("SELECT txn_id, txn_date FROM bank_lines")
    }
    rows = [dict(row) for row in conn.execute("SELECT * FROM links")]

    def sort_key(row):
        voucher_id = row["right_id"] if row["left_source"] == "sap" else row["left_id"]
        voucher = order.get(voucher_id, ("9999-12-31", voucher_id))
        family = 0 if row["left_source"] == "sap" else 1
        second = bank_order.get(row["right_id"], ("9999-12-31", row["right_id"]))
        return (family, voucher, second)

    rows.sort(key=sort_key)
    group_ids: dict[str, str] = {}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=MATCH_COLUMNS)
        writer.writeheader()
        for row in rows:
            group = row["match_group"]
            if group not in group_ids:
                group_ids[group] = f"M{len(group_ids) + 1:05d}"
            writer.writerow({
                "match_id": group_ids[group],
                "left_source": row["left_source"],
                "left_id": row["left_id"],
                "right_source": row["right_source"],
                "right_id": row["right_id"],
                "match_type": row["match_type"],
                "confidence": row["confidence"],
                "reason": row["reason"],
            })
    return len(rows)


def write_exceptions(conn: sqlite3.Connection, path: Path) -> int:
    priority = {"unmatched": 0, "duplicate": 1, "amount_mismatch": 2, "needs_review": 3}
    source_order = {"bank": 0, "sap": 1, "tally": 2}
    rows = [dict(row) for row in conn.execute("SELECT * FROM exceptions")]
    rows.sort(key=lambda r: (source_order.get(r["source"], 9), priority.get(r["exception_type"], 9),
                             r["record_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=EXCEPTION_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row[key] for key in EXCEPTION_COLUMNS})
    return len(rows)


def write_mis(summary: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def write_standard_records(records: list[dict], path: Path) -> int:
    columns = ["source", "source_id", "txn_date", "party_id", "direction", "amount",
               "category", "reference", "flags"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for record in records:
            writer.writerow({key: record.get(key, "") for key in columns})
    return len(records)
