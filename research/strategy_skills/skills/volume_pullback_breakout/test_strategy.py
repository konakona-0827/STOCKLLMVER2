import unittest
from decimal import Decimal as D
from .evaluator import evaluate


class BreakoutTests(unittest.TestCase):
    def setUp(self):
        def bar(close, volume=1000, low=None, high=None, opening=None):
            return dict(close=D(close), open=D(opening if opening is not None else close),
                        low=D(low if low is not None else close)-D(".1"),
                        high=D(high if high is not None else close)+D(".1"), volume=volume, date="synthetic")
        self.bars = [bar(100) for _ in range(79)] + [bar(90)]
        self.bars += [bar(94, 2000, low=90, high=95), bar(93, 500, low=91),
                      bar(92, 500, low=91), bar(96, 1800, low=93, high=97, opening=94)]
        self.p = dict(initial_percentile_max=".4", first_rise_min=".03", first_volume_ratio_min="1.8",
            pullback_min=2, pullback_max=7, pullback_volume_ratio_max=".6", second_volume_ratio_min="1.5")

    def test_volume_contraction_then_confirmed_breakout(self):
        self.assertEqual(evaluate(dict(bars=self.bars), {}, self.p)["action"], "BUY")
        self.bars[-1]["volume"] = 500
        self.assertEqual(evaluate(dict(bars=self.bars), {}, self.p)["action"], "NONE")

    def test_broken_structure_prevents_entry(self):
        self.bars[-2]["low"] = D(88)
        self.assertEqual(evaluate(dict(bars=self.bars), {}, self.p)["action"], "NONE")
