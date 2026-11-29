import unittest
from .evaluator import evaluate


class CrossTests(unittest.TestCase):
    def test_cross_requires_previous_side_and_upward_slope(self):
        f = dict(previous_ma5=99, previous_ma10=100, ma5=101, ma10=100)
        self.assertEqual(evaluate(f, {}, {})["action"], "BUY")
        f["previous_ma5"] = 102
        self.assertEqual(evaluate(f, {}, {})["action"], "NONE")

    def test_insufficient_history_is_visible(self):
        self.assertEqual(evaluate({}, {}, {})["status"], "MISSING_DATA")
