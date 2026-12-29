import argparse
import sqlite3
from collections import Counter
from decimal import DecimalException
from pathlib import Path

from .pipeline import run
from .policy import APPROVE, REJECT, REVIEW


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify a batch offline and queue eligible invoices.")
    parser.add_argument("--data", type=Path, default=Path("data"), help="directory with ERP files and incoming/")
    parser.add_argument("--db", type=Path, default=Path(".state/payouts.sqlite3"), help="persistent SQLite ledger")
    parser.add_argument("--out", type=Path, default=Path("out"), help="directory for JSON exports")
    args = parser.parse_args()
    try:
        decisions, ledger = run(args.data, args.db, args.out)
    except (OSError, ValueError, KeyError, TypeError, DecimalException, sqlite3.Error) as exc:
        parser.exit(1, f"Batch failed. Check the ledger before retrying. {exc}\n")
    counts = Counter(d["status"] for d in decisions)
    print(f"{len(decisions)} files | {counts[APPROVE]} approved | {counts[REVIEW]} for review | "
          f"{counts[REJECT]} rejected")
    print(f"{len(ledger)} entries in {args.db} | JSON exports in {args.out}")


if __name__ == "__main__":
    main()
