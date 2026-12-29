import itertools
import unittest
from decimal import Decimal
from pathlib import Path

from payables.domain import invoice_key, money, read_json
from payables.erp import ERP


class ContractTests(unittest.TestCase):
    def test_identity_variations_and_idempotence(self):
        for a, b in itertools.product(("-", "_", " / ", ".", " ", "", "‑"), repeat=2):
            with self.subTest(a=a, b=b):
                key = invoice_key(f"bp{a}2026{b}0519")
                self.assertEqual(key, "BP20260519")
                self.assertEqual(invoice_key(key), key)
        self.assertNotEqual(invoice_key("bp-01"), invoice_key("bp-1"))

    def test_paise_round_trip(self):
        for paise in range(0, 10_000_000, 3017):
            amount = Decimal(paise) / 100
            self.assertEqual(money(f"{amount:,.2f}"), amount)
        self.assertEqual(money("1,23,456.78"), Decimal("123456.78"))

    def test_bad_numbers(self):
        for text in ("NaN", "1e3", "1,2", "0.001", ".50", "Infinity", "1-1", ""):
            with self.subTest(text=text), self.assertRaises(ValueError):
                money(text)

    def test_ambiguous_json(self):
        for text in ('{"total":1,"total":2}', '[NaN]'):
            with self.assertRaises(ValueError):
                read_json(text)

    def test_snapshot(self):
        erp = ERP.load(Path("data"))
        self.assertEqual(erp.vendors["VND-101"].bank_account, "004501029384")
        self.assertEqual(erp.orders["PO-2026-001"].gst_rate, Decimal("0.18"))
        self.assertEqual(erp.paid[("VND-103", "BP20260412")], "PAY-2026-8801")
