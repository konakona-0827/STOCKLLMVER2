"""Changing priorities, restarts and quote failures must not starve discovery."""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
import unittest
import sys
import tempfile
from unittest.mock import Mock, patch

from opportunity_flow.common import read, stamp
from opportunity_flow.quote_rotation import SymbolRotation, retained_quotes
from opportunity_flow.live import LiveCoordinator
from capital_multi_quote import MultiCapitalMarket
from execution.broker_runtime import BrokerRuntime
import test_flow_execution_bridge as fixtures


def quote(symbol='2338'):
    return dict(symbol=symbol, exchange='TWSE', source='CAPITAL_SKCOM', source_market_number=5,
                quote_status='LIVE', is_trial=False, quote_basis='capital_intraday_odd_lot',
                quote_timestamp='2026-11-30T10:00:00+08:00', last_price=35, bid=34.95, ask=35, low=34)


class RotationTests(unittest.TestCase):
    def test_ready_majority_does_not_starve_other_stocks_across_restarts(self):
        symbols=[str(4000+i) for i in range(37)]
        saved=None;seen=set()
        for i in range(12):
            queue=SymbolRotation(symbols,'same-day',saved)
            rows=[dict(symbol=s,state='RESEARCH_READY' if n<20 else 'MODULAR_STRATEGY_WAIT')
                  for n,s in enumerate(symbols)]
            # Input order changes, while the identity and last attempt survive.
            if i%2:rows.reverse()
            names=queue.select(rows,10)
            self.assertEqual(len(names),10);self.assertEqual(len(set(names)),10)
            seen.update(names)
            queue.record(names,{},'2026-11-30T10:00:00+08:00')
            saved=queue.export()
        self.assertEqual(seen,set(symbols))
        self.assertEqual(queue.coverage('2026-11-30T10:00:00+08:00')['never_attempted'],0)
        self.assertEqual(queue.coverage('2026-11-30T10:00:00+08:00')['valid_seen_symbols'],0)

    def test_priority_membership_changes_preserve_stock_identity(self):
        symbols=[str(4000+i) for i in range(29)];queue=SymbolRotation(symbols,'day');seen=set()
        for n in range(15):
            rows=[dict(symbol=s,state='RESEARCH_READY' if (i+n)%3==0 else 'REVIEW_PENDING',
                       packet={'selected_routes':['plan']} if (i+n)%4==0 else {}) for i,s in enumerate(symbols)]
            selected=queue.select(rows,7);seen.update(selected)
            queue.record(selected,{},'2026-11-30T10:00:00+08:00')
            queue=SymbolRotation(list(symbols),'day',queue.export())
        self.assertEqual(seen,set(symbols))

    def test_single_slot_and_corrupt_or_previous_day_state_are_safe(self):
        queue=SymbolRotation(['4000','4001','4002'],'day',{'schema_version':2,'key':'day','sequence':False})
        seen=[]
        for _ in range(3):
            selected=queue.select([dict(symbol='4000',state='RESEARCH_READY')],1)
            seen.extend(selected);queue.record(selected,{},'2026-11-30T10:00:00+08:00')
        self.assertEqual(seen,['4000','4001','4002'])
        self.assertFalse(SymbolRotation(queue.symbols,'tomorrow',queue.export()).attempts)
        self.assertFalse(SymbolRotation(queue.symbols,'day',[]).attempts)

    def test_received_invalid_quote_counts_attempt_not_valid_coverage(self):
        queue=SymbolRotation(['2338','3034'],'day')
        queue.record(['2338'],{'2338':dict(quote(),is_trial=True)},'2026-11-30T10:00:05+08:00')
        self.assertEqual(queue.coverage('2026-11-30T10:00:05+08:00')['attempted_symbols'],1)
        self.assertFalse(queue.valid_at)
        queue.record(['2338'],{'2338':quote()},'2026-11-30T10:00:06+08:00')
        self.assertEqual(len(queue.valid_at),1)

    def test_cache_expires_and_current_failure_replaces_prior_success(self):
        old={'2338':quote(),'3034':quote('3034')}
        self.assertEqual(len(retained_quotes(old,{},['2338'],'2026-11-30T10:00:30+08:00')),1)
        self.assertEqual(retained_quotes(old,{},['2338'],'2026-11-30T10:01:01+08:00'),{})
        failed={'2338':dict(quote(),quote_status='UNAVAILABLE')}
        self.assertEqual(retained_quotes(old,failed,['2338'],'2026-11-30T10:00:30+08:00'),failed)


