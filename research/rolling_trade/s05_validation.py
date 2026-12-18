"""Offline S05 paired numeric replay. No model, order, or broker access."""
import csv
import hashlib
import json
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from opportunity_flow.common import policy
from opportunity_flow.engine import features, liquidity_ok
from opportunity_flow.modular_strategy import entry_budget
from opportunity_flow.rolling_plan import load, revised, routes
from research.rolling_trade.policy import tick
from research.strategy_skills.features import ma
from research.strategy_skills.skills.ma5_ma10_golden_cross.evaluator import evaluate

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / 'local_data/s05_twse'
OUT = ROOT / 'reports/s05_validation_20261218'
SKILL = ROOT / 'research/strategy_skills/skills/ma5_ma10_golden_cross/config.yaml'


def restore():
    """Repopulate an empty cache from the pinned TWSE manifest without overwriting files."""
    import requests
    import time
    manifest = json.loads((OUT/'results.json').read_bytes())['sha256']
    CACHE.mkdir(parents=True, exist_ok=True)
    for date, expected in manifest.items():
        datetime.strptime(date, '%Y%m%d')
        path = CACHE/(date+'.json')
        if path.exists():
            raw = path.read_bytes()
        else:
            response = requests.get('https://www.twse.com.tw/exchangeReport/MI_INDEX',
                                    params=dict(response='json', date=date, type='ALLBUT0999'), timeout=30)
            response.raise_for_status()
            raw = response.content
            time.sleep(1)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('TWSE snapshot changed: '+date)
        if not path.exists():
            path.write_bytes(raw)


def parse_session(data, key):
    rows = next(t['data'] for t in data['tables'] if t.get('fields', [])[:1] == ['證券代號'])
    day = datetime.strptime(key, '%Y%m%d').date().isoformat()
    book = {}
    for row in rows:
        symbol = row[0]
        if len(symbol) != 4 or not symbol.isdigit() or symbol.startswith('0'):
            continue
        try:
            v, amount, o, h, l, c = [float(row[k].replace(',', '')) for k in (2, 4, 5, 6, 7, 8)]
        except ValueError:
            continue
        if 0 < l <= min(o, c) <= max(o, c) <= h and v > 0:
            book[symbol] = dict(date=day, open=o, high=h, low=l, close=c,
                                      volume=v, turnover_twd=amount)
    return day, book


def market():
    books, hashes = {}, {}
    for path in sorted(CACHE.glob('2026????.json')):
        if not '20260924' <= path.stem <= '20261218':
            continue
        raw = path.read_bytes()
        data = json.loads(raw)
        if data['date'] != path.stem:
            raise ValueError(path)
        hashes[path.stem] = hashlib.sha256(raw).hexdigest()
        day, book = parse_session(data, path.stem)
        books[day] = book
    if len(books) != 57 or len([d for d in books if d >= '2026-12-01']) != 14:
        raise ValueError('Incomplete TWSE calendar')
    manifest = OUT/'results.json'
    if manifest.exists() and hashes != json.loads(manifest.read_bytes())['sha256']:
        raise ValueError('Data differ from the pinned TWSE snapshots')
    return books, hashes


def crosses(bars):
    history = [dict(close=Decimal(str(b['close']))) for b in bars]
    f = {prefix+'ma'+str(w): ma(history, len(history)-1-i, w)
         for i, prefix in enumerate(('', 'previous_')) for w in (5, 10)}
    return evaluate(f, {}, {})['action'] == 'BUY'


