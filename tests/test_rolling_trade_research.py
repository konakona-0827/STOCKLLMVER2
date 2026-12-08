"""Economic/temporal invariants of research replay; no market or account access."""
from copy import deepcopy
from dataclasses import replace
from datetime import date,timedelta
import unittest

from research.rolling_trade.policy import (Profile,build_plan,commission,eligible,
    features,legal_price,net_sale,tax)
from research.rolling_trade.replay import (choose_rolling,exit_event,make_position,
    simulate,single_outcome,stable_choices,simulate_quotes)


def bars(count=35):
    return [dict(date=(date(2026,10,1)+timedelta(days=i)).isoformat(),
        open=100.,high=102.,low=98.,close=100.,volume=2_000_000,
        turnover_twd=200_000_000.,retrieved_at=(date(2026,10,1)+timedelta(days=i)).isoformat()+'T18:00:00+08:00')
        for i in range(count)]


def position(profile=None):
    profile=profile or Profile('test',trail_fraction=0)
    return make_position(dict(entry=100.,stop=95.,target=110.,qty=5,buy_cost=501),
                         profile,'2330','2026-12-01',0)


class ReplayTests(unittest.TestCase):
    def test_no_same_day_exit_even_if_stop_and_target_both_hit(self):
        self.assertIsNone(exit_event(position(),dict(open=90,low=80,high=120),0))

    def test_gap_stop_uses_worse_open_instead_of_original_stop(self):
        outcome=exit_event(position(),dict(open=90,low=89,high=94),1,slippage=0)
        self.assertEqual((outcome['price'],outcome['reason']),(90,'GAP_BELOW_STOP'))

    def test_both_touched_is_not_cherry_picked_as_profit(self):
        outcome=exit_event(position(),dict(open=100,low=94,high=111),1,slippage=0)
        self.assertTrue(outcome['ambiguity']);self.assertEqual(outcome['price'],95)

    def test_trailing_uses_prior_peak_not_same_bar_high(self):
        p=position(Profile('trail',trail_fraction=.02,trail_activation=.03))
        self.assertIsNone(exit_event(p,dict(open=100,low=99,high=109),1))
        p['peak']=109
        event=exit_event(p,dict(open=108,low=106,high=109),2,slippage=0)
        self.assertEqual(event['reason'],'TRAILING_STOP')

    def test_fees_can_turn_positive_price_difference_into_loss(self):
        self.assertAlmostEqual(net_sale(36.35,19)-(36.25*19+commission(36.25*19)),-3.1)
        self.assertEqual(commission(844.5),1);self.assertEqual(tax(844.5),3)

    def test_legal_ticks_always_round_in_requested_direction(self):
        for p in [9.999,10.001,49.999,50.001,99.999,100.001,499.99,1000.01]:
            self.assertLessEqual(legal_price(p),p+1e-8)
            self.assertGreaterEqual(legal_price(p,True),p-1e-8)

    def test_selection_cannot_read_today_or_future_equity(self):
        runs={'a':dict(curve=[dict(day='2026-12-01',equity=10000),dict(day='2026-12-02',equity=10010),dict(day='2026-12-03',equity=-999999)]),
              'b':dict(curve=[dict(day='2026-12-01',equity=10000),dict(day='2026-12-02',equity=9990),dict(day='2026-12-03',equity=999999)])}
        self.assertEqual(choose_rolling('2026-12-03',runs,'b')['profile'],'a')
        self.assertEqual(choose_rolling('2026-12-02',runs,'b')['profile'],'b')

    def test_regime_blocks_entry_before_daily_low_is_known(self):
        f=features(bars());p=Profile('pool',family='pool',minimum_gap=-1)
        self.assertIn('OPEN_BELOW_PRIOR_LOW',eligible(p,f,97,True))

    def test_fixed_trade_risk_and_cash_constraints_hold(self):
        h=bars();p=Profile('pool',family='pool',require_prior_low=False)
        plan,reasons=build_plan(p,h,100,True)
        self.assertEqual(reasons,[])
        self.assertLessEqual(plan['buy_cost'],1000)
        self.assertLessEqual(plan['planned_net_downside'],50)
        self.assertGreaterEqual(plan['reward_risk'],1.3)

    def test_missing_path_is_unscorable_not_success(self):
        p=Profile('p');plan=dict(entry=100,stop=95,target=110,qty=5,buy_cost=501)
        bs=[dict(date='2026-12-01',open=100,low=99,high=101,close=100),
            dict(date='2026-12-03',open=115,low=111,high=116,close=115)]
        result=single_outcome('2330','2026-12-01',plan,p,bs,['2026-12-01','2026-12-02','2026-12-03'])
        self.assertEqual(result['status'],'UNSCORABLE_MISSING_PATH')

    def test_horizon_end_marks_are_not_closed_trade_wins(self):
        p=Profile('p');plan=dict(entry=100,stop=95,target=110,qty=5,buy_cost=501)
        bs=[dict(date='2026-12-01',open=100,low=99,high=101,close=100)]
        self.assertEqual(single_outcome('2330','2026-12-01',plan,p,bs,['2026-12-01'])['status'],'OPEN_CENSORED_MARK')

    def test_stable_controller_does_not_chase_one_day_winner(self):
        days=['2026-12-01','2026-12-02','2026-12-03']
        runs={'default':dict(capital=10000,curve=[dict(day=d,equity=10000) for d in days]),
              'lucky':dict(capital=10000,curve=[dict(day=d,equity=11000) for d in days])}
        picks=stable_choices(days,runs,'default',minimum_days=3)
        self.assertTrue(all(x['profile']=='default' for x in picks.values()))

    def test_quote_replay_does_not_buy_at_daily_open_or_sell_same_day(self):
        h=bars(33);days=[b['date'] for b in h[-2:]]
        p=Profile('pool',family='pool',require_prior_low=False)
        qs=[dict(symbol='2330',at=days[0]+'T10:00:00+08:00',received_at=days[0]+'T10:00:02+08:00',bid=100,ask=100.5),
            dict(symbol='2330',at=days[0]+'T10:05:00+08:00',received_at=days[0]+'T10:05:02+08:00',bid=80,ask=81),
            dict(symbol='2330',at=days[1]+'T09:01:00+08:00',received_at=days[1]+'T09:01:02+08:00',bid=79,ask=80)]
        r=simulate_quotes({'2330':h},days,{d:{'2330'} for d in days},qs,{d:p for d in days})
        self.assertGreaterEqual(r['entries'][0]['entry'],100.5)
        self.assertEqual(r['trades'][0]['exit_day'],days[1])
        self.assertLess(r['trades'][0]['exit'],80)

    def test_portfolio_respects_slots_cash_and_settlement(self):
        h=bars(35);dates=[b['date'] for b in h[-4:]]
        book={str(2300+i):deepcopy(h) for i in range(8)}
        # Force stop-outs on the second session and test that unsettled proceeds
        # do not finance immediate replacement orders below the cash reserve.
        for bs in book.values():
            bs[-3].update(open=94.,low=93.,high=95.,close=94.)
        p=Profile('test',family='pool',require_prior_low=False,minimum_gap=-1)
        pools={d:set(book) for d in dates}
        result=simulate(book,dates,pools,{d:p for d in dates},capital=7000,cash_reserve=5000,maximum_positions=3)
        self.assertTrue(result['entries'])
        self.assertTrue(all(row['cash']>=5000-1e-8 for row in result['curve']))
        self.assertTrue(all(row['holdings']<=3 for row in result['curve']))
        self.assertGreater(result['blocked'].get('CASH_RESERVE_OR_UNSETTLED_PROCEEDS',0),0)


if __name__=='__main__':unittest.main()
