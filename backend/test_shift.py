import unittest
from decimal import Decimal
from shift import close_shift

class ShiftTests(unittest.TestCase):
    def test_close(self):
        result = close_shift(100, 150, 2, 100)
        self.assertEqual(result['volume'], Decimal('50'))
        self.assertEqual(result['variance'], Decimal('0'))
    def test_invalid(self):
        with self.assertRaises(ValueError): close_shift(150, 100, 2, 100)
