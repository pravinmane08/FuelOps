import unittest
from decimal import Decimal
from ledger import reconcile

class LedgerTests(unittest.TestCase):
    def test_reconcile(self):
        self.assertEqual(reconcile('100', '20', '30'), Decimal('90'))
    def test_negative(self):
        with self.assertRaises(ValueError): reconcile(10, 0, 20)
