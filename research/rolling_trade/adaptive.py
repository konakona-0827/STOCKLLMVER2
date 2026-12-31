"""Paired Taiwan daily-bar research, with frozen selection and delayed labels."""
import csv
import hashlib
import json
from collections import Counter, defaultdict

from opportunity_flow.adaptive_shadow import (FAMILIES, market_state, families, plan,
                                              decision, blockers)
from opportunity_flow.common import policy
from opportunity_flow.engine import features, liquidity_ok, economics, net_exit
from research.rolling_trade.policy import tick
from research.rolling_trade.s05_validation import CACHE, ROOT, parse_session, outcome, archived

OUT = ROOT/'reports/adaptive_20261218'
URL = 'https://www.twse.com.tw/exchangeReport/MI_INDEX'
PERIODS = {'selection': ('2026-07-01', '2026-09-30'),
           'validation': ('2026-10-01', '2026-12-18')}


def load():
    pinned = OUT/'sources.json'
    expected = json.loads(pinned.read_bytes()) if pinned.exists() else {}
    hashes, books, index, breadth = {}, {}, [], []
    for path in sorted(CACHE.glob('2026????.json')):
        key = path.stem
        if not '20260330' <= key <= '20261218':
            continue
        raw = path.read_bytes()
        hashes[key] = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        if data['date'] != key:
            raise ValueError(key)
        day, book = parse_session(data, key)
        value = next(r[1] for r in data['tables'][0]['data'] if r[0] == '發行量加權股價指數')
        index.append(float(value.replace(',', '')))
        if books:
            prev = books[next(reversed(books))]
            common = prev.keys() & book.keys()
            breadth.append(sum(book[s]['close'] > prev[s]['close'] for s in common)/len(common))
        else:
            breadth.append(0)
        books[day] = book
    if (expected and expected != hashes) or len(books) < 170:
        raise ValueError('Snapshot mismatch or incomplete calendar')
    return books, index, breadth, hashes


def restore():
    import requests
    import time
    CACHE.mkdir(exist_ok=True, parents=True)
    for key, digest in json.loads((OUT/'sources.json').read_bytes()).items():
        if not key.isdigit() or len(key) != 8:
            raise ValueError(key)
        path = CACHE/(key+'.json')
        if path.exists():
            continue
        response = requests.get(URL, params=dict(response='json', date=key, type='ALLBUT0999'), timeout=30)
        response.raise_for_status()
        if hashlib.sha256(response.content).hexdigest() != digest:
            raise ValueError('Changed TWSE response '+key)
        path.write_bytes(response.content)
        time.sleep(1)


def replay(books, index, breadth, p):
    days = list(books)
    history = defaultdict(list)
    for i in range(41, len(days)):
        day = days[i]
        state = market_state(index[:i], breadth[:i])
        for symbol in sorted(books[days[i-1]]):
            bars = [books[d].get(symbol) for d in days[i-41:i]]
            if not all(bars):
                continue
            signals = list(families(bars))
            if not signals:
                continue
            f = features(bars)
            if not liquidity_ok(f, p):
                continue
            today = books[day].get(symbol)
            base = dict(day=day, symbol=symbol, state=state, atr=round(f['atr14'], 4))
            reason = 'NO_OPEN'
            e = None
            if today:
                ask = today['open']
                spread = tick(ask-.001)
                e = plan(bars, ask, ask-spread, f['atr14'], p)
                reason = 'NO_FEASIBLE_SIZE_OR_LEVEL'
            for family in signals:
                key = (family, state)
                if not e:
                    yield dict(base, family=family, reasons=reason, reviewable=False)
                    continue
                choice = decision(state, e, p, history[key], i)
                row = dict(base, family=family, **e, **choice)
                window = days[i:i+5]
                if len(window) < 5:
                    yield dict(row, status='IMMATURE')
                    continue
                future = [books[d].get(symbol) for d in window]
                result = outcome(dict(economics=e), future, spread, p)
                row.update(result, mature=window[-1])
                if 'net' in result:
                    if not blockers(e, p):
                        history[key].append((i, result['net']/e['invested_twd']))
                    # Reprice the same positions; do not reselect winners under stress.
                    stress = dict(p, slippage_bps_each_side=20)
                    wider = round(spread+tick(ask-spread-.001), 6)
                    alt = economics(ask, e['stop'], e['target'], e['quantity'], wider, stress)
                    row['stress'] = outcome(dict(economics=alt), future, wider, stress)['net']
                yield row


def simulate(rows, days, books, p, *, ev_first=False):
    cash = p['capital_twd']
    active, trades, curve = [], [], []
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['day']].append(row)
    for day in days:
        ranked = sorted(grouped[day], key=lambda x: (
            -(x['ev'] or 0) if ev_first else 0, -x['reward_risk'], x['symbol']))
        opened = 0
        for r in ranked:
            if opened >= 2 or len(active) >= 5:
                break
            if r['invested_twd']+20 > cash or any(a['symbol'] == r['symbol'] for a in active):
                continue
            active.append(r)
            trades.append(r)
            cash -= r['invested_twd']
            opened += 1
        equity = 0
        for r in active[:]:
            if r.get('exit_day') == day:
                cash += r['invested_twd']+r['net']
                active.remove(r)
            else:
                bar = books[day].get(r['symbol'])
                if bar:
                    equity += float(net_exit(bar['close'], r['quantity'], r['spread_reserve'], p))
        curve.append(round(cash+equity, 4))
    if active:
        return dict(incomplete=True, trades=len(trades)), trades
    peak = p['capital_twd']
    drawdown = 0
    for value in curve:
        peak = max(peak, value)
        drawdown = max(drawdown, 1-value/peak)
    monthly = {d[:7]:0.0 for d in days}
    for r in trades:
        monthly[r['exit_day'][:7]] += r['net']
    return dict(trades=len(trades), wins=sum(r['net']>0 for r in trades),
                net=round(cash-p['capital_twd'], 2),
                stress=round(sum(r['stress'] for r in trades), 2),
                drawdown_pct=round(drawdown*100, 2),
                monthly={k:round(v, 2) for k,v in monthly.items()}), trades


