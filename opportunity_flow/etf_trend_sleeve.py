"""Rule-only 0050 trend sleeve, approved by the user on 2026-12-26.

The rule is the one paper-tested in monthly-v1 (P1_0050_MA60M):

* Check at the close of the first session on or after the 11th of each month.
  The close is above its 60-session average (that close included): hold 0050.
  At or below the average: hold nothing.
* Act at the next session through the existing executor: intraday odd-lot
  ROD at the current ask (BUY) or bid (SELL).
* Its own budget: at most NT$7,000, carved out of the current AI buy budget.
  Only symbol 0050. No AI review, no S01, no 4% rolling stop.
* A fall of 15% from the sleeve's cost stops every new sleeve order and
  raises an alert until the user resumes it. An uncertain dispatch or an
  unconfirmed broker reply stops it the same way.
* The sleeve's shares are the AI-ledger 0050 quantity. Manual shares are the
  broker quantity minus that and are never sold by the sleeve.

Everything here fails closed: missing or inconsistent data, account, quote
or price-limit evidence means no order this time, never a guess.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_FLOOR
import json
from pathlib import Path

from .common import ROOT, TAIPEI, canonical, digest, read, save, stamp

CONFIG = ROOT/'config/etf_trend_sleeve_live.json'
VERSION = 'etf-trend-sleeve-v1'
SYMBOL = '0050'
DECISION_PREFIX = 'etf-sleeve-'
SOURCE = 'ETF_TREND_SLEEVE'
STRATEGY_ID = 'ETF_TREND_0050_MA60_MONTHLY'
KEYS = {'version', 'enabled', 'mode', 'symbol', 'budget_twd', 'ma_sessions', 'check_day_of_month',
        'first_check_date', 'drawdown_halt_fraction', 'max_unsent_attempts_per_day',
        'retry_seconds', 'approval'}


def load(path=CONFIG):
    """Return the validated sleeve config, or None when the file is absent or disabled."""
    path = Path(path)
    if not path.exists():
        return None
    c = read(path)
    try:
        date.fromisoformat(c['first_check_date'])
        valid = (set(c) == KEYS and c['version'] == VERSION and c['mode'] == 'LIVE'
                 and type(c['enabled']) is bool and c['symbol'] == SYMBOL
                 and type(c['budget_twd']) is int and 1000 <= c['budget_twd'] <= 7000
                 and c['ma_sessions'] == 60 and c['check_day_of_month'] == 11
                 and c['drawdown_halt_fraction'] == 0.15
                 and type(c['max_unsent_attempts_per_day']) is int and 1 <= c['max_unsent_attempts_per_day'] <= 10
                 and type(c['retry_seconds']) is int and 60 <= c['retry_seconds'] <= 3600)
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError('INVALID_ETF_TREND_SLEEVE_CONFIG')
    if not c['enabled']:
        return None
    return {**c, 'sha256': digest(c)}


def check_days(dates, day_of_month=11):
    """First listed session on or after the given day, for every month present in the data."""
    first = {}
    for d in sorted(dates):
        if int(d[8:10]) >= day_of_month and d[:7] not in first:
            first[d[:7]] = d
    return sorted(first.values())


def latest_check_day(dates, today, day_of_month=11):
    """The latest monthly check session strictly before today, from exchange data only."""
    days = [d for d in check_days([d for d in dates if d < today], day_of_month)]
    return days[-1] if days else None


def calendar_check_day(today, day_of_month=11):
    """Approximate latest check day from the local calendar; only used to decide whether to look."""
    from market_calendar import twse_closed_reason
    t = date.fromisoformat(today)
    for month_back in range(0, 3):
        y, m = t.year, t.month-month_back
        while m <= 0:
            y, m = y-1, m+12
        d = date(y, m, day_of_month)
        while twse_closed_reason(d):
            d += timedelta(days=1)
        if d < t:
            return d.isoformat()
    return None


def signal(bars, check_day, n=60):
    """Close above its n-session mean at check_day -> HOLD, else FLAT. Raises if evidence is short."""
    upto = [b for b in bars if b['date'] <= check_day]
    if not upto or upto[-1]['date'] != check_day:
        raise ValueError('ETF_SLEEVE_CHECK_DAY_BAR_MISSING')
    if len(upto) < n:
        raise ValueError('ETF_SLEEVE_HISTORY_TOO_SHORT')
    closes = [Decimal(str(b['close'])) for b in upto[-n:]]
    if any(not c.is_finite() or c <= 0 for c in closes):
        raise ValueError('ETF_SLEEVE_HISTORY_INVALID_CLOSE')
    ma = sum(closes)/n
    close = closes[-1]
    return dict(check_day=check_day, close=float(close), ma=float(round(ma, 4)), ma_sessions=n,
                first_bar=upto[-n]['date'], target='HOLD' if close > ma else 'FLAT')


def validate_history(bars, today):
    dates = [b['date'] for b in bars]
    if dates != sorted(set(dates)):
        raise ValueError('ETF_SLEEVE_HISTORY_DATES_INVALID')
    if not bars or bars[-1]['date'] >= today:
        raise ValueError('ETF_SLEEVE_HISTORY_INCLUDES_TODAY_OR_EMPTY')
    if (date.fromisoformat(today)-date.fromisoformat(bars[-1]['date'])).days > 12:
        raise ValueError('ETF_SLEEVE_HISTORY_STALE')
    return bars


def fetch_history(today):
    """Completed TWSE daily bars before today, through the live daily_history cache."""
    from daily_history import load_many
    item = load_many([SYMBOL], date.fromisoformat(today), max_bars=90)[SYMBOL]
    bars = [dict(date=b['date'], close=b['close'], high=b['high'], low=b['low']) for b in item['bars']]
    return validate_history(bars, today), dict(failed_months=item['status'].get('failed_months'),
        latest_date=item['status'].get('latest_date'), source_urls=item['status'].get('source_urls'))


def price_limit_problem(side, quote, previous_close):
    """Skip a BUY at limit-up and a SELL into a locked limit-down; reject implausible books."""
    prev = Decimal(str(previous_close))
    last = Decimal(str(quote['last_price']))
    if prev <= 0 or abs(last/prev-1) > Decimal('0.105'):
        return 'ETF_SLEEVE_QUOTE_OUTSIDE_PRICE_LIMITS'
    if side == 'BUY' and Decimal(str(quote['ask'])) >= prev*Decimal('1.095'):
        return 'ETF_SLEEVE_LIMIT_UP_NO_BUY'
    if side == 'SELL' and Decimal(str(quote['bid'])) <= prev*Decimal('0.905'):
        return 'ETF_SLEEVE_LIMIT_DOWN_NO_SELL'
    return None


def buy_quantity(ask, budget_twd, fee_rate, minimum_fee):
    """Largest qty whose value plus the executor's fee reserve stays within the budget."""
    ask, budget = Decimal(str(ask)), Decimal(str(budget_twd))
    fee_rate, minimum_fee = Decimal(str(fee_rate)), Decimal(str(minimum_fee))
    if ask <= 0 or budget <= 0:
        return 0
    qty = int((budget/(ask*(1+fee_rate))).to_integral_value(rounding=ROUND_FLOOR))
    while qty > 0 and qty*ask+max(minimum_fee, qty*ask*fee_rate) > budget:
        qty -= 1
    return min(qty, 999)