class CoordinatorRotationTests(unittest.TestCase):
    def test_priority_churn_and_restart_visit_all_and_do_not_dispatch(self):
        case=fixtures.BridgeTests('test_approved_research_reaches_existing_interface_without_chasing')
        case.setUp();self.addCleanup(case.doCleanups)
        symbols=[str(4000+i) for i in range(29)];runtime=case.runtime
        runtime.modular_strategy=SimpleNamespace(version='v1',watchlist=symbols,
            selection={'quote_batch_size':10},status={},refresh_candidates=Mock())
        state=case.root/'fair-rotation'
        with patch('opportunity_flow.company_events.current_events',return_value={}), \
             patch('opportunity_flow.company_events.for_symbols',return_value={}), \
             patch('opportunity_flow.live.datetime') as clock:
            clock.now.return_value=case.now
            seen=set()
            for i in range(8):
                coordinator=LiveCoordinator('unused',state,case.p,runtime=runtime)
                previous={'candidates':[dict(symbol=s,state='RESEARCH_READY' if (n+i)%3 else 'MODULAR_STRATEGY_WAIT')
                                        for n,s in enumerate(symbols)]}
                try:
                    coordinator.pulse(case.ds,previous)
                    saved=read(state/'candidate_rotation.json');seen.update(saved['selected'])
                    self.assertEqual(saved['schema_version'],2)
                    self.assertFalse(coordinator.future)
                finally:coordinator.close()
        self.assertEqual(seen,set(symbols));self.assertEqual(runtime.sent,[])


class PersistentQuoteTests(unittest.TestCase):
    def test_broker_owner_keeps_the_same_monitor_and_reply_during_market_rotation(self):
        markets=[]
        class Market:
            def __init__(self,*args,**kwargs):
                self.entered=False;self.subscribed=();self.leave_monitor=Mock();self.closed=False
                markets.append(self)
            def event(self,*args):pass
            def fetch_batch(self,symbols,timeout):
                if not self.flow_keep_monitor:raise AssertionError('FLOW must retain the monitor')
                self.entered=True;self.subscribed=symbols
                return {s:{'price':1} for s in symbols},{}
            def close(self):self.closed=True
        session=SimpleNamespace(connect=Mock(),ensure_ready=Mock(),close=Mock())
        com=SimpleNamespace(CoInitialize=Mock(),CoUninitialize=Mock())
        with tempfile.TemporaryDirectory() as root,patch.dict(sys.modules,{'comtypes':com}), \
             patch('execution.broker_runtime.build_live_readonly_session_from_project',return_value=session), \
             patch('capital_multi_quote.MultiCapitalMarket',Market):
            runtime=BrokerRuntime(root)
            try:
                for symbol,market in [('2338',5),('6199',6),('3034',5)]:
                    found,errors=runtime.fetch_quotes_with_markets([symbol],{symbol:market},Mock(),lambda:False)
                    self.assertIn(symbol,found);self.assertFalse(errors)
            finally:runtime.shutdown()
        self.assertEqual(len(markets),1);markets[0].leave_monitor.assert_not_called()
        session.ensure_ready.assert_not_called();session.connect.assert_called_once()
        self.assertTrue(markets[0].closed);com.CoUninitialize.assert_called_once()

    def market(self):
        market=MultiCapitalMarket(Mock());market.flow_keep_monitor=True
        market.connect=Mock();market.objects={'SKQuoteLib':Mock()}
        market.objects['SKQuoteLib'].SKQuoteLib_CancelRequestStocks.return_value=0
        market.objects['SKQuoteLib'].SKQuoteLib_CancelRequestTicks.return_value=0
        market.leave_monitor=Mock(return_value=0)
        return market

    def test_rotations_cancel_old_pages_without_monitor_or_sink_churn(self):
        market=self.market();sdk=market.objects['SKQuoteLib']
        def fetched(names,**kwargs):
            self.assertFalse(market.subscribed)
            market.subscribed=names;market.subscription_market=5
            market.active_tick_symbols=set(names)
            return {s:{'price':1} for s in names},{}
        market._fetch_one_batch=Mock(side_effect=fetched)
        for i in range(30):
            quotes,errors=market.fetch_batch([str(4000+i*2),str(4001+i*2)])
            self.assertEqual(len(quotes),2);self.assertFalse(errors)
            self.assertFalse(market.active_tick_symbols)
        self.assertEqual(sdk.SKQuoteLib_CancelRequestStocks.call_count,29)
        self.assertEqual(sdk.SKQuoteLib_CancelRequestTicks.call_count,60)
        market.leave_monitor.assert_not_called()

    def test_unconfirmed_cancellation_preserves_old_state_and_blocks_new_page(self):
        market=self.market();market.subscribed=('2338',);market.subscription_market=5
        market.objects['SKQuoteLib'].SKQuoteLib_CancelRequestStocks.return_value=9999
        market._fetch_one_batch=Mock()
        with self.assertRaisesRegex(RuntimeError,'STOCK_UNSUBSCRIBE_FAILED'):
            market.fetch_batch(['3034'])
        self.assertEqual(market.subscribed,('2338',));market._fetch_one_batch.assert_not_called()

    def test_tick_cancellation_failure_cannot_silently_release_capacity(self):
        market=self.market();market.active_tick_symbols={'2338'}
        market.objects['SKQuoteLib'].SKQuoteLib_CancelRequestTicks.return_value=9999
        with self.assertRaisesRegex(RuntimeError,'TICK_UNSUBSCRIBE_FAILED'):market.cancel_tick_subscriptions()
        self.assertEqual(market.active_tick_symbols,{'2338'})
