"""0050 trend sleeve: isolated ledgers and fakes only; no account, network or broker."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from opportunity_flow import etf_trend_sleeve as sl
from opportunity_flow.common import TAIPEI, policy
from opportunity_flow.execution_bridge import ExecutionBridge

AT = datetime(2027, 1, 12, 9, 30, tzinfo=TAIPEI)


def weekdays(end, count):
    out, d = [], date.fromisoformat(end)
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def bars(end='2027-01-11', count=80, rising=True):
    days = weekdays(end, count)
    return [dict(date=d, close=(80+0.1*i) if rising else (100-0.1*i), high=0, low=0) for i, d in enumerate(days)]


def config(**changes):
    c = sl.read(sl.CONFIG)
    c.update(changes)
    return {**c, 'sha256': sl.digest(c)}


class Store:
    def __init__(self):
        self.positions = {}
        self.pending = set()

    def ai_positions(self):
        return dict(self.positions)

    def pending_reconciliation_symbols(self):
        return set(self.pending)


class Runtime:
    def __init__(self, clock):
        self.clock = clock
        self.store = Store()
        self.read_only = False
        self.stop = False
        self.sent = []
        self.report = None
        self.config = SimpleNamespace(buy_cash_buffer_rate=Decimal('0.01'), min_buy_fee_reserve_twd=Decimal('20'))
        self.quote = dict(symbol='0050', exchange='TWSE', source='CAPITAL_SKCOM', source_market_number=5,
                          quote_status='LIVE', is_trial=False, quote_basis='capital_intraday_odd_lot',
                          last_price=90.0, bid=89.95, ask=90.0, low=89.5, high=90.5)
        self.cost = None
        self.refreshes = 0
        self.quote_fetches = 0
        self.set_snapshot()

    def set_snapshot(self, budget=7262.5):
        held = self.store.positions.get('0050', 0)
        self.snapshot = dict(checked_at=self.clock().isoformat(), status='OK', errors=[], inventory_checked=True,
                             reconciliation_errors=[], broker_inventory_verified=True, budget_status='READY',
                             current_buy_budget_twd=str(budget), strategy_cap_twd=10000,
                             inventory_comparison=[dict(symbol='0050', broker_cash_qty=130+held, ai_qty=held)],
                             ai_committed_positions=[dict(symbol='0050', qty=held, committed_cost_twd=str((self.cost or 0)*held))] if held else [])

    def refresh(self):
        self.refreshes += 1
        self.set_snapshot()
        return self.snapshot

    def fetch_quotes(self, symbols, dataset):
        self.quote_fetches += 1
        return {s: {**self.quote, 'quote_timestamp': self.clock().isoformat()} for s in symbols}

    def candidates(self, symbols, quotes, dataset):
        held = self.store.positions.get('0050', 0)
        basis = dict(available=True, average_unit_cost_twd=self.cost, quantity=held) if self.cost else dict(available=False)
        return [dict(symbol=s, ai_cost_basis=basis) for s in symbols]

    def account(self):
        return dict(available_cash_twd=float(self.snapshot['current_buy_budget_twd']), capital_limit_twd=10000,
                    budget_status='READY')

    def stopped(self):
        return self.stop

    def can_trade_now(self):
        return True

    def execute(self, payload, path):
        self.sent.append(deepcopy(payload))
        if self.report is not None:
            return deepcopy(self.report)
        return dict(status='COMPLETE', results=[dict(status='SUBMITTED', broker_order_sent=True)])


class SleeveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = AT
        self.history_calls = []
        self.history = bars()
        self.runtime = Runtime(lambda: self.now)
        self.bridge = ExecutionBridge(self.runtime, self.root/'live', policy(), clock=lambda: self.now)
        self.sleeve = sl.EtfTrendSleeve(self.root/'live/etf_trend_sleeve', config(),
                                        history=self.fetch, clock=lambda: self.now)
        self.runtime.etf_trend_sleeve = self.sleeve

    def fetch(self, today):
        self.history_calls.append(today)
        return [b for b in self.history if b['date'] < today], {}

    def step(self):
        reports, blocked = [], []
        status = self.sleeve.step(self.bridge, {'grouped': {}}, reports, blocked)
        return status, reports, blocked

    # -- config and pure rules --------------------------------------------
    def test_live_config_is_the_approved_contract(self):
        c = sl.load()
        self.assertEqual((c['symbol'], c['budget_twd'], c['ma_sessions'], c['check_day_of_month'],
                          c['first_check_date'], c['drawdown_halt_fraction']),
                         ('0050', 7000, 60, 11, '2027-01-11', 0.15))

    def test_config_outside_contract_is_rejected(self):
        for change in (dict(budget_twd=7001), dict(symbol='2330'), dict(ma_sessions=20),
                       dict(drawdown_halt_fraction=0.2), dict(extra=1)):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as d:
                c = sl.read(sl.CONFIG)
                c.update(change)
                p = Path(d)/'c.json'
                p.write_text(json.dumps(c), encoding='utf-8')
                with self.assertRaises(ValueError):
                    sl.load(p)
        with tempfile.TemporaryDirectory() as d:
            c = sl.read(sl.CONFIG)
            c['enabled'] = False
            p = Path(d)/'c.json'
            p.write_text(json.dumps(c), encoding='utf-8')
            self.assertIsNone(sl.load(p))

    def test_check_day_is_first_session_on_or_after_the_11th(self):
        dates = ['2027-04-08', '2027-04-09', '2027-04-12', '2027-04-13', '2027-05-10', '2027-05-11', '2027-05-12']
        self.assertEqual(sl.check_days(dates), ['2027-04-12', '2027-05-11'])
        self.assertEqual(sl.latest_check_day(dates, '2027-05-11'), '2027-04-12')
        self.assertEqual(sl.latest_check_day(dates, '2027-05-12'), '2027-05-11')
        self.assertEqual(sl.calendar_check_day('2027-01-12'), '2027-01-11')
        self.assertEqual(sl.calendar_check_day('2027-01-11'), '2026-12-11')

    def test_signal_matches_paper_rule(self):
        self.assertEqual(sl.signal(bars(), '2027-01-11')['target'], 'HOLD')
        self.assertEqual(sl.signal(bars(rising=False), '2027-01-11')['target'], 'FLAT')
        flat = [dict(b, close=50.0) for b in bars()]
        self.assertEqual(sl.signal(flat, '2027-01-11')['target'], 'FLAT')  # equal to MA is not above
        with self.assertRaisesRegex(ValueError, 'CHECK_DAY_BAR_MISSING'):
            sl.signal(bars(end='2027-01-08'), '2027-01-11')
        with self.assertRaisesRegex(ValueError, 'TOO_SHORT'):
            sl.signal(bars(count=59), '2027-01-11')

    def test_price_limits_and_sizing(self):
        q = dict(last_price=100, bid=99.9, ask=100)
        self.assertIsNone(sl.price_limit_problem('BUY', q, 100))
        self.assertEqual(sl.price_limit_problem('BUY', dict(q, ask=109.5, last_price=109.5), 100), 'ETF_SLEEVE_LIMIT_UP_NO_BUY')
        self.assertEqual(sl.price_limit_problem('SELL', dict(q, bid=90.5, last_price=90.5), 100), 'ETF_SLEEVE_LIMIT_DOWN_NO_SELL')
        self.assertEqual(sl.price_limit_problem('BUY', dict(q, last_price=120), 100), 'ETF_SLEEVE_QUOTE_OUTSIDE_PRICE_LIMITS')
        qty = sl.buy_quantity(89.25, 7000, '0.01', 20)
        self.assertEqual(qty, 77)
        self.assertLessEqual(qty*89.25+max(20, qty*89.25*0.01), 7000)

    # -- live step -------------------------------------------------------
    def test_before_first_check_nothing_is_fetched_or_sent(self):
        self.now = datetime(2026, 12, 28, 9, 30, tzinfo=TAIPEI)
        status, reports, _ = self.step()
        self.assertEqual(status['state'], 'WAITING_FOR_CHECK_DAY')
        self.assertEqual((self.runtime.sent, self.history_calls, self.runtime.quote_fetches), ([], [], 0))

    def test_hold_signal_buys_once_within_budget_through_executor_interface(self):
        status, reports, blocked = self.step()
        self.assertEqual(status['state'], 'ORDER_SENT', status)
        payload = self.runtime.sent[0]
        row = payload['recommendations'][0]
        self.assertEqual((row['symbol'], row['decision'], row['suggested_price']), ('0050', 'BUY', 90.0))
        self.assertTrue(row['decision_id'].startswith(sl.DECISION_PREFIX))
        self.assertLessEqual(row['suggested_qty']*row['suggested_price']*1.01, 7000)
        self.assertLessEqual(payload['execution_budget']['available_cash_twd'], 7000)
        self.assertIsNone(payload['pretrade_review_status'])
        from execution.advice_adapter import build_advice_intents
        intent = build_advice_intents(payload)[0]
        self.assertEqual((intent.side.value, intent.suggested_qty), ('BUY', row['suggested_qty']))
        sl.verify_handoff(row, self.sleeve.config)
        # Same session: never a second order, even if the first did not fill.
        self.now += timedelta(minutes=10)
        self.runtime.set_snapshot()
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'ORDER_SENT_TODAY_WAIT_NEXT_SESSION')
        self.assertEqual(len(self.runtime.sent), 1)

    def test_unfilled_buy_retries_next_session_and_fill_satisfies(self):
        self.step()
        self.now = datetime(2027, 1, 13, 9, 30, tzinfo=TAIPEI)
        self.runtime.set_snapshot()
        self.step()
        self.assertEqual(len(self.runtime.sent), 2)
        self.assertNotEqual(self.runtime.sent[0]['recommendations'][0]['decision_id'],
                            self.runtime.sent[1]['recommendations'][0]['decision_id'])
        self.runtime.store.positions['0050'] = 77
        self.runtime.cost = 90.0
        self.now = datetime(2027, 1, 14, 9, 30, tzinfo=TAIPEI)
        self.runtime.set_snapshot()
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'HOLDING')
        self.assertEqual((status['sleeve_qty'], status['manual_qty']), (77, 130))
        self.assertEqual(len(self.runtime.sent), 2)

    def test_pending_order_blocks_any_new_order(self):
        self.runtime.store.pending.add('0050')
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'PENDING_ORDER_RECONCILIATION')
        self.assertEqual(self.runtime.sent, [])

    def test_flat_signal_sells_only_sleeve_shares(self):
        self.history = bars(rising=False)
        self.runtime.store.positions['0050'] = 77
        self.runtime.cost = 95.0
        self.runtime.quote.update(last_price=90.0, bid=89.95, ask=90.0)
        self.runtime.set_snapshot()
        status, _, _ = self.step()
        row = self.runtime.sent[0]['recommendations'][0]
        self.assertEqual((row['decision'], row['suggested_qty'], row['suggested_price']), ('SELL', 77, 89.95))
        from execution.advice_adapter import build_advice_intents
        self.assertEqual(build_advice_intents(self.runtime.sent[0])[0].side.value, 'SELL')

    def test_flat_signal_without_shares_does_nothing(self):
        self.history = bars(rising=False)
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'FLAT')
        self.assertEqual(self.runtime.sent, [])

    def test_drawdown_of_15_percent_halts_all_new_orders_until_resume(self):
        self.history = bars(rising=False)  # a SELL would otherwise be due
        self.runtime.store.positions['0050'] = 77
        self.runtime.cost = 100.0
        self.runtime.quote.update(last_price=85.0, bid=85.0, ask=85.05)
        self.runtime.set_snapshot()
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'HALTED_NEW_ORDERS')
        self.assertEqual(self.runtime.sent, [])
        alert = json.loads((self.root/'live/etf_trend_sleeve/ALERT.json').read_text(encoding='utf-8'))
        self.assertEqual(alert['latest']['kind'], 'DRAWDOWN_15_PERCENT_FROM_COST')
        self.now += timedelta(minutes=5)
        self.runtime.set_snapshot()
        self.assertEqual(self.step()[0]['state'], 'HALTED_NEW_ORDERS')
        self.assertFalse(self.sleeve.due(77))
        with self.assertRaises(ValueError):
            self.sleeve.resume('wrong')
        self.sleeve.resume(alert['halt']['id'])
        self.runtime.quote.update(last_price=90.0, bid=90.0, ask=90.05)
        self.step()
        self.assertEqual(self.runtime.sent[0]['recommendations'][0]['decision'], 'SELL')

    def test_just_above_threshold_does_not_halt(self):
        self.runtime.store.positions['0050'] = 77
        self.runtime.cost = 100.0
        self.runtime.quote.update(last_price=85.1, bid=85.1, ask=85.15)
        self.runtime.set_snapshot()
        self.assertEqual(self.step()[0]['state'], 'HOLDING')

    def test_uncertain_dispatch_halts(self):
        self.runtime.report = dict(status='COMPLETE', results=[dict(status='UNCONFIRMED', broker_order_sent=False)])
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'HALTED_NEW_ORDERS')
        self.assertEqual(self.sleeve.load_state()['halt']['kind'], 'DISPATCH_OR_BROKER_REPLY_UNCERTAIN')

    def test_unsent_order_retries_after_wait_with_daily_limit(self):
        self.runtime.report = dict(status='BLOCKED_BUDGET', results=[dict(status='SKIPPED_CHECK_FAILED', broker_order_sent=False)])
        _, _, blocked = self.step()
        self.assertIn('ETF_SLEEVE_ORDER_NOT_SENT', blocked[0]['reason'])
        self.now += timedelta(seconds=60)
        self.runtime.set_snapshot()
        self.assertEqual(self.step()[0]['state'], 'RETRY_WAIT')
        for _ in range(10):
            self.now += timedelta(seconds=301)
            self.runtime.set_snapshot()
            self.step()
        self.assertEqual(len(self.runtime.sent), 6)
        self.assertEqual(self.step()[0]['state'], 'ATTEMPTS_EXHAUSTED_TODAY')

    def test_limit_up_and_bad_quote_and_stale_account_block(self):
        self.runtime.quote.update(ask=99.0, last_price=99.0, bid=98.9)  # prev close ~87.9 -> limit-up zone
        self.assertEqual(self.step()[0]['state'], 'PRICE_LIMIT_SKIP')
        self.runtime.quote.update(ask=90.0, last_price=90.0, bid=89.95, source_market_number=6)
        self.assertEqual(self.step()[0]['state'], 'QUOTE_BLOCKED')
        self.runtime.quote['source_market_number'] = 5
        self.runtime.snapshot['budget_status'] = 'BLOCKED'
        self.assertEqual(self.step()[0]['state'], 'ACCOUNT_BLOCKED')
        self.assertEqual(self.runtime.sent, [])

    def test_small_remaining_budget_does_not_buy(self):
        self.runtime.set_snapshot(budget=500)
        status, _, _ = self.step()
        self.assertEqual(status['state'], 'BUDGET_INSUFFICIENT')
        self.assertEqual(self.runtime.sent, [])

    def test_history_problems_never_trade(self):
        self.history = bars(end='2027-01-08')  # exchange data has not reached the check day yet
        self.assertEqual(self.step()[0]['state'], 'WAITING_FOR_FIRST_CHECK')
        self.history = bars(count=50)
        self.sleeve._history_cache = None
        self.assertEqual(self.step()[0]['state'], 'HISTORY_UNRELIABLE')
        self.assertEqual(self.runtime.sent, [])

    def test_sleeve_ledger_above_broker_halts(self):
        self.runtime.store.positions['0050'] = 77
        self.runtime.set_snapshot()
        self.runtime.snapshot['inventory_comparison'][0]['broker_cash_qty'] = 50
        self.assertEqual(self.step()[0]['state'], 'HALTED_NEW_ORDERS')

    def test_handoff_proof_rejects_other_rows(self):
        self.step()
        row = self.runtime.sent[0]['recommendations'][0]
        for change in (dict(symbol='2330'), dict(analysis_source='TW_OPPORTUNITY_FLOW'), dict(decision_id='flow-buy:x'),
                       dict(suggested_qty=200)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sl.verify_handoff({**row, **change}, self.sleeve.config)
        with self.assertRaises(ValueError):
            sl.verify_handoff(dict(row, etf_trend_sleeve=dict(row['etf_trend_sleeve'], config_sha256='x')), self.sleeve.config)

    def test_failed_history_fetch_is_retried_after_ten_minutes_not_all_day(self):
        calls = []
        def broken(today):
            calls.append(today)
            raise OSError('network')
        self.sleeve.history = broken
        self.assertEqual(self.step()[0]['state'], 'HISTORY_UNAVAILABLE')
        self.now += timedelta(minutes=2)
        self.runtime.set_snapshot()
        self.assertEqual(self.step()[0]['state'], 'HISTORY_UNAVAILABLE')
        self.assertEqual(len(calls), 1)
        self.sleeve.history = self.fetch
        self.now += timedelta(minutes=9)
        self.runtime.set_snapshot()
        self.assertEqual(self.step()[0]['state'], 'ORDER_SENT')

    def test_sell_proceeds_without_ask_but_buy_does_not(self):
        self.runtime.quote['ask'] = None
        self.assertEqual(self.step()[0]['state'], 'PRICE_LIMIT_SKIP')
        self.history = bars(rising=False)
        self.sleeve._history_cache = None
        self.sleeve.save_state(dict(decisions={}, halt=None, alerts=[]))
        self.runtime.store.positions['0050'] = 10
        self.runtime.cost = 90.0
        self.runtime.set_snapshot()
        self.step()
        self.assertEqual(self.runtime.sent[0]['recommendations'][0]['decision'], 'SELL')


class IntegrationTests(unittest.TestCase):
    def test_ai_exit_review_skips_sleeve_shares(self):
        runtime = Runtime(lambda: AT)
        runtime.store.positions = {'0050': 77}
        runtime.etf_trend_sleeve = object()
        runtime.review_exits = Mock(side_effect=AssertionError('AI exit review must not see 0050'))
        bridge = ExecutionBridge(runtime, tempfile.mkdtemp(), policy(), clock=lambda: AT)
        reviews = {}
        bridge.review_positions({'grouped': {}}, AT, [], [], reviews)
        self.assertEqual(reviews, {})
        runtime.review_exits.assert_not_called()

    def test_exposure_caps_do_not_count_sleeve(self):
        from opportunity_flow.exposure_caps import open_symbols
        self.assertEqual(open_symbols(dict(ai_committed_positions=[dict(symbol='0050', qty=77), dict(symbol='2603', qty=3)])),
                         {'2603'})

    def test_runtime_execute_accepts_only_verified_sleeve_rows(self):
        from opportunity_flow.legacy_runtime import LegacyRuntime
        from opportunity_flow.skill_profile import load_profile
        root = Path(tempfile.mkdtemp())
        sleeve = sl.EtfTrendSleeve(root/'s', sl.load(), history=lambda t: (bars(), {}), clock=lambda: AT)
        runtime = Runtime(lambda: AT)
        bridge = ExecutionBridge(runtime, root/'live', policy(), clock=lambda: AT)
        sleeve.step(bridge, {'grouped': {}}, [], [])
        payload = runtime.sent[0]
        fake = SimpleNamespace(stopped=lambda: False, read_only=False, production_skill=load_profile(), root=root,
                               modular_strategy=SimpleNamespace(verify=lambda: None, watchlist=['2330'], version='v'),
                               etf_trend_sleeve=sleeve,
                               broker=SimpleNamespace(execute_if_active=Mock(return_value=dict(status='COMPLETE'))))
        path = root/'h.json'
        self.assertEqual(LegacyRuntime.execute(fake, payload, path)['status'], 'COMPLETE')
        bad = deepcopy(payload)
        bad['recommendations'][0]['symbol'] = '2330'
        with self.assertRaises(ValueError):
            LegacyRuntime.execute(fake, bad, path)
        plain = deepcopy(payload)
        plain['recommendations'][0].pop('etf_trend_sleeve')
        with self.assertRaisesRegex(ValueError, 'MODULAR_BUY_HANDOFF_REQUIRED'):
            LegacyRuntime.execute(fake, plain, path)
        fake.etf_trend_sleeve = sl.EtfTrendSleeve(root/'s2', config(retry_seconds=600), history=None)
        with self.assertRaisesRegex(ValueError, 'CONFIG_CHANGED'):
            LegacyRuntime.execute(fake, payload, path)

    def test_order_agent_never_supervises_sleeve_orders(self):
        from test_order_supervision import Runtime as SupervisionRuntime, AT as SAT
        from config import CODE_ROOT
        from execution.models import Side
        root = Path(tempfile.mkdtemp())
        (root/'config').mkdir()
        (root/'config/execution_live.json').write_text('{"enabled":true}', encoding='utf8')
        (root/'config/order_management_live.json').write_text((CODE_ROOT/'config/order_management_live.json').read_text('utf8'), encoding='utf8')
        r = SupervisionRuntime(root)
        r.quote['symbol'] = '0050'
        for n, source in enumerate((sl.SOURCE, 'TW_OPPORTUNITY_FLOW')):
            self.add_order(r, SAT, sl.DECISION_PREFIX+'buy:%d' % n, source)
        report = r.cycle.run({})
        r.provider.assert_not_called()
        r.session._skO.CancelOrderBySeqNo.assert_not_called()
        self.assertEqual(report['reports'], [])
        # The sleeve's own source is not an order-agent order at all; the prefix guard covers the rest.
        self.assertEqual([row['state'] for row in r.cycle.last_summary], ['RULE_SLEEVE_ROD_NO_AGENT'])

    def add_order(self, r, SAT, did, source):
        d = dict(analysis_source=source, time_in_force='ROD', market_session='INTRADAY_ODD_LOT',
                 submitted_at=(SAT-timedelta(minutes=30)).isoformat(), seq13='1234567890123', send_return_code=0,
                 quantity=77, filled_quantity=0, limit_price=90, required_twd_with_buffer='7000',
                 buy_plan=dict(invalidation_price=None, target_price=None))
        r.store.claim(did, 'R', '0050', 'BUY')
        r.store.mark_send_pending(did, d)
        r.store.mark_submitted(did, d)
        r.store.finish(did, 'ACKNOWLEDGED', d)


class ActualExecutorTests(unittest.TestCase):
    """The sleeve payload through the real executor with an isolated ledger and a fake SDK session."""
    def run_executor(self, payload, store, snapshot, fields=None, side='B'):
        from execution.auto_advice_executor import execute_advice_file
        from execution.account_guard import BuyingPower
        from execution.models import ExecutionStatus
        from execution.capital_crosscheck import CrossCheckResult
        from opportunity_flow.common import save
        root = Path(tempfile.mkdtemp())
        cfg = root/'config.json'
        save(cfg, dict(enabled=True, min_available_to_buy_twd=5000, min_buy_fee_reserve_twd=20, minimum_commission_twd=1,
                       max_daily_buy_twd=30000, observe_seconds=0))
        advice = root/'advice.json'
        save(advice, payload)
        row = payload['recommendations'][0]
        seq = '1234567890123'
        f = ['']*21
        f[0], f[1], f[2], f[3] = seq, 'TC', 'D', 'N'
        f[6], f[8], f[11], f[20] = side, '0050', str(row['suggested_price']), str(row['suggested_qty'])
        sender = Mock(return_value=(seq, 0))
        session = SimpleNamespace(connected=True, user='ISOLATED_TEST', account='ISOLATED_TEST',
            _sk=SimpleNamespace(STOCKORDER=lambda: SimpleNamespace()),
            _skO=SimpleNamespace(SendStockOddLotOrder=sender), tc_rows_copy=Mock(return_value=[]), pump=Mock(),
            crosscheck_seq13=Mock(return_value=CrossCheckResult(ExecutionStatus.FILLED, seq, seq, fill_rows=(','.join(f),))),
            ensure_ready=lambda: SimpleNamespace(ready=True, reply_state=1, reply_connected=True, action='REUSE'))
        balance = BuyingPower(True, True, Decimal('13743'), Decimal('13743'), Decimal('13743'), 'test')
        at = AT

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return at.astimezone(tz) if tz else at.astimezone().replace(tzinfo=None)
        with patch('execution.auto_advice_executor.datetime', Clock), \
             patch('execution.auto_advice_executor.query_buying_power', return_value=balance):
            result = execute_advice_file(advice, project_root=root, config_path=cfg, session=session,
                                         account_snapshot=snapshot(balance), execution_db_path=store.path)
            again = execute_advice_file(advice, project_root=root, config_path=cfg, session=session,
                                        account_snapshot=snapshot(balance), execution_db_path=store.path)
        return result, again, sender

    def sleeve_payload(self, history, held=0, cost=None, bid=89.95):
        root = Path(tempfile.mkdtemp())
        runtime = Runtime(lambda: AT)
        runtime.store.positions['0050'] = held
        runtime.cost = cost
        runtime.quote.update(bid=bid)
        runtime.set_snapshot()
        bridge = ExecutionBridge(runtime, root/'live', policy(), clock=lambda: AT)
        sleeve = sl.EtfTrendSleeve(root/'s', sl.load(), history=lambda t: (history, {}), clock=lambda: AT)
        sleeve.step(bridge, {'grouped': {}}, [], [])
        return runtime.sent[0]

    def test_buy_reaches_sdk_once_and_is_ai_ledger_quantity(self):
        from execution.account_snapshot import ExecutionAccountSnapshot
        from execution.execution_store import ExecutionStore
        payload = self.sleeve_payload(bars())
        store = ExecutionStore(Path(tempfile.mkdtemp())/'isolated.sqlite3')
        result, again, sender = self.run_executor(payload, store,
            lambda b: ExecutionAccountSnapshot(AT.isoformat(), buying_power=b))
        self.assertEqual(result['results'][0]['status'], 'FILLED', result)
        self.assertEqual(again['results'][0]['status'], 'SKIPPED_DUPLICATE')
        sender.assert_called_once()
        order = sender.call_args.args[2]
        qty = payload['recommendations'][0]['suggested_qty']
        self.assertEqual((order.bstrStockNo, order.sBuySell, order.nQty), ('0050', 0, qty))
        self.assertEqual(store.get_ai_qty('0050'), qty)
        with store._connect() as c:
            detail = json.loads(c.execute('SELECT detail_json FROM execution_attempts').fetchone()[0])
        self.assertEqual(detail['analysis_source'], sl.SOURCE)

    def test_sell_sends_only_sleeve_quantity_never_manual_shares(self):
        from execution.account_guard import InventoryRow
        from execution.account_snapshot import ExecutionAccountSnapshot
        from execution.execution_store import ExecutionStore
        payload = self.sleeve_payload(bars(rising=False), held=77, cost=95.0)
        store = ExecutionStore(Path(tempfile.mkdtemp())/'isolated.sqlite3')
        store.bootstrap_ai_qty('0050', 77)
        result, again, sender = self.run_executor(payload, store,
            lambda b: ExecutionAccountSnapshot(AT.isoformat(), buying_power=b,
                inventory=(InventoryRow('0050', 'T', 207, 0, 0, 0, 0, 207, 207, ''),)), side='S')
        self.assertIn(result['results'][0]['status'], ('FILLED', 'PARTIALLY_FILLED'), result)
        order = sender.call_args.args[2]
        self.assertEqual((order.bstrStockNo, order.sBuySell, order.nQty), ('0050', 1, 77))
        self.assertEqual(store.get_ai_qty('0050'), 0)
        sender.assert_called_once()


if __name__ == '__main__':
    unittest.main()