def verify_handoff(row, config):
    """The executor-side proof that a no-AI-review BUY row is this sleeve and nothing else."""
    sleeve = row.get('etf_trend_sleeve') or {}
    if (config is None or row.get('symbol') != SYMBOL or row.get('analysis_source') != SOURCE
            or not str(row.get('decision_id', '')).startswith(DECISION_PREFIX)
            or sleeve.get('version') != VERSION or sleeve.get('config_sha256') != config['sha256']
            or row.get('decision') not in ('BUY', 'SELL')
            or (row['decision'] == 'BUY' and Decimal(str(row['suggested_qty']))*Decimal(str(row['suggested_price']))
                > Decimal(config['budget_twd']))):
        raise ValueError('ETF_SLEEVE_HANDOFF_INVALID')


class EtfTrendSleeve:
    def __init__(self, state_dir, config, *, history=fetch_history, clock=None):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.history = history
        self.now = clock or (lambda: datetime.now(TAIPEI))
        self.path = self.dir/'state.json'
        self.status = dict(version=VERSION, symbol=SYMBOL, state='STARTING')
        self._history_cache = None

    # -- persistence ---------------------------------------------------
    def load_state(self):
        try:
            return read(self.path)
        except (OSError, ValueError):
            return dict(version=VERSION, decisions={}, halt=None, alerts=[])

    def save_state(self, state):
        save(self.path, state)

    def log(self, name, row):
        row = {**row, 'at': self.now().isoformat(), 'version': VERSION}
        with open(self.dir/name, 'a', encoding='utf-8', newline='\n') as f:
            f.write(canonical(row)+'\n')

    def alert(self, state, kind, detail, *, halt=False):
        row = dict(kind=kind, detail=detail, at=self.now().isoformat(), halts_new_orders=halt)
        state.setdefault('alerts', []).append(row)
        state['alerts'] = state['alerts'][-50:]
        if halt and not state.get('halt'):
            state['halt'] = dict(id=digest([kind, row['at']])[:12], **row)
        self.log('alerts.jsonl', row)
        save(self.dir/'ALERT.json', dict(latest=row, halt=state.get('halt'),
             note='0050 趨勢獨立額度警示；halt 不為空時已停止所有新委託，需使用者確認後以 resume 解除。'))
        try:
            from .recovery import observe
            observe('ETF_SLEEVE_ALERT', kind=kind)
        except Exception:
            pass

    def resume(self, halt_id):
        state = self.load_state()
        if not state.get('halt') or state['halt']['id'] != halt_id:
            raise ValueError('ETF_SLEEVE_HALT_ID_MISMATCH')
        self.log('alerts.jsonl', dict(kind='RESUMED_BY_USER', detail=state['halt']))
        state['halt'] = None
        self.save_state(state)
        return state

    # -- scheduling ----------------------------------------------------
    def due(self, held_qty=0):
        """Cheap: does the execution worker need to run for the sleeve now?"""
        if self.config is None:
            return False
        state = self.load_state()
        if state.get('halt'):
            return False
        if held_qty > 0:
            return True  # drawdown watch
        today = self.now().date().isoformat()
        d = calendar_check_day(today, self.config['check_day_of_month'])
        if d is None or d < self.config['first_check_date']:
            return False
        decision = (state.get('decisions') or {}).get(d)
        return decision is None or not decision.get('satisfied')

    def bars(self, today):
        """Complete history is reused for the day; an incomplete fetch is retried after 10 minutes."""
        now = self.now().timestamp()
        if self._history_cache and self._history_cache[0] == today and (
                self._history_cache[3] or now-self._history_cache[2] < 600):
            if self._history_cache[1] is None:
                raise ValueError('ETF_SLEEVE_HISTORY_RETRY_WAIT')
            return self._history_cache[1]
        try:
            bars, meta = self.history(today)
        except Exception:
            self._history_cache = (today, None, now, False)
            raise
        self._history_cache = (today, bars, now, not (meta or {}).get('failed_months'))
        return bars

    # -- one execution-worker pass ------------------------------------
    def step(self, bridge, dataset, reports, blocked):
        if self.config is None:
            return None
        runtime = bridge.runtime
        now = self.now()
        today = now.date().isoformat()
        state = self.load_state()
        held = int(runtime.store.ai_positions().get(SYMBOL, 0))
        status = dict(version=VERSION, symbol=SYMBOL, checked_at=now.isoformat(), sleeve_qty=held,
                      budget_twd=self.config['budget_twd'], halt=state.get('halt'))
        self.status = status
        if state.get('halt'):
            status['state'] = 'HALTED_NEW_ORDERS'
            return status
        if not self.due(held):
            status['state'] = 'WAITING_FOR_CHECK_DAY'
            return status
        from .execution_bridge import verified_snapshot
        try:
            verified_snapshot(runtime.snapshot, now, need_buying_power=False)
        except (ValueError, KeyError, TypeError):
            runtime.refresh()
            verified_snapshot(runtime.snapshot, now, need_buying_power=False)
        held = int(runtime.store.ai_positions().get(SYMBOL, 0))
        status['sleeve_qty'] = held
        snapshot = runtime.snapshot
        broker_qty = next((int(r.get('broker_cash_qty') or 0) for r in snapshot.get('inventory_comparison', [])
                           if r.get('symbol') == SYMBOL), 0)
        status.update(broker_qty=broker_qty, manual_qty=max(0, broker_qty-held))
        if held > broker_qty:
            self.alert(state, 'SLEEVE_LEDGER_EXCEEDS_BROKER', dict(sleeve_qty=held, broker_qty=broker_qty), halt=True)
            self.save_state(state)
            status.update(state='HALTED_NEW_ORDERS', halt=state['halt'])
            return status
        if SYMBOL in runtime.store.pending_reconciliation_symbols():
            status['state'] = 'PENDING_ORDER_RECONCILIATION'
            return status
        quote = runtime.fetch_quotes([SYMBOL], dataset).get(SYMBOL)
        problem = self.quote_problem(quote, now, bridge.policy)
        if problem:
            status.update(state='QUOTE_BLOCKED', reason=problem)
            return status
        if held > 0:
            unit = self.unit_cost(runtime, snapshot, held, quote, dataset)
            status['unit_cost_twd'] = unit
            if unit is None:
                if not any(a['kind'] == 'SLEEVE_COST_UNKNOWN' and a['at'][:10] == today for a in state.get('alerts', [])):
                    self.alert(state, 'SLEEVE_COST_UNKNOWN', dict(sleeve_qty=held))
                    self.save_state(state)
            elif Decimal(str(quote['bid'])) <= Decimal(str(unit))*(1-Decimal(str(self.config['drawdown_halt_fraction']))):
                self.alert(state, 'DRAWDOWN_15_PERCENT_FROM_COST',
                           dict(unit_cost_twd=unit, bid=quote['bid'], sleeve_qty=held), halt=True)
                self.save_state(state)
                status.update(state='HALTED_NEW_ORDERS', halt=state['halt'])
                return status
        try:
            bars = self.bars(today)
        except Exception as exc:
            status.update(state='HISTORY_UNAVAILABLE', reason=type(exc).__name__+':'+str(exc)[:120])
            return status
        check_day = latest_check_day([b['date'] for b in bars], today, self.config['check_day_of_month'])
        status['check_day'] = check_day
        if check_day is None or check_day < self.config['first_check_date']:
            status['state'] = 'WAITING_FOR_FIRST_CHECK'
            return status
        decisions = state.setdefault('decisions', {})
        decision = decisions.get(check_day)
        if decision is None:
            try:
                decision = signal(bars, check_day, self.config['ma_sessions'])
            except ValueError as exc:
                self.alert(state, 'HISTORY_UNRELIABLE', dict(check_day=check_day, reason=str(exc)))
                self.save_state(state)
                status.update(state='HISTORY_UNRELIABLE', reason=str(exc))
                return status
            decision.update(decided_at=now.isoformat(), config_sha256=self.config['sha256'],
                            sent_days=[], unsent_attempts={}, attempts=0, satisfied=False)
            decisions[check_day] = decision
            for old in sorted(decisions)[:-24]:
                decisions.pop(old)
            self.save_state(state)
            self.log('decisions.jsonl', {k: decision[k] for k in ('check_day', 'close', 'ma', 'ma_sessions', 'first_bar', 'target')})
        status['decision'] = {k: decision.get(k) for k in ('check_day', 'close', 'ma', 'target', 'satisfied')}
        side = 'BUY' if decision['target'] == 'HOLD' and held == 0 else 'SELL' if decision['target'] == 'FLAT' and held > 0 else None
        if side is None:
            if not decision['satisfied']:
                decision['satisfied'] = True
                decision['satisfied_at'] = now.isoformat()
                self.save_state(state)
                self.log('decisions.jsonl', dict(check_day=check_day, event='SATISFIED', sleeve_qty=held))
            status['state'] = 'HOLDING' if held else 'FLAT'
            return status
        if decision.get('satisfied') and side == 'BUY':
            # One completed entry per check day: a later fall to zero waits for the next check.
            status['state'] = 'FLAT_UNTIL_NEXT_CHECK'
            return status
        if today in decision['sent_days']:
            status['state'] = 'ORDER_SENT_TODAY_WAIT_NEXT_SESSION'
            return status
        unsent = decision['unsent_attempts'].get(today, [])
        if len(unsent) >= self.config['max_unsent_attempts_per_day']:
            status['state'] = 'ATTEMPTS_EXHAUSTED_TODAY'
            return status
        if unsent and (now-stamp(unsent[-1])).total_seconds() < self.config['retry_seconds']:
            status['state'] = 'RETRY_WAIT'
            return status
        previous = bars[-1]
        problem = 'ETF_SLEEVE_ASK_MISSING_NO_BUY' if side == 'BUY' and quote.get('ask') is None else \
            price_limit_problem(side, quote, previous['close'])
        if problem:
            status.update(state='PRICE_LIMIT_SKIP', reason=problem, previous_close=previous['close'])
            if problem == 'ETF_SLEEVE_QUOTE_OUTSIDE_PRICE_LIMITS':
                self.alert(state, 'QUOTE_UNRELIABLE', dict(previous_close=previous['close'], last_price=quote['last_price']))
                self.save_state(state)
            return status
        if side == 'BUY':
            try:
                verified_snapshot(snapshot, now, need_buying_power=True)
            except ValueError as exc:
                status.update(state='ACCOUNT_BLOCKED', reason=str(exc))
                return status
            budget = min(Decimal(self.config['budget_twd']), Decimal(str(snapshot.get('current_buy_budget_twd') or 0)))
            qty = buy_quantity(quote['ask'], budget, runtime.config.buy_cash_buffer_rate, runtime.config.min_buy_fee_reserve_twd)
            if qty <= 0 or qty*Decimal(str(quote['ask'])) < 1000:
                if not any(a['kind'] == 'BUDGET_INSUFFICIENT' and a['at'][:10] == today for a in state.get('alerts', [])):
                    self.alert(state, 'BUDGET_INSUFFICIENT', dict(budget_twd=str(budget), ask=quote['ask']))
                self.save_state(state)
                status.update(state='BUDGET_INSUFFICIENT', budget_twd=str(budget))
                return status
            price = quote['ask']
        else:
            qty, price = held, quote['bid']
        decision['attempts'] += 1
        attempt = decision['attempts']
        decision_id = DECISION_PREFIX+side.lower()+':'+digest([VERSION, check_day, side, attempt])[:32]
        payload = self.payload(side, qty, price, quote, held, decision_id, decision, runtime, now, budget if side == 'BUY' else None)
        # Persist the attempt before dispatch so a crash can never resend it blindly.
        decision['unsent_attempts'].setdefault(today, []).append(now.isoformat())
        decision['last_attempt'] = dict(decision_id=decision_id, side=side, qty=qty, price=price, at=now.isoformat())
        self.save_state(state)
        report = bridge.dispatch(payload)
        reports.append({**report, 'etf_trend_sleeve': dict(check_day=check_day, side=side, qty=qty, decision_id=decision_id)})
        results = report.get('results') or []
        sent = any(r.get('broker_order_sent') for r in results)
        uncertain = (report.get('status') == 'DISPATCH_UNKNOWN_DO_NOT_RETRY'
                     or any(r.get('status') in ('UNCONFIRMED',) for r in results))
        if sent:
            decision['sent_days'].append(today)
            decision['unsent_attempts'][today].pop()
        decision['last_attempt'].update(report_status=report.get('status'),
            result_status=[r.get('status') for r in results], broker_order_sent=sent)
        self.log('orders.jsonl', dict(check_day=check_day, decision_id=decision_id, side=side, qty=qty, price=price,
                 report_status=report.get('status'), results=[{k: r.get(k) for k in ('status', 'broker_order_sent', 'reason')}
                                                              for r in results]))
        if uncertain:
            self.alert(state, 'DISPATCH_OR_BROKER_REPLY_UNCERTAIN', dict(decision_id=decision_id,
                       report_status=report.get('status')), halt=True)
        elif not sent and report.get('status') not in ('OUTSIDE_TRADING_SESSION', 'USER_STOPPED', 'READ_ONLY'):
            blocked.append(dict(symbol=SYMBOL, reason='ETF_SLEEVE_ORDER_NOT_SENT:'+str(report.get('status')),
                                results=[{k: r.get(k) for k in ('status', 'reason')} for r in results]))
        self.save_state(state)
        status.update(state='HALTED_NEW_ORDERS' if state.get('halt') else 'ORDER_SENT' if sent else 'ORDER_NOT_SENT',
                      halt=state.get('halt'), last_attempt=decision['last_attempt'])
        return status

    # -- helpers -------------------------------------------------------
    @staticmethod
    def quote_problem(quote, now, policy):
        from .data import validate_quote
        # A SELL needs only the bid (a limit-up book has no ask); a BUY checks the ask separately.
        checked = quote if not quote or quote.get('ask') is not None else {**quote, 'ask': quote.get('bid')}
        _, problem = validate_quote(checked, SYMBOL, (quote or {}).get('exchange'), now, min(60, policy.get('quote_max_age_seconds', 60)))
        if problem:
            return problem
        if quote.get('exchange') != 'TWSE' or quote.get('source_market_number') != 5 or quote.get('source') != 'CAPITAL_SKCOM':
            return 'ETF_SLEEVE_BROKER_MARKET_NOT_VERIFIED'
        return None

    @staticmethod
    def unit_cost(runtime, snapshot, held, quote, dataset):
        """Average fill price of the AI-ledger 0050 shares (fees excluded); None if unverified."""
        try:
            basis = runtime.candidates([SYMBOL], {SYMBOL: quote}, dataset)[0].get('ai_cost_basis') or {}
            if basis.get('available') and int(basis.get('quantity', held)) == held:
                unit = Decimal(str(basis['average_unit_cost_twd']))
                if unit.is_finite() and unit > 0:
                    return float(unit)
        except (IndexError, KeyError, TypeError, ValueError, ArithmeticError):
            pass
        # Fallback: the conservative committed cost, which includes the fee reserve.
        row = next((r for r in snapshot.get('ai_committed_positions') or [] if r.get('symbol') == SYMBOL), None)
        try:
            cost = Decimal(str(row['committed_cost_twd']))
            qty = int(row['qty'])
        except (TypeError, KeyError, ValueError, ArithmeticError):
            return None
        if qty != held or qty <= 0 or not cost.is_finite() or cost <= 0:
            return None
        return float(cost/qty)

    def payload(self, side, qty, price, quote, held, decision_id, decision, runtime, now, budget):
        from .skill_profile import load_profile
        reason = ('0050 收盤 %s %s 60日均 %s（%s 檢查）：規則%s；不經 AI 審核的獨立額度。' % (
            decision['close'], '高於' if decision['target'] == 'HOLD' else '不高於', decision['ma'], decision['check_day'],
            '買進' if side == 'BUY' else '全數賣出'))
        row = dict(symbol=SYMBOL, decision=side, decision_id=decision_id, confidence=100,
                   action_ratio=1 if side == 'SELL' else 0, suggested_qty=qty, suggested_price=price,
                   reference_price=quote['last_price'], quote_status=quote['quote_status'],
                   quote_timestamp=quote['quote_timestamp'], asset_type='ETF', analysis_source=SOURCE,
                   ai_managed_qty=held, flow_expected_ai_qty=held, pricing_policy='AT_QUOTE', reason=reason,
                   warnings=[], evidence_ids=[], strategy_id=STRATEGY_ID,
                   buy_plan=dict(strategy_id=STRATEGY_ID, target_price=None, invalidation_price=None,
                                 holding_days=None, reason=reason, suggested_price=price) if side == 'BUY' else None,
                   etf_trend_sleeve=dict(version=VERSION, config_sha256=self.config['sha256'],
                                         check_day=decision['check_day'], close=decision['close'], ma=decision['ma'],
                                         target=decision['target']))
        account = runtime.account()
        cash = account['available_cash_twd'] if budget is None else float(min(Decimal(str(account['available_cash_twd'])), budget))
        return dict(interface_version='1.0', run_id='tw-etf-sleeve-'+digest([decision_id])[:24],
            generated_at=now.isoformat(), run_status='READY', llm_validation='VALID', real_order_sent=False,
            trading_mode='agent', pretrade_review_status=None, recommendations=[row],
            trading_skill=load_profile().metadata,
            execution_budget=dict(available_cash_twd=cash, strategy_cap_twd=account['capital_limit_twd'],
                                  budget_status=account['budget_status']),
            market=dict(source='CAPITAL_SKCOM', quote_basis='capital_intraday_odd_lot', quotes=[dict(
                symbol=SYMBOL, price=quote['last_price'], bid=quote['bid'], ask=quote['ask'],
                quote_status=quote['quote_status'], exchange_time=quote['quote_timestamp'], is_trial=quote.get('is_trial'),
                source='CAPITAL_SKCOM', quote_basis='capital_intraday_odd_lot')]),
            flow_pretrade_evidence=None, orders_already_sent=False, etf_trend_sleeve=True)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='0050 trend sleeve status / resume after a halt')
    parser.add_argument('command', choices=('status', 'resume'))
    parser.add_argument('--state', required=True, help='live flow state dir (local_data/modular_strategy_live)')
    parser.add_argument('--halt-id')
    args = parser.parse_args(argv)
    sleeve = EtfTrendSleeve(Path(args.state)/'etf_trend_sleeve', load())
    if args.command == 'resume':
        state = sleeve.resume(args.halt_id)
    else:
        state = sleeve.load_state()
    print(json.dumps(dict(config=sleeve.config, state=state), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
