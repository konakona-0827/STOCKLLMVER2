import unittest
from .evaluator import evaluate


class FakeoutTests(unittest.TestCase):
    def test_completed_fakeout_blocks_entry(self):
        f = dict(bars=[dict(high=102, close=99)], prior_resistance_20d=100, resistance_20d=102, observation={})
        self.assertEqual(evaluate(f, {}, {})["action"], "BLOCK_ENTRY")

    def test_intraday_failed_breakout_uses_observed_high(self):
        f = dict(bars=[dict(high=100, close=99)], prior_resistance_20d=100, resistance_20d=100,
                 observation=dict(session_high=102, last_price=99))
        self.assertEqual(evaluate(f, {}, {})["action"], "BLOCK_ENTRY")
        f["observation"]["last_price"] = 101
        self.assertEqual(evaluate(f, {}, {})["action"], "NONE")
