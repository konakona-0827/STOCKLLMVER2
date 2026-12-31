import unittest

from opportunity_flow.common import policy
from opportunity_flow.rotation import choose, exit_step, position, ranks, snapshot
from research.rolling_trade.rotation_study import simulate, stable


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(symbol='A', sector='x', rs=.98, excess=.2, peer_excess=.1,
                        sector_excess=.1, sector_rank=.9, flow=.03, positive_days=4,
                        trust=.01, foreign=.02, close=80, ma20=75, ma5=79, ret5=-.02,
                        breakout=False, reclaim=True, rising=True, atr=2, rules=('rotation',))
        self.p = policy()

    def test_percentile_ties(self):
        self.assertEqual(ranks({'a':1, 'b':1, 'c':3,'d':4}),
                         {'a':.25,'b':.25,'c':.625,'d':.875})

    def test_regimes_and_missing_flow(self):
        self.assertTrue(choose(self.row,'MIXED','rotation'))
        self.assertTrue(choose(self.row,'BEAR','rotation'))
        self.assertFalse(choose(self.row,'BEAR','defensive'))
        self.assertFalse(choose(self.row,'BULL','rotation'))
        self.assertFalse(choose(dict(self.row, flow=None),'MIXED','flow'))
        self.assertFalse(choose(dict(self.row, peer_excess=-.01),'BULL','sector'))

    def test_five_completed_reports(self):
        bars = [{s:dict(close=80, high=82, low=79, volume=2_000_000, turnover_twd=200_000_000)
                 for s in 'ABC'} for _ in range(21)]
        data = [{'A':(100,100,100,300)} for _ in range(5)]
        rows = list(snapshot(bars,[100]*21,dict.fromkeys('ABC','x'),data,self.p))
        self.assertAlmostEqual(rows[0]['flow'], .00015)
        self.assertIsNone(rows[1]['flow'])
        with self.assertRaises(ValueError):
            list(snapshot(bars,[100]*21,{},data[:-1],self.p))

    def test_trail_effective_next_session(self):
        pos = dict(self.row, **position(self.row,80,self.p))
        self.assertLessEqual(pos['risk'],50)
        self.assertIsNone(exit_step(pos,dict(open=80, low=79, high=88),1,5,True))
        self.assertEqual(pos['stop'],85)
        self.assertEqual(exit_step(pos,dict(open=81, low=78, high=90),2,5,True),(81,'GAP'))

    def test_earlier_stop_precedes_high_and_expiry(self):
        pos = dict(self.row, **position(self.row,80,self.p))
        self.assertEqual(exit_step(pos,dict(open=80, low=76, high=90),3,3,True),(77,'STOP'))

    def test_common_calendar_and_concentration(self):
        days = list(range(5))
        days = [str(i) for i in days]
        quotes = dict.fromkeys(days,dict.fromkeys('AB',dict(open=80, low=79, high=81, close=80)))
        daily = {d:[self.row,dict(self.row, symbol='B')] for d in days}
        args = quotes,daily,days,'rotation',3,True,self.p
        a, ledger = simulate(*args)
        self.assertEqual(a['n'],1)
        self.assertEqual(ledger[0]['age'],3)
        self.assertLess(a['net'],0)
        self.assertEqual(simulate(*args,common=True)[0]['n'],0)

    def test_reject_one_symbol_dependency(self):
        self.assertFalse(stable(dict(n=30,net=50,dd=1,stress=20,without_best=-1,monthly={'m':50})))

    def test_mixed_portfolio_bound(self):
        from research.rolling_trade.rotation_study import blend_checks
        train = dict.fromkeys(['a','b'], dict(qualified=True, stress=2))
        test = dict(a=dict(monthly=dict(aug=2,oct=-3),stress=-4),
                    b=dict(monthly=dict(aug=-5,oct=3),stress=-5))
        result = blend_checks(train,test)
        self.assertEqual(result['pair_upper'], -1)
        self.assertTrue(result['cannot_be_positive_each_month'])
        self.assertEqual(result['equal_survivors'],dict(aug=-1.5,oct=0))
