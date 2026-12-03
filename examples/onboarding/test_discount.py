import unittest

from discount import discount


class DiscountTest(unittest.TestCase):
    def test_discount_above_threshold(self):
        self.assertEqual(discount(150), 10)


if __name__ == "__main__":
    unittest.main()
