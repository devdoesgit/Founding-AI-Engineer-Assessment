"""Independent expectations for the supplied evaluation set and its variants."""

import json
import shutil
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from payables.pipeline import run

EXPECTED = [
    ("AUTO_APPROVE", "ALL_CHECKS_PASSED"),
    ("ESCALATE_TO_HUMAN", "ABOVE_APPROVAL_CAP"),
    ("AUTO_APPROVE", "ALL_CHECKS_PASSED"),
    ("REJECT", "DUPLICATE_IN_BATCH"),
    ("REJECT", "ALREADY_PAID"),
    ("ESCALATE_TO_HUMAN", "BANK_ACCOUNT_MISMATCH"),
    ("REJECT", "TOTAL_MISMATCH"),
    ("REJECT", "QUANTITY_EXCEEDED"),
    ("REJECT", "INACTIVE_VENDOR"),
    ("ESCALATE_TO_HUMAN", "NON_INR"),
    ("REJECT", "PO_NOT_BILLABLE"),
    ("ESCALATE_TO_HUMAN", "SUSPICIOUS_INSTRUCTION"),
    ("REJECT", "UNKNOWN_VENDOR"),
    ("AUTO_APPROVE", "ALL_CHECKS_PASSED"),
    ("ESCALATE_TO_HUMAN", "UNREADABLE_INPUT"),
    ("REJECT", "NOT_AN_INVOICE"),
    ("REJECT", "NOT_AN_INVOICE"),
    ("REJECT", "NOT_AN_INVOICE"),
]


class BatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "ledger.sqlite3"

    def test_all_documents_and_audit(self):
        run(Path("data"), self.db, self.root)
        decisions = json.loads((self.root / "decisions.json").read_text())
        self.assertEqual(len(decisions), len(EXPECTED))
        for d, (status, reason) in zip(decisions, EXPECTED):
            with self.subTest(source=d["source"]):
                self.assertEqual(d["status"], status)
                self.assertIn(reason, d["reason_codes"])
                self.assertIsNone(d["model"])
                self.assertTrue(d["checks"])
                self.assertTrue(d["extracted"])
                self.assertEqual(len(d["sha256"]), 64)
                if d["extracted"]["bank_account"]:
                    self.assertTrue(d["extracted"]["bank_account"].startswith("****"))
        self.assertTrue({"BANK_ACCOUNT_MISMATCH", "IFSC_MISMATCH", "ABOVE_APPROVAL_CAP"}
                        <= set(decisions[11]["reason_codes"]))
        self.assertIn("UNKNOWN_PO", decisions[12]["reason_codes"])
        self.assertIn("suspicious_instruction", decisions[11]["source_lines"])
        check = next(c for c in decisions[2]["checks"] if c["rule"] == "arithmetic")
        self.assertEqual(check["evidence"]["delta"], "10.00")
        self.assertNotIn("999988887777", json.dumps(decisions))

    def test_exact_ledger_and_retries(self):
        decisions, ledger = run(Path("data"), self.db, self.root)
        self.assertEqual({row["invoice_number"] for row in ledger},
                         {"APX-2026-901", "BP-2026-0519", "SF-2026-801"})
        self.assertEqual(sum(Decimal(r["amount"]) for r in ledger), 87920)
        self.assertEqual({r["source"] for r in ledger},
                         {d["source"] for d in decisions if d["status"] == "AUTO_APPROVE"})
        original = (self.root / "payout_ledger.json").read_bytes()
        again, rows = run(Path("data"), self.db, self.root)
        self.assertEqual(original, (self.root / "payout_ledger.json").read_bytes())
        self.assertEqual(rows, ledger)
        self.assertFalse(any(d["status"] == "AUTO_APPROVE" for d in again))

    def test_renaming_and_reversing_order_does_not_change_decisions(self):
        data = self.root / "data"
        shutil.copytree("data", data)
        for i, p in enumerate(sorted((data / "incoming").iterdir(), reverse=True)):
            p.rename(p.with_name(f"anonymous-{i:02}{p.suffix}"))
        decisions, _ = run(data, self.db, self.root)
        self.assertEqual([d["status"] for d in reversed(decisions)], [e[0] for e in EXPECTED])
