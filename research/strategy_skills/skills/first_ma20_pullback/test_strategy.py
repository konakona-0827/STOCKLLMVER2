import unittest
from decimal import Decimal as D
from research.strategy_skills.features import ma
from .evaluator import evaluate


class PullbackTests(unittest.TestCase):
    def setUp(self):
        self.bars = [dict(open=D(80+i), close=D(80+i), low=D(80+i)-D(".1"), high=D(81+i)) for i in range(40)]
        self.bars.append(dict(open=D(119), close=D(121), low=D(100), high=D(122)))
        self.bars[-1]["low"] = ma(self.bars, 40, 20)
        self.p = dict(prior_days_above=10, touch_tolerance=".01", slope_sessions=5)

    def test_first_touch_requires_rebound(self):
        self.assertEqual(evaluate(dict(bars=self.bars), {}, self.p)["action"], "BUY")
        self.bars[-1]["open"] = D(122)
        self.assertEqual(evaluate(dict(bars=self.bars), {}, self.p)["action"], "NONE")

    def test_previous_touch_rejects_first_pullback_claim(self):
        self.bars[-2]["low"] = ma(self.bars, 39, 20)
        self.assertEqual(evaluate(dict(bars=self.bars), {}, self.p)["action"], "NONE")
