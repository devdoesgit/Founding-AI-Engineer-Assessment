"""Serialize the final balance check, payout reservation and audit in SQLite."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from .domain import normalize
from .erp import ERP
from .policy import APPROVE, REJECT, REVIEW, Assessment

SCHEMA = """
CREATE TABLE IF NOT EXISTS payouts (
    vendor_id TEXT NOT NULL,
    normalized_number TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    po_number TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise BETWEEN 1 AND 5000000),
    currency TEXT NOT NULL CHECK (currency = 'INR'),
    status TEXT NOT NULL CHECK (status = 'AUTO_APPROVE'),
    source TEXT NOT NULL,
    quantities TEXT NOT NULL,
    PRIMARY KEY (vendor_id, normalized_number)
);
CREATE INDEX IF NOT EXISTS payouts_po ON payouts(po_number);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    decisions TEXT NOT NULL
);
"""


def reserve(db: sqlite3.Connection, a: Assessment, erp: ERP) -> None:
    if not a.key or "DUPLICATE_IN_BATCH" in a.rejects:
        return
    previous = db.execute(
        "SELECT source FROM payouts WHERE vendor_id=? AND normalized_number=?", a.key
    ).fetchone()
    a.check("ledger", previous is None, "ALREADY_QUEUED", REJECT,
            previous_source=previous[0] if previous else None)
    if a.rejects or a.reviews:
        return

    inv = a.doc.invoice
    po = normalize(inv.po_number)
    order = erp.orders[po]
    # A historical payment without item quantities makes the open balance ambiguous.
    if po in erp.paid_orders:
        a.check("remaining_quantity", False, "UNVERIFIED_PO_BALANCE", REVIEW, po=po)
        return
    used = Counter()
    for row in db.execute("SELECT quantities FROM payouts WHERE po_number=?", (po,)):
        used.update(json.loads(row[0]))
    available = {i.sku: i.qty - used[i.sku] for i in order.items}
    a.check("remaining_quantity", all(q <= available[k] for k, q in a.quantities.items()),
            "PO_BALANCE_EXCEEDED", REJECT, requested=dict(a.quantities), available=available)
    if a.status == APPROVE:
        db.execute(
            """INSERT INTO payouts
               (vendor_id, normalized_number, invoice_number, po_number, amount_paise,
                currency, status, source, quantities) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*a.key, inv.invoice_number, po, int(inv.total * 100), "INR", a.status,
             a.doc.source, json.dumps(a.quantities, sort_keys=True)),
        )


def entries(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute("SELECT * FROM payouts ORDER BY vendor_id, normalized_number")
    result = []
    for row in rows:
        entry = dict(row)
        entry["quantities"] = json.loads(entry["quantities"])
        whole, fraction = divmod(entry.pop("amount_paise"), 100)
        entry["amount"] = f"{whole}.{fraction:02d}"
        result.append(entry)
    return result


def commit_batch(path: Path, assessments: list[Assessment], erp: ERP) -> tuple[list, list]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        # The lock must precede reads, including the remaining PO quantity check.
        with db:
            db.execute("BEGIN IMMEDIATE")
            for a in sorted(assessments, key=lambda a: (a.key or (), a.doc.source)):
                reserve(db, a, erp)
            decisions = [a.audit() for a in assessments]
            db.execute("INSERT INTO batches(decisions) VALUES (?)", (json.dumps(decisions, default=str),))
            ledger = entries(db)
        return decisions, ledger
