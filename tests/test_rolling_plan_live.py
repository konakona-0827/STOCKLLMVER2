"""The experimental route still obeys the existing live numeric gates."""
from copy import deepcopy
from datetime import date,timedelta
import json
from pathlib import Path
import tempfile
import unittest

from opportunity_flow.common import policy
from opportunity_flow.rolling_plan import load,guard,routes,applies
from opportunity_flow.engine import build


ROOT=Path(__file__).resolve().parents[1]


def history():
    return [dict(symbol='1111',exchange='TWSE',date=(date(2026,10,8)+timedelta(days=i)).isoformat(),
        open=100.,close=100.,high=102.,low=98.,volume=2_000_000,turnover_twd=200_000_000.,
        retrieved_at=(date(2026,10,8)+timedelta(days=i)).isoformat()+'T18:00:00+08:00',
        source_sha256='a'*64,source='SYNTHETIC_TEST',price_basis='SYNTHETIC_TEST') for i in range(60)]


class RollingLivePlanTests(unittest.TestCase):
    def setUp(self):
        self.cfg=load(ROOT);self.p=policy();self.p['minimum_commission_twd']=1
        self.bars=history();self.quote=dict(symbol='1111',exchange='TWSE',quote_status='LIVE',is_trial=False,
            source='CAPITAL_SKCOM',source_market_number=5,quote_basis='capital_intraday_odd_lot',
            quote_timestamp='2026-12-07T10:00:00+08:00',bid=100.,ask=100.,last_price=100.,low=99.,high=101.)

    def test_missing_account_activation_is_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:self.assertIsNone(load(tmp))

    def test_revision_only_applies_to_the_tested_s05_family(self):
        self.assertTrue(applies(self.cfg,dict(selected_skill='S05')))
        self.assertFalse(applies(self.cfg,dict(selected_skill='S04')))

    def test_4577_style_extension_is_blocked_before_model_research(self):
        h=deepcopy(self.bars);h[-6]['close']=70
        self.assertIn('ROLLING_FIVE_DAY_OVEREXTENSION',guard(self.cfg,h,self.quote))
        late=dict(self.quote,ask=105)
        self.assertIn('ROLLING_ENTRY_EXTENSION_OUTSIDE_BAND',guard(self.cfg,self.bars,late))

    def test_prior_low_and_already_breached_stop_are_explicit(self):
        self.assertIn('ROLLING_BELOW_PRIOR_COMPLETED_LOW',guard(self.cfg,self.bars,dict(self.quote,ask=97)))
        r=routes(self.cfg,self.bars,dict(atr14=4),dict(self.quote,low=95),self.p,dict(available_cash_twd=1000))[0]
        self.assertIn('ROLLING_STOP_ALREADY_BREACHED_THIS_SESSION',r['blockers'])

    def test_fixed_levels_keep_original_fee_risk_and_funding_limits(self):
        r=routes(self.cfg,self.bars,dict(atr14=4),self.quote,self.p,
                 dict(available_cash_twd=1000,minimum_fee_reserve_twd=20))[0]
        self.assertTrue(r['eligible'],r['blockers'])
        self.assertEqual((r["stop"]["price"],r["target"]["price"]),(96.5,108.))
        self.assertLessEqual(r['economics']['modeled_loss_twd'],50)
        self.assertGreaterEqual(r['economics']['net_profit_twd'],50)
        self.assertGreaterEqual(r['economics']['reward_risk'],1.5)
        self.assertLessEqual(r['economics']['invested_twd'],1000)
        self.assertTrue(r['requires_resistance_and_horizon_review'])

    def test_actual_spread_can_reject_the_modeled_two_to_one_plan(self):
        r=routes(self.cfg,self.bars,dict(atr14=4),dict(self.quote,bid=99.5),self.p,
                 dict(available_cash_twd=1000,minimum_fee_reserve_twd=20))[0]
        self.assertIn('REWARD_RISK_BELOW_FLOOR',r['blockers'])
        self.assertFalse(r['eligible'])

    def test_revision_reaches_real_research_packet_without_authorizing_an_order(self):
        ds=dict(grouped={'1111':self.bars},errors={'1111':[]},sessions=[b['date'] for b in self.bars],
                manifest=dict(end='2026-12-06',calendar_verified_through='2026-12-06'))
        account=dict(source='LIVE_ACCOUNT_CONTEXT',account_identity='ISOLATED_TEST',available_cash_twd=1000,
            held_qty=0,minimum_fee_reserve_twd=20,rolling_plan=self.cfg,
            modular_strategy=dict(action='BUY',selected_skill='S05',position_ratio='0.20',
                version='TEST',latest_completed_bar='2026-12-06'))
        result=build('1111',ds,'2026-12-07T10:00:00+08:00',self.p,self.quote,account=account)
        blocked = build('1111', ds, '2026-12-07T10:00:00+08:00', self.p,
                        dict(self.quote, bid=99.5), account=account)
        self.assertEqual(blocked['state'], 'ECONOMIC_BLOCKED')
        self.assertEqual(blocked['packet']['selected_routes'], [])
        self.assertTrue(blocked['s05_shadow']['reviewable'])
        self.assertNotIn('s05_shadow', blocked['packet'])
        self.assertNotIn('route_id', blocked['s05_shadow'])
        self.assertEqual(blocked['s05_shadow']['economics']['stop'], 97)
        self.assertEqual(result['state'],'REVIEW_PENDING',result['reasons'])
        self.assertEqual(result['packet']['decision_scope'],'RESEARCH_ONLY_NOT_ORDER_PERMISSION')
        self.assertEqual(result['packet']['evidence'][2]['facts'][0]['plan_revision'],self.cfg['version'])


if __name__=='__main__':unittest.main()