def archived():
    def batches(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key in ('quotes', 'batch') and isinstance(value, list):
                    yield from value
                else:
                    yield from batches(value)
    for folder in sorted((ROOT/'reports/trading_daily').glob('2026-12-*/intraday*')):
        path = folder/'quote_quality.json'
        if not path.exists():
            path = folder/'snapshot.json'
        if not path.exists():
            continue
        data = json.loads(path.read_bytes())
        for q in batches(data):
            if not isinstance(q, dict) or not q.get('quote_timestamp'):
                continue
            at = datetime.fromisoformat(q['quote_timestamp'])
            now = datetime.fromisoformat(data.get('checked_at') or data['cutoff_taipei'])
            if (q.get('quote_status') == 'LIVE' and q.get('is_trial') is False and not q.get('problem')
                    and q.get('quote_basis') == 'capital_intraday_odd_lot'
                    and 0 < (q.get('bid') or 0) <= (q.get('ask') or 0)
                    and 0 <= (now-at).total_seconds() <= 120):
                yield at.date().isoformat(), q


def outcome(route, future, spread, p):
    # Long only. On ambiguous daily bars take the stop first. No favorable gap bonus.
    e = route['economics']
    stop, target = e['stop'], e['target']
    for i, bar in enumerate(future):
        if not bar:
            return dict(status='GAP')
        if i and bar['open'] <= stop:
            price, status = bar['open'], 'GAP_STOP'
        elif i and bar['open'] >= target:
            price, status = target, 'TARGET'
        elif bar['low'] <= stop:
            price, status = stop, 'BOTH_STOP_FIRST' if bar['high'] >= target else 'STOP'
        elif bar['high'] >= target:
            price, status = target, 'TARGET'
        elif i == p['holding_sessions']-1:
            price, status = bar['close'], 'TIME'
        else:
            continue
        from opportunity_flow.engine import net_exit
        net = net_exit(price, e['quantity'], spread, p) - Decimal(str(e['invested_twd']))
        return dict(status=status, exit_day=bar['date'], net=round(float(net), 4))
    return dict(status='IMMATURE')


def replay(books, cfg, p, width):
    days = list(books)
    skill = json.loads(SKILL.read_bytes())
    execution = json.loads((ROOT/'config/execution_live.json').read_bytes())
    account = dict(available_cash_twd=entry_budget(p, skill),
                   minimum_fee_reserve_twd=execution['min_buy_fee_reserve_twd'],
                   buy_cash_buffer_rate=execution['buy_cash_buffer_rate'])
    for i, day in enumerate(days):
        if day[:7] != days[-1][:7] or i < 21:
            continue
        for symbol in sorted(books[days[i-1]]):
            bars = [books[d].get(symbol) for d in days[i-21:i]]
            if not all(bars) or not crosses(bars):
                continue
            f = features(bars)
            if not liquidity_ok(f, p):
                continue
            row = dict(day=day, symbol=symbol, version=cfg['version'], ticks=width,
                       bps=p['slippage_bps_each_side'], minimum=p['minimum_commission_twd'])
            future = [books[d].get(symbol) for d in days[i:i+p['holding_sessions']]]
            if not future[0]:
                yield dict(row, status='NO_OPEN')
                continue
            entry = bid = future[0]['open']
            for _ in range(width):
                bid = round(bid-tick(bid-.001), 2)
            r = routes(cfg, bars, f, dict(ask=entry, bid=bid, low=entry), p, account)[0]
            row.update(r['economics'], blockers='|'.join(r['blockers']), eligible=r['eligible'])
            if len(future) < p['holding_sessions']:
                yield dict(row, status='IMMATURE')
            elif 'CAPITAL_OR_RISK_CAP' in r['blockers']:
                yield dict(row, status='UNFUNDED')
            else:
                yield dict(row, **outcome(r, future, entry-bid, p))


def portfolio(rows, capital):
    active, trades = [], []
    cash = capital
    for r in rows:
        if not r.get('eligible') or r['status'] == 'IMMATURE':
            continue
        for old in active[:]:
            if old.get('exit_day', '9999') < r['day']:
                cash += old['invested_twd'] + old['net']
                active.remove(old)
        if any(t['symbol'] == r['symbol'] for t in active) or cash < r['invested_twd']+20:
            continue
        cash -= r['invested_twd']
        active.append(r)
        trades.append(r)
    return trades


def summary(rows, p):
    accepted = [r for r in rows if r.get('eligible')]
    trades = portfolio(rows, p['capital_twd'])
    settled = [r for r in trades if 'net' in r]
    rejected = [r for r in rows if not r.get('eligible') and 'net' in r]
    return dict(signals=len(rows), accepted=len(accepted), statuses=Counter(r['status'] for r in accepted),
                settled=len(settled), wins=sum(r['net']>0 for r in settled),
                net=round(sum(r['net'] for r in settled), 2),
                rejected_positive=sum(r['net']>0 for r in rejected), rejected_count=len(rejected))


def run():
    books, hashes = market()
    cfg, p = load(ROOT), policy()
    OUT.mkdir(parents=True, exist_ok=True)
    results, rows = {}, []
    for label, plan, width, slip, minimum in [
            ('nov_original', cfg, 1, 10, 1), ('nov_revised', revised(cfg), 1, 10, 1),
            ('original', cfg, 1, 10, 1), ('revised', revised(cfg), 1, 10, 1),
            ('wide', revised(cfg), 2, 10, 1), ('slippage', revised(cfg), 1, 20, 1),
            ('fees', revised(cfg), 1, 10, 5)]:
        params = dict(p, slippage_bps_each_side=slip, minimum_commission_twd=minimum)
        sample = {d: v for d, v in books.items() if not label.startswith('nov') or d < '2026-12-01'}
        batch = list(replay(sample, plan, params, width))
        for trade in portfolio(batch, params['capital_twd']):
            trade['simulated'] = True
        results[label] = summary(batch, params)
        rows.extend(dict(case=label, **r) for r in batch)
    samples = list(archived())
    quote_counts = Counter()
    details = []
    for day, q in samples:
        quote_counts['valid'] += 1
        prior = [books[d].get(q['symbol']) for d in books if d < day][-21:]
        if not all(prior):
            continue
        quote_counts['history'] += 1
        f = features(prior)
        for label, plan in [('old', cfg), ('new', revised(cfg))]:
            r = routes(plan, prior, f, q, p, dict(available_cash_twd=1000, minimum_fee_reserve_twd=20))[0]
            if r['eligible']:
                quote_counts[label+'_conditional'] += 1
                if crosses(prior) and liquidity_ok(f, p):
                    quote_counts[label+'_cross'] += 1
                    from opportunity_flow.engine import net_exit
                    window = [d for d in books if d >= day][:5]
                    detail = dict(day=day, symbol=q['symbol'], label=label, bid=q['bid'],
                                  ask=q['ask'], low=q.get('low'), at=q['quote_timestamp'])
                    if len(window) == 5 and books[window[-1]].get(q['symbol']):
                        e = r['economics']
                        mark = books[window[-1]][q['symbol']]['close']
                        detail['day5_mark_only'] = round(float(net_exit(mark, e['quantity'],
                            q['ask']-q['bid'], p))-e['invested_twd'], 2)
                    details.append(detail)
    results['quote_details'] = details
    results['archived'] = quote_counts
    print(json.dumps(results))
    with (OUT/'signals.csv').open('w', newline='', encoding='utf8') as file:
        writer = csv.DictWriter(file, lineterminator='\n', fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader()
        writer.writerows(rows)
    (OUT/'results.json').write_text(json.dumps(dict(results=results, sha256=hashes), indent=2)+'\n', newline='\n')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restore', action='store_true')
    if parser.parse_args().restore:
        restore()
    run()