def qualifies(stats):
    return (not stats.get('incomplete') and stats['trades'] >= 20 and
            min(stats['monthly'].values()) > 0 and stats['stress'] > 0 and
            stats['drawdown_pct'] <= 5)


def compare(rows, books, p, start, end, *, ev_first=False):
    days = [d for d in books if start <= d <= end]
    stats, ledger = {}, []
    for family in FAMILIES:
        cohort = [r for r in rows if r['family'] == family and start <= r['day'] <= end]
        eligible = [r for r in cohort if 'quantity' in r and not blockers(r, p)]
        for mode, picks in [('numeric', eligible),
                            ('bull', [r for r in eligible if r['state']=='BULL']),
                            ('ev', [r for r in eligible if (r['ev'] or 0)>0]),
                            ('full', [r for r in eligible if r['reviewable']])]:
            key = family+'_'+mode
            mature = [r for r in picks if r.get('mature', '9999') <= end]
            metrics, trades = simulate(mature, days, books, p, ev_first=ev_first)
            stats[key] = dict(metrics, signals=len(cohort), accepted=len(picks),
                              immature=len(picks)-len(mature), qualified=qualifies(metrics))
            ledger.extend(dict(strategy=key, **r) for r in trades)
    return stats, ledger


def write_csv(path, rows):
    with path.open('w', encoding='utf8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for r in rows for k in r)),
                                lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def quote_audit(books, index, breadth, rows, p):
    """Re-evaluate archived odd lots at observed prices. Do not infer fills."""
    days = list(books)
    history = defaultdict(list)
    for r in rows:
        if 'net' in r and not blockers(r, p):
            history[r['family'], r['state']].append((days.index(r['day']), r['net']/r['invested_twd']))
    for day, q in archived():
        i = days.index(day)
        symbol = q['symbol']
        state = market_state(index[:i], breadth[:i])
        record = dict(day=day, symbol=symbol, at=q['quote_timestamp'], bid=q['bid'],
                      ask=q['ask'], state=state, scope='SHADOW_ONLY')
        bars = [books[d].get(symbol) for d in days[i-41:i]]
        if not all(bars):
            yield dict(record, reasons='HISTORY_MISSING')
            continue
        f = features(bars)
        signals = list(families(bars))
        if not signals or not liquidity_ok(f, p):
            yield dict(record, reasons='NO_LIQUID_SIGNAL')
            continue
        e = plan(bars, q['ask'], q['bid'], f['atr14'], p)
        if not e:
            yield dict(record, reasons='NO_FEASIBLE_SIZE_OR_LEVEL')
            continue
        for family in signals:
            stats = decision(state, e, p, history[family, state], i)
            if q.get('low') is None or q['low'] <= e['stop']:
                stats['reviewable'] = False
                stats['reasons'] = (stats['reasons']+'|UNVERIFIED_OR_BREACHED_STOP').strip('|')
            yield dict(record, family=family, **e, **stats)


def run():
    p = policy()
    books, index, breadth, hashes = load()
    rows = list(replay(books, index, breadth, p))
    train, prior = compare(rows, books, p, *PERIODS['selection'])
    pool = [k for k,v in train.items() if v['qualified']]
    selected = max(pool, key=lambda k: train[k]['stress'], default='cash')
    validation, later = compare(rows, books, p, *PERIODS['validation'])
    stable = selected != 'cash' and validation[selected]['qualified']
    sensitivity = {}
    for label, period in PERIODS.items():
        variants, _ = compare(rows, books, p, *period, ev_first=True)
        sensitivity[label] = {k: v for k,v in variants.items() if k.endswith('_ev')}
    result = dict(selection=train, selected=selected, validation=validation, passed=stable,
                  exploratory_ev_rank=sensitivity)
    OUT.mkdir(exist_ok=True, parents=True)
    for name, data in [('sources', hashes), ('results', result)]:
        (OUT/(name+'.json')).write_text(json.dumps(data, indent=2)+'\n', encoding='utf8', newline='\n')
    write_csv(OUT/'trades.csv', prior+later)
    write_csv(OUT/'quotes.csv', list(quote_audit(books, index, breadth, rows, p)))
    with (OUT/'funnel.json').open('w', encoding='utf8', newline='\n') as file:
        counts = {}
        for name, (first, last) in PERIODS.items():
            segment = [r for r in rows if first <= r['day'] <= last]
            counts[name] = Counter(r['reasons'] or 'PASS' for r in segment)
        json.dump(counts, file, indent=2)
        file.write('\n')
    write_csv(CACHE/'adaptive_signals.csv', rows)
    write_csv(OUT/'eligible.csv', [r for r in rows if 'quantity' in r and not blockers(r, p)])
    days = list(books)
    write_csv(OUT/'market.csv', [dict(day=days[i], through=days[i-1], taiex=index[i-1],
            adv5=round(sum(breadth[i-5:i])/5, 5), state=market_state(index[:i], breadth[:i]))
            for i in range(41, len(days))])
    print('Sessions', len(days), 'signals', len(rows), 'selected', selected, 'passed', stable)
    for k in train:
        print(k, *[(a[k].get('trades'), a[k].get('net'), a[k].get('stress')) for a in (train,validation)])


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restore', action='store_true')
    if parser.parse_args().restore:
        restore()
    run()
