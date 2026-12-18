import unittest
from opportunity_flow.adaptive_shadow import market_state, levels, plan, decision, estimate
from opportunity_flow.common import policy
from research.rolling_trade.adaptive import qualifies, simulate


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.bars = [dict(open=80, low=79, high=87, close=80) for _ in range(41)]
        self.p = policy()

    def test_market_alignment(self):
        self.assertEqual(market_state(range(21), [.51]*5), 'BULL')
        self.assertEqual(market_state(range(21), [.49]*5), 'MIXED')
        self.assertEqual(market_state(range(21, 0, -1), [.4]*5), 'BEAR')
        self.assertEqual(market_state([], []), 'UNKNOWN')

    def test_volatility_support_reach_and_rounding(self):
        a = levels(self.bars, 80, .1, 2)
        b = levels(self.bars, 80, .1, 3)
        self.assertLess(b[0], a[0])
        self.assertEqual(a[1:], (87, 1))
        self.assertIsNone(levels(self.bars[:-1], 80, .1, 3))
        low = [dict(b, high=81) for b in self.bars]
        self.assertLess(levels(low, 80, .1, 2)[1], a[1])

    def test_mature_only_and_day_weighting(self):
        data = [(i, .01) for i in range(8)]*3
        self.assertIsNone(estimate(data, 11, 900)['ev'])
        self.assertEqual(estimate(data+[(8, -1)]*50, 12, 900)['ev'], 9)
        self.assertEqual(estimate(data+[(7, .01)]*50, 12, 900)['ev'], 9)
        self.assertIsNone(estimate(data, 80, 900)['ev'])

    def test_shadow_never_overrides_cost_or_market(self):
        e = plan(self.bars, 80, 79.9, 2, self.p)
        self.assertLessEqual(e['modeled_loss_twd'], 50)
        self.assertLessEqual(e['invested_twd'], 1000)
        past = [(i, .02) for i in range(8)]*3
        self.assertTrue(decision('BULL', e, self.p, past, 12)['reviewable'])
        for state, row, h in [('BEAR', e, past), ('BULL', dict(e, reward_risk=1), past),
                              ('BULL', e, []), ('BULL', e, [(i, -.01) for i in range(8)]*3)]:
            self.assertFalse(decision(state, row, self.p, h, 12)['reviewable'])

    def test_concentration_and_no_ev_ranking(self):
        rows = [dict(day='a', symbol=str(i), reward_risk=i, ev=10-i,
                     invested_twd=900, net=5, stress=2, exit_day='a') for i in range(4)]
        metrics, chosen = simulate(rows, ['a'], {}, self.p)
        self.assertEqual([r['symbol'] for r in chosen], ['3', '2'])
        self.assertEqual(metrics['net'], 10)

    def test_single_good_month_is_insufficient(self):
        self.assertFalse(qualifies(dict(trades=25, monthly={'a':90, 'b':0},
                                        stress=70, drawdown_pct=1)))
