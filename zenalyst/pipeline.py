"""End-to-end pipeline: ingest -> reconcile -> MIS -> files."""

from __future__ import annotations

from pathlib import Path

from .db import connect, init_db
from .exports import write_exceptions, write_matches, write_mis, write_standard_records
from .ingest import ingest
from .mis import compute_mis
from .reconcile import reconcile


def run_pipeline(input_dir: str | Path, output_dir: str | Path,
                 rules_path: str | Path | None = None) -> dict:
    input_path = Path(input_dir).resolve()
    output_path = Path(output_dir).resolve()
    output_path.mkdir(parents=True, exist_ok=True)

    db_path = output_path / "zenalyst.db"
    conn = connect(db_path)
    try:
        init_db(conn)
        counts = ingest(conn, input_path)
        reconcile(conn)
        summary = compute_mis(conn)
        result = {
            "db": str(db_path),
            "rows": counts,
            "matches": write_matches(conn, output_path / "matches.csv"),
            "exceptions": write_exceptions(conn, output_path / "exceptions.csv"),
            "months": len(summary),
        }
        write_mis(summary, output_path / "mis_summary.json")
        if rules_path:
            from .rules import standardise

            records = standardise(conn, Path(rules_path))
            result["standard_records"] = write_standard_records(
                records, output_path / "standard_records.csv")
    finally:
        conn.close()
    return result
