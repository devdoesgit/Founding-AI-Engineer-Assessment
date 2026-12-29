"""Batch orchestration. The database is authoritative. JSON files are exports."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .erp import ERP
from .extract import extract
from .ledger import commit_batch
from .policy import assess, reconcile_batch


def export(path: Path, rows: list) -> None:
    f = NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    tmp = Path(f.name)
    try:
        with f:
            json.dump(rows, f, indent=2, ensure_ascii=False, default=str)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def run(data: Path, db: Path, out: Path) -> tuple[list, list]:
    erp = ERP.load(data)
    incoming = data / "incoming"
    if any(p.resolve().is_relative_to(incoming.resolve()) for p in (db, out)):
        raise ValueError("keep state and outputs outside the incoming directory")
    if db.resolve() in {(out / name).resolve() for name in ("decisions.json", "payout_ledger.json")}:
        raise ValueError("database and JSON exports must use different files")
    paths = sorted(p for p in incoming.iterdir() if p.is_file())
    assessments = [assess(extract(path), erp) for path in paths]
    reconcile_batch(assessments)
    out.mkdir(parents=True, exist_ok=True)
    decisions, ledger = commit_batch(db, assessments, erp)
    export(out / "decisions.json", decisions)
    export(out / "payout_ledger.json", ledger)
    return decisions, ledger
