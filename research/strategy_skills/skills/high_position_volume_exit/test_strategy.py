import unittest
from decimal import Decimal as D
from .evaluator import evaluate


class VolumeExitTests(unittest.TestCase):
    def evaluate(self, shares=13000, held=10, scope="ALL_MARKET_COMMON_SHARES"):
        f = dict(price_percentile_60d=D(".95"), average_volume_20d=D(1000), observation=dict(
            volume_shares=D(3000), listed_shares=shares, volume_scope=scope, volume_unit="shares"))
        return evaluate(f, dict(quantity=held), dict(price_percentile_min=".9", volume_ratio_min="2.5", turnover_fraction_min=".2"))

    def test_exit_and_buy_veto_are_not_a_vote(self):
        self.assertEqual(self.evaluate()["action"], "FORCE_EXIT")
        self.assertEqual(self.evaluate(held=0)["action"], "BLOCK_ENTRY")

    def test_turnover_is_strictly_greater_than_twenty_percent(self):
        self.assertEqual(self.evaluate(shares=15000)["action"], "NONE")

    def test_oddlot_volume_and_missing_denominator_never_substitute(self):
        self.assertEqual(self.evaluate(scope="ODDLOT_ONLY")["status"], "MISSING_DATA")
        self.assertEqual(self.evaluate(shares=None)["status"], "MISSING_DATA")
