import json
import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from payables import ledger
from payables.pipeline import run
from tests.test_extract import sample


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "data"
        self.incoming = self.data / "incoming"
        self.incoming.mkdir(parents=True)
        for p in Path("data").glob("*.json"):
            shutil.copy(p, self.data)
        self.db = self.root / "payouts.db"
        self.out = self.root / "reports"

    def process(self):
        return run(self.data, self.db, self.out)

    def copy(self, n, name):
        shutil.copy(sample(n), self.incoming / name)

    def test_retry_across_connections_and_formats(self):
        self.copy(3, "first.csv")
        _, original = self.process()
        self.assertEqual(len(original), 1)
        (self.incoming / "first.csv").unlink()
        (self.incoming / "other.txt").write_text(
            sample(4).read_text().replace("BP-2026-0519", "bp/2026/0519")
        )
        for _ in range(3):
            decisions, current = self.process()
            self.assertIn("ALREADY_QUEUED", decisions[0]["reason_codes"])
            self.assertEqual(current, original)

    def test_concurrent_retries(self):
        self.copy(14, "doc.json")
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(
                lambda n: run(self.data, self.db, self.root / f"out{n}"), range(6)
            ))
        statuses = [ds[0]["status"] for ds, _ in results]
        self.assertEqual(statuses.count("AUTO_APPROVE"), 1)
        self.assertEqual(statuses.count("REJECT"), 5)
        self.assertTrue(all(len(rows) == 1 for _, rows in results))

    def test_database_constraints(self):
        self.copy(1, "doc.txt")
        self.process()
        with closing(sqlite3.connect(self.db)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO payouts SELECT * FROM payouts")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE payouts SET status='REJECT'")

    def test_trusted_snapshot_failure_precedes_writes(self):
        self.copy(1, "doc.txt")
        (self.data / "past_payouts.json").write_text("{")
        with self.assertRaises(ValueError):
            self.process()
        self.assertFalse(self.db.exists())

    def test_failure_inside_transaction_rolls_back_audit_and_payout(self):
        self.copy(1, "doc.txt")
        with patch.object(ledger, "entries", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.process()
        with closing(sqlite3.connect(self.db)) as db:
            for table in ("batches", "payouts"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(len(self.process()[1]), 1)

    def test_export_failure_after_commit_is_safe_to_retry(self):
        self.copy(14, "doc.json")
        with patch("payables.pipeline.export", side_effect=OSError):
            with self.assertRaises(OSError):
                self.process()
        decisions, rows = self.process()
        self.assertEqual(len(rows), 1)
        self.assertIn("ALREADY_QUEUED", decisions[0]["reason_codes"])
        with closing(sqlite3.connect(self.db)) as db:
            original = db.execute("SELECT decisions FROM batches WHERE id=1").fetchone()[0]
            self.assertEqual(json.loads(original)[0]["status"], "AUTO_APPROVE")

    def test_split_order_within_and_across_runs(self):
        for index in (1, 2):
            (self.incoming / f"{index}.csv").write_text(
                sample(3).read_text().replace("BP-2026-0519", f"NEW-{index}")
                .replace("500,45,4050,26560", "250,45,2025,13275")
            )
        _, rows = self.process()
        self.assertEqual(len(rows), 2)
        self.copy(3, "third.csv")
        decisions, rows = self.process()
        self.assertEqual(len(rows), 2)
        self.assertIn("PO_BALANCE_EXCEEDED", decisions[-1]["reason_codes"])

    def test_conflict_is_detected_before_any_write(self):
        self.copy(3, "a.csv")
        (self.incoming / "z.txt").write_text(
            sample(4).read_text().replace("550011223344", "999999999999")
        )
        decisions, rows = self.process()
        self.assertEqual(rows, [])
        self.assertTrue(all("CONFLICTING_COPIES" in d["reason_codes"] for d in decisions))

    def test_unreadable_files_are_isolated(self):
        (self.incoming / "invalid.txt").write_bytes(b"\xff")
        (self.incoming / "partial.json").write_text('{"raw_text":')
        (self.incoming / "other.pdf").write_bytes(b"invoice")
        self.copy(1, "valid.txt")
        decisions, rows = self.process()
        self.assertEqual(len(rows), 1)
        self.assertEqual([d["status"] for d in decisions],
                         ["ESCALATE_TO_HUMAN"] * 3 + ["AUTO_APPROVE"])

    def test_mutated_fields_cannot_hide_behind_valid_values(self):
        mutations = [
            (4, "SBIN0004321", "EVIL9999999"),
            (1, "Grand Total: Rs 23,600", "Grand Total: 23,600 CAD"),
            (1, "IFSC: HDFC0000123", "IFSC: HDFC0000123 / IFSC: garbage"),
            (1, "Qty: 20", "Qty: 20 | Qty: 24"),
            (1, "Grand Total: Rs 23,600", "Grand Total: Rs 23,600\nGrand Total: [unreadable]"),
            (1, "PO Reference: PO-2026-001", "PO Reference: [illegible]"),
        ]
        # Process one at a time to ensure duplicate checks cannot mask parser failures.
        for n, old, new in mutations:
            with self.subTest(mutation=new):
                text = sample(n).read_text()
                self.assertIn(old, text)
                (self.incoming / "input.txt").write_text(text.replace(old, new))
                decisions, ledger_rows = self.process()
                self.assertEqual(decisions[0]["status"], "ESCALATE_TO_HUMAN")
                self.assertEqual(ledger_rows, [])

    def test_new_invoice_at_cap_and_one_paisa_above(self):
        path = self.data / "purchase_orders.json"
        orders = json.loads(path.read_text())
        orders.append({
            "po_number": "PO-TEST-1", "vendor_id": "VND-103", "status": "partially_billed",
            "currency": "INR", "gst_rate": 0, "subtotal": 50001, "gst": 0, "total": 50001,
            "items": [{"sku": "WRAP", "description": "Wrapping", "qty": 1, "unit_price": 50001}],
        })
        path.write_text(json.dumps(orders))
        for invoice, value, expected in [
            ("WR-1", "50000.01", "ESCALATE_TO_HUMAN"), ("WR-2", "50000.00", "AUTO_APPROVE")
        ]:
            (self.incoming / "new.csv").write_text(
                "invoice_no,vendor_name,po_number,currency,sku,description,qty,unit_price,gst_amount,grand_total\n"
                f"{invoice},Bharat Packaging & Cartons,PO-TEST-1,INR,WRAP,Wrapping,1,{value},0,{value}\n"
            )
            decisions, rows = self.process()
            self.assertEqual(decisions[0]["status"], expected)
            self.assertEqual(len(rows), int(expected == "AUTO_APPROVE"))

    def test_different_invoice_numbers_cannot_overdraw_po_in_one_batch(self):
        for n in (1, 2):
            (self.incoming / f"copy-{n}.csv").write_text(
                sample(3).read_text().replace("BP-2026-0519", f"DIFFERENT-{n}")
            )
        decisions, rows = self.process()
        self.assertEqual(len(rows), 1)
        self.assertIn("PO_BALANCE_EXCEEDED", decisions[1]["reason_codes"])

    def test_ledger_path_cannot_be_overwritten_by_export(self):
        self.copy(1, "doc.txt")
        with self.assertRaises(ValueError):
            run(self.data, self.out / "payout_ledger.json", self.out)
