import unittest
from opportunity_flow.common import policy
from opportunity_flow.engine import economics
from research.rolling_trade.s05_validation import outcome, portfolio


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.p = policy()
        self.route = dict(economics=economics(100, 97, 108, 9, .1, self.p))
        self.bar = dict(date='d1', open=100, high=101, low=99, close=100)

    def test_no_future_or_missing_exit(self):
        self.assertEqual(outcome(self.route, [self.bar], .1, self.p)['status'], 'IMMATURE')
        self.assertEqual(outcome(self.route, [None], .1, self.p)['status'], 'GAP')

    def test_same_costs_and_ambiguous_bar(self):
        bar = dict(self.bar, low=96, high=109)
        result = outcome(self.route, [bar], .1, self.p)
        self.assertEqual(result['status'], 'BOTH_STOP_FIRST')
        self.assertEqual(result['net'], -self.route['economics']['modeled_loss_twd'])
        gain = outcome(self.route, [dict(bar, low=99)], .1, self.p)
        self.assertEqual(gain['net'], self.route['economics']['net_profit_twd'])

    def test_gap_loss_can_exceed_risk_limit(self):
        bar = dict(self.bar, open=90, low=89)
        result = outcome(self.route, [self.bar, bar], .1, self.p)
        self.assertEqual(result['status'], 'GAP_STOP')
        self.assertLess(result['net'], -50)

    def test_no_intraday_reuse_or_duplicate(self):
        row = dict(day='01', symbol='a', eligible=True, invested_twd=900,
                   status='TIME', exit_day='02', net=0)
        other = dict(row, symbol='b', day='02')
        third = dict(row, symbol='c', day='03')
        self.assertEqual(portfolio([row, other, third], 1000), [row, third])
        self.assertEqual(portfolio([row, row], 10000), [row])
