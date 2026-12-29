import itertools
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from payables.domain import money
from payables.erp import ERP
from payables.extract import extract
from payables.policy import REVIEW, REJECT, assess, reconcile_batch
from tests.test_extract import sample


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.erp = ERP.load(Path("data"))
        self.doc = extract(sample(14))
        self.inv = self.doc.invoice

    def test_no_partial_approval(self):
        a = assess(self.doc, self.erp)
        self.assertEqual(a.status, REVIEW)
        self.assertIn("INCOMPLETE_CHECKS", a.audit()["reason_codes"])

    def test_rounding_in_both_directions(self):
        for paise in [-5001, -5000, -4999, 0, 4999, 5000, 5001]:
            with self.subTest(paise=paise):
                self.inv.total = 37760 + Decimal(paise)/100
                a = assess(self.doc, self.erp)
                self.assertEqual("TOTAL_MISMATCH" in a.rejects, abs(paise) > 5000)

    def test_cap_is_strict(self):
        for value, review in [("49999.99", False), ("50000", False), ("50000.01", True)]:
            self.inv.total = money(value)
            self.assertEqual("ABOVE_APPROVAL_CAP" in assess(self.doc, self.erp).reviews, review)

    def test_no_tolerance_for_lines_or_tax(self):
        self.inv.items[0] = replace(self.inv.items[0], unit_price=money("32000.01"))
        self.inv.gst += money("0.01")
        a = assess(self.doc, self.erp)
        self.assertIn("PRICE_EXCEEDED", a.rejects)
        self.assertIn("GST_MISMATCH", a.rejects)

    def test_same_sku_split_across_lines(self):
        self.inv.items *= 2
        self.assertIn("QUANTITY_EXCEEDED", assess(self.doc, self.erp).rejects)

    def test_bank_fields_independently(self):
        for field in ("bank_account", "ifsc"):
            with self.subTest(field=field):
                doc = extract(sample(14))
                setattr(doc.invoice, field, "CHANGED")
                a = assess(doc, self.erp)
                self.assertEqual(a.reviews, [field.upper() + "_MISMATCH"])
                self.assertEqual(a.status, REVIEW)

    def test_vendor_po_ownership(self):
        self.inv.po_number = "PO-2026-001"
        self.assertIn("PO_VENDOR_MISMATCH", assess(self.doc, self.erp).rejects)

    def test_partially_billed_is_eligible(self):
        key = self.inv.po_number
        self.erp.orders[key] = replace(self.erp.orders[key], status="partially_billed")
        a = assess(self.doc, self.erp)
        self.assertFalse(a.rejects or a.reviews)

    def test_missing_or_ambiguous_input(self):
        for name in ("vendor_name", "invoice_number", "total", "currency", "gst", "po_number"):
            doc = extract(sample(14))
            doc.invoice.gstin = None
            setattr(doc.invoice, name, None)
            self.assertIn("MISSING_FIELDS", assess(doc, self.erp).reviews)
        self.inv.items[0] = replace(self.inv.items[0], sku=None, description="cargo")
        self.assertIn("AMBIGUOUS_LINE", assess(self.doc, self.erp).reviews)

    def test_copy_selection_independent_of_order(self):
        for indexes in itertools.permutations((3, 4)):
            group = [assess(extract(sample(i)), self.erp) for i in indexes]
            reconcile_batch(group)
            for a in group:
                self.assertEqual("DUPLICATE_IN_BATCH" in a.rejects, a.doc.format == "email")

    def test_changed_copy_blocks_both(self):
        for name, value in (("bank_account", "111122223333"), ("total", money(26555))):
            docs = [extract(sample(n)) for n in (3, 4)]
            setattr(docs[1].invoice, name, value)
            group = [assess(doc, self.erp) for doc in docs]
            reconcile_batch(group)
            for a in group:
                self.assertIn("CONFLICTING_COPIES", a.reviews)
                self.assertEqual(a.status, REVIEW)

    def test_previous_payout_even_without_explicit_vendor_name(self):
        a = assess(extract(sample(5)), self.erp)
        self.assertIn("ALREADY_PAID", a.rejects)
        self.assertEqual(a.status, REJECT)
