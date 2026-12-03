"""Exercise day rollover and persistence of quote and position failures."""
from datetime import datetime, timedelta
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from time import monotonic

from capital_multi_quote import MultiCapitalMarket
from execution.broker_runtime import BrokerRuntime, QuoteFeedError
import test_flow_execution_bridge as fixtures


class OvernightQuoteTests(unittest.TestCase):
    def setUp(self):
        self.before = datetime.fromisoformat('2026-12-02T13:20:00+08:00')
        self.after = datetime.fromisoformat('2026-12-03T09:10:00+08:00')
        self.now = self.before
        self.sdk = Mock()
        self.sdk.SKQuoteLib_EnterMonitorLONG.return_value = 0
        self.sdk.SKQuoteLib_LeaveMonitor.return_value = 0
        self.sdk.SKQuoteLib_IsConnected.return_value = 1
        self.session = SimpleNamespace(connect=Mock(), close=Mock(),
            ensure_ready=Mock(return_value=SimpleNamespace(ready=True, action='READY', reply_state=1)))
        market_instances = self.markets = []
        sdk = self.sdk

        class Market(MultiCapitalMarket):
            def __init__(owner, *args, **kwargs):
                super().__init__(*args, **kwargs)
                owner.objects = {'SKQuoteLib': sdk}
                owner.wait = Mock(return_value=True)
                owner.quote_connection_status = Mock(return_value={})
                market_instances.append(owner)

            def _fetch_one_batch(owner, names, **kwargs):
                owner.subscribed = names
                owner.subscription_market = owner.oddlot_market_no
                stamp = self.now.isoformat()
                return {s: {'symbol': s, 'quote_timestamp': stamp} for s in names}, {}

        self.sdk.SKQuoteLib_CancelRequestStocks.return_value = 0
        self.enterContext(patch.dict(sys.modules, {'comtypes': SimpleNamespace(CoInitialize=Mock(), CoUninitialize=Mock())}))
        self.enterContext(patch('execution.broker_runtime.build_live_readonly_session_from_project', return_value=self.session))
        self.enterContext(patch('capital_multi_quote.MultiCapitalMarket', Market))
        self.enterContext(patch('capital_multi_quote.now', side_effect=lambda: self.now))
        self.enterContext(patch('capital.record_capital_event'))
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.runtime = BrokerRuntime(self.root)
        self.addCleanup(self.close)

    def close(self):
        self.sdk.SKQuoteLib_LeaveMonitor.return_value = 0
        self.runtime.shutdown()

    def fetch(self, symbol, venue=5):
        return self.runtime.fetch_quotes_with_markets([symbol], {symbol: venue}, Mock(), lambda: False)

    def test_overnight_9999_with_sdk_disconnect_recovers_and_rotates_in_same_session(self):
        self.fetch('3481')
        self.now = self.after
        self.sdk.SKQuoteLib_LeaveMonitor.return_value = 9999
        self.sdk.SKQuoteLib_IsConnected.return_value = 0
        quotes, errors = self.fetch('3707', 6)
        self.assertEqual(quotes['3707']['quote_timestamp'], self.after.isoformat())
        self.assertEqual(errors, {})
        self.fetch('3481')
        self.assertEqual(len(self.markets), 1)
        self.assertEqual(self.markets[0].flow_monitor_day, self.after.date())
        self.assertEqual(self.sdk.SKQuoteLib_EnterMonitorLONG.call_count, 2)
        self.sdk.SKQuoteLib_LeaveMonitor.assert_called_once_with()
        self.session.ensure_ready.assert_called_once_with()
        self.session.connect.assert_called_once_with()

    def test_unknown_or_active_cleanup_does_not_unadvise_and_uses_backoff(self):
        self.fetch('3481')
        self.now = self.after
        self.sdk.SKQuoteLib_LeaveMonitor.return_value = 9999
        self.sdk.SKQuoteLib_IsConnected.return_value = 1
        with self.assertRaisesRegex(QuoteFeedError, 'QUOTE_MONITOR_CLEANUP_PENDING'):
            self.fetch('3707', 6)
        for _ in range(3):
            with self.assertRaisesRegex(QuoteFeedError, 'QUOTE_CLEANUP_BACKOFF'):
                self.fetch('3707', 6)
        self.sdk.SKQuoteLib_LeaveMonitor.assert_called_once_with()
        self.sdk.SKQuoteLib_EnterMonitorLONG.assert_called_once_with()
        self.assertTrue(self.markets[0].entered)
        self.assertEqual(len(self.markets), 1)
        self.sdk.SKQuoteLib_IsConnected.return_value = 0
        with patch('execution.broker_runtime.monotonic', side_effect=lambda: monotonic()+61):
            recovered, errors = self.fetch('3707', 6)
        self.assertIn('3707', recovered)
        self.assertFalse(errors)
        self.assertEqual(len(self.markets), 1)
        self.assertEqual(self.sdk.SKQuoteLib_LeaveMonitor.call_count, 2)
        self.session.ensure_ready.assert_called_once_with()


class PositionMonitorTests(unittest.TestCase):
    def test_previous_day_live_label_is_blocked_then_fresh_bid_goes_to_exit_review(self):
        case = fixtures.BridgeTests('test_sell_with_bid_only_quote_still_reaches_handoff')
        case.setUp()
        self.addCleanup(case.doCleanups)
        runtime = case.runtime
        runtime.positions = {'1111': 10}
        runtime.review_exits = Mock(wraps=runtime.review_exits)
        case.now += timedelta(days=1)
        runtime.snapshot['checked_at'] = case.now.isoformat()
        result = case.bridge.step({'candidates': []}, case.ds, case.now)
        self.assertEqual(result['position_reviews']['1111']['reason'], 'QUOTE_STALE_OR_FUTURE')
        self.assertEqual(result['position_reviews']['1111']['status'], 'QUOTE_BLOCKED')
        runtime.review_exits.assert_not_called()
        self.assertEqual(runtime.sent, [])

        runtime.quote.update(quote_timestamp=case.now.isoformat(), ask=None)
        result = case.bridge.step({'candidates': []}, case.ds, case.now)
        self.assertEqual(result['position_reviews']['1111']['status'], 'EVALUATED')
        self.assertEqual(result['position_reviews']['1111']['action'], 'SELL')
        runtime.review_exits.assert_called_once()
        self.assertEqual(len(runtime.sent), 1)
