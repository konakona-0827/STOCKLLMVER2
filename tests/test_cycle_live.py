from datetime import date, timedelta
from unittest.mock import patch
import unittest

from opportunity_flow.common import policy, stamp
from opportunity_flow.cycle import growth, allocation, cost_proxy, regime, size
from opportunity_flow.cycle_live import members, routes, screen
from opportunity_flow.modular_strategy import LiveStrategy
from opportunity_flow.pipeline import run_cycle
from research.rolling_trade.cycle_study import schedule_for
from test_opportunity_flow import FakeRunner
import test_modular_strategy_live as fixtures


class CycleTests(unittest.TestCase):
    def test_regime_and_caps(self):
        self.assertEqual(regime(list(range(1,62))), 'BULL')
        self.assertEqual(regime(list(range(61,0,-1))), 'BEAR')
        self.assertEqual(regime([100]*61), 'MIXED')
        self.assertEqual([allocation(s,'pilot') for s in ('BULL','MIXED','BEAR')],[1,0,0])
        self.assertEqual(len(members()),112)

    def test_publication_and_missing_cost(self):
        records=[dict(revenue_year=y,revenue_month=m,revenue=y-2024,create_time='')
                 for y in (2025,2026) for m in (1,2,3)]
        self.assertEqual(growth(records,'2026-05-04'),1)
        self.assertIsNone(growth(records,'2026-05-04',True))
        records[-1]['create_time']='2026-05-06'
        self.assertIsNone(growth(records,'2026-05-04'))
        bars=[dict(low=99, high=101, volume=10, turnover_twd=1000)]*20
        self.assertEqual(cost_proxy(bars,[1]*20),100)
        self.assertIsNone(cost_proxy(bars,[1]*19+[None]))

    def test_walk_excludes_selection_day(self):
        rows=[dict(exit='2025-12-01',symbol=str(i),net=10,stress=5) for i in range(11)]
        rows.append(dict(exit='2026-01-05',symbol='z',net=100,stress=90))
        self.assertEqual(schedule_for('2026-01-05',['2025-12-01'],{'pilot_20':rows}),'cash')

    def test_no_replan_or_low_breach(self):
        p=dict(policy(),holding_sessions=20)
        r=dict(atr=2,close=100,prior_low=97,move=.12,asof='2026-12-17')
        q=dict(ask=100,bid=99.9,low=99)
        a=dict(available_cash_twd=10000)
        self.assertTrue(routes(r,q,p,a))
        self.assertFalse(routes(r,dict(q,low=97),p,a))
        self.assertFalse(routes(r,q,p,dict(a,order_replan={'remaining_quantity':1})))

    def test_bear_uses_no_income_or_institution_requests(self):
        days=[(date(2026,12,18)-timedelta(days=i)).isoformat() for i in range(61,0,-1)]
        ds=dict(sessions=days,manifest=dict(end=days[-1]))
        def source(dataset,symbol,start,end):
            self.assertEqual(symbol,'TAIEX')
            return [dict(date=d,close=200-i) for i,d in enumerate(days)]
        at=stamp('2026-12-18T09:01:00+08:00')
        info, candidates=screen(ds,at,policy(),source)
        self.assertEqual((info['state'],candidates),('BEAR',{}))
        with self.assertRaises(ValueError):
            screen(ds,at,policy(),lambda *args: [])

    def test_live_adapter_to_isolated_handoff(self):
        f=fixtures.ModularLiveTests('test_entry_preserves_cap_both_approvals_and_original_executor')
        f.setUp()
        self.addCleanup(f.doCleanups)
        case=f.case
        strategy=LiveStrategy(f.strategy.path, cycle_live=True)
        q=f.fixture_quote
        price=q['ask']
        row=dict(symbol='1111',close=price,atr=price*.02,prior_low=price*.96,
                 move=.14,asof=case.ds['grouped']['1111'][-1]['date'],term=20,state='BULL')
        with patch.object(strategy.cycle,'poll',return_value=({'state':'BULL'},{'1111':row})):
            strategy.refresh_candidates(case.ds,case.now,case.p)
        with patch.object(strategy.engine.modules['S06'],'evaluate',return_value=dict(action='NONE',status='OK')):
            gate=strategy.entry('1111',case.ds,q,case.now,0)
        self.assertEqual(gate['selected_skill'],'CYCLE20')
        case.context['modular_strategy']=case.runtime.context['modular_strategy']=gate
        case.p['holding_sessions']=20
        case.runtime.p=case.p
        case.runtime.quote=q
        result=run_cycle(case.ds,case.at,case.p,case.root/'pilot',quotes={('TWSE','1111'):q},
            events=case.runtime.disclosures,use_llm=True,runner=FakeRunner(),account_context={'1111':case.context})
        c=next(x for x in result['candidates'] if x['symbol']=='1111')
        self.assertEqual(c['state'],'RESEARCH_READY',c.get('reasons'))
        outcome=case.bridge.step(result,case.ds,case.now)
        self.assertFalse(outcome['blocked'],outcome)
        order=case.runtime.sent[0]['recommendations'][0]
        self.assertEqual(order['holding_days'],20)
        self.assertLessEqual(order['suggested_price']*order['suggested_qty'],1000)


class CycleSlotSleeveTests(unittest.TestCase):
    def test_0050_sleeve_does_not_occupy_the_cycle_slot(self):
        from types import SimpleNamespace
        from opportunity_flow.legacy_runtime import LegacyRuntime
        taken = LegacyRuntime.cycle_slot_taken
        with_sleeve = SimpleNamespace(etf_trend_sleeve=object())
        self.assertFalse(taken(with_sleeve, {'0050': 70}, {'0050'}))
        self.assertTrue(taken(with_sleeve, {'0050': 70, '2330': 1}, set()))
        self.assertTrue(taken(with_sleeve, {}, {'2330'}))
        without = SimpleNamespace(etf_trend_sleeve=None)
        self.assertTrue(taken(without, {'0050': 70}, set()))
