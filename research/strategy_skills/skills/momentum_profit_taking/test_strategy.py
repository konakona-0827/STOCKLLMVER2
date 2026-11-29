import unittest
from decimal import Decimal as D
from .evaluator import evaluate


class ProfitTakingTests(unittest.TestCase):
    def evaluate(self, price, quantity=10, limit="110"):
        return evaluate(dict(observation=dict(last_price=D(price), reference_price=D(100), limit_up=D(limit))),
                        dict(quantity=quantity), dict(gain_fraction="0.07"))["action"]

    def test_strict_seven_percent_boundary_and_limit(self):
        self.assertEqual(self.evaluate("107"), "NONE")
        self.assertEqual(self.evaluate("107.01"), "SELL")
        self.assertEqual(self.evaluate("110"), "NONE")

    def test_requires_an_existing_position_and_real_limit(self):
        self.assertEqual(self.evaluate("108", quantity=0), "NONE")
        self.assertEqual(evaluate(dict(observation={}), dict(quantity=1), {})["status"], "MISSING_DATA")
