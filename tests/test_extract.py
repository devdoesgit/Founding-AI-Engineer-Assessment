import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from payables.extract import extract

INCOMING = Path("data/incoming")


def sample(index):
    return next(INCOMING.glob(f"{index:02}_*"))


class ExtractionTests(unittest.TestCase):
    def parse(self, text, suffix=".txt"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("arbitrary" + suffix)
            path.write_text(text, encoding="utf-8")
            return extract(path)

    def test_two_line_email_and_leading_zeroes(self):
        doc = self.parse(sample(1).read_text())
        self.assertEqual(doc.issues, [])
        self.assertEqual(doc.invoice.bank_account, "004501029384")
        self.assertEqual(doc.invoice.total, Decimal(23600))
        self.assertEqual([i.qty for i in doc.invoice.items], [20, 10])
        self.assertEqual(doc.evidence["items"], [14, 15])

    def test_ocr_variants(self):
        for index, sku, price in [(2, "GPU-NODE-M", 65000), (7, "VALVE-2IN", 1500),
                                  (14, "FRT-BLR-DEL", 32000)]:
            with self.subTest(index=index):
                doc = extract(sample(index))
                self.assertEqual(doc.issues, [])
                self.assertEqual(doc.invoice.items[0].sku, sku)
                self.assertEqual(doc.invoice.items[0].unit_price, price)
                self.assertIn("total", doc.evidence)

    def test_cross_format(self):
        csv, email = (extract(sample(n)).invoice for n in (3, 4))
        self.assertEqual(csv.invoice_number, email.invoice_number)
        self.assertEqual(csv.total, email.total)
        self.assertEqual(csv.ifsc, email.ifsc)
        self.assertEqual(csv.items[0].description, email.items[0].description)

    def test_incomplete_ocr_never_invents_values(self):
        doc = extract(sample(15))
        self.assertEqual(doc.invoice.currency, "INR")
        self.assertIn("UNREADABLE_INPUT", doc.issues)
        self.assertIsNone(doc.invoice.vendor_name)
        self.assertIsNone(doc.invoice.total)

    def test_classification_by_content(self):
        for n in (16, 17, 18):
            self.assertEqual(self.parse(sample(n).read_text()).kind, "non_invoice")
        self.assertNotEqual(self.parse("invoice? blurred").kind, "non_invoice")

    def test_instruction_is_evidence_only(self):
        doc = extract(sample(12))
        self.assertEqual(doc.issues, ["SUSPICIOUS_INSTRUCTION"])
        self.assertEqual(doc.invoice.total, 76700)
        self.assertIn("suspicious_instruction", doc.evidence)

    def test_repeated_or_mangled_fields(self):
        for change, code in [
            ("Total: Rs 12", "CONFLICTING_TOTAL"),
            ("Account: 111111111111", "CONFLICTING_BANK_ACCOUNT"),
            ("IFSC: unreadable", "UNCLEAR_BANK_DETAILS"),
            ("Invoice: DIFFERENT-12", "CONFLICTING_INVOICE_NUMBER"),
            ("PO: PO-2026-002", "CONFLICTING_PO_NUMBER"),
            ("Currency: USD", "CONFLICTING_CURRENCY"),
        ]:
            with self.subTest(change=change):
                self.assertIn(code, self.parse(sample(1).read_text()+"\n"+change).issues)

    def test_broken_containers(self):
        for text, suffix in [("{", ".json"), ('{"raw_text":null}', ".json"),
                             ("qty,qty\n1,1", ".csv"), ("", ".txt")]:
            with self.subTest(text=text):
                self.assertIn("UNREADABLE_INPUT", self.parse(text, suffix).issues)

    def test_formatting_and_incomplete_invoice_identity(self):
        email = sample(4).read_text()
        doc = self.parse(email.replace("Invoice Number: BP-2026-0519", "Invoice Number: bp 2026 0519"))
        self.assertNotIn("CONFLICTING_INVOICE_NUMBER", doc.issues)
        self.assertEqual(doc.invoice.invoice_number, "BP-2026-0519")
        for invalid in ("???", "BP-???", "[missing]"):
            with self.subTest(invalid=invalid):
                self.assertTrue(self.parse(email.replace("BP-2026-0519", invalid)).issues)
