"""Research only. Daily TWSE rotation replay; no broker or order interface."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from statistics import fmean
from itertools import combinations

from opportunity_flow.adaptive_shadow import market_state
from opportunity_flow.common import policy
from opportunity_flow.engine import economics, net_exit
from opportunity_flow.rotation import HORIZONS, RULES, choose, exit_step, position, snapshot
from research.rolling_trade import adaptive
from research.rolling_trade.policy import tick
from research.rolling_trade.s05_validation import ROOT

CACHE = ROOT/'local_data/rotation'
OUT = ROOT/'reports/rotation_20261218'
SECTORS = [f'{i:02}' for i in range(1,39) if i not in (7,13,19,32,33,34)]
PERIODS = {'selection': ('2026-05-04','2026-07-31'),
           'validation': ('2026-08-03','2026-12-18')}


def sources(days, restore=False):
    pinned = OUT/'sources.json'
    expected = json.loads(pinned.read_bytes()) if pinned.exists() else {}
    hashes = {}
    sectors, flows = {}, {}
    if restore:
        import requests
        import time
        CACHE.mkdir(exist_ok=True, parents=True)
        session = requests.Session()

    def read(name, day, group=None):
        path = CACHE/(name+'.json')
        if not path.exists() and restore:
            url = adaptive.URL if group else 'https://www.twse.com.tw/fund/T86'
            params = dict(response='json', date=day)
            params['type' if group else 'selectType'] = group or 'ALLBUT0999'
            response = session.get(url, params=params, timeout=30)
            response.raise_for_status()
            if hashlib.sha256(response.content).hexdigest() != expected[name]:
                raise ValueError('Source changed '+name)
            path.write_bytes(response.content)
            time.sleep(1)
        raw = path.read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        if data['date'] != day or data['stat'] != 'OK':
            raise ValueError(name)
        return data

    for code in SECTORS:
        d = read('sector'+code, '20260330', code)
        if d['type'] != code:
            raise ValueError(code)
        for row in d['tables'][8]['data']:
            if row[0] in sectors:
                raise ValueError('Ambiguous industry '+row[0])
            sectors[row[0]] = code
    for day in days:
        key = day.replace('-', '')
        d = read(key, key)
        columns = [d['fields'].index(x) for x in (
            '外陸資買賣超股數(不含外資自營商)', '投信買賣超股數','自營商買賣超股數','三大法人買賣超股數')]
        flows[day] = {r[0].strip(): tuple(int(r[k].replace(',','')) for k in columns)
                      for r in d['data'] if r[0].strip() in sectors}
    if expected and hashes != expected:
        raise ValueError('T86/industry source changed')
    return sectors, flows, hashes


def signals(books, index, breadth, sectors, flows, p):
    days = list(books)
    daily = {}
    for i, day in enumerate(days):
        if i < 21 or day < PERIODS['selection'][0]:
            continue
        state = market_state(index[:i], breadth[:i])
        rows = snapshot([books[d] for d in days[i-21:i]], index[i-21:i],
                        sectors, [flows[d] for d in days[i-5:i]], p)
        ranked = sorted(rows, key=lambda r: (-r['rs'], r['symbol']))
        daily[day] = [dict(r, state=state, asof=days[i-1], day=day,
                           rules=tuple(rule for rule in RULES if choose(r, state, rule)))
                      for r in ranked if r['rs'] >= .8]
    return daily


def sell(pos, price, p, stress=False):
    spread = pos['spread']
    cost = pos['cost']
    if stress:
        spread += tick(pos['entry']-spread-.001)
        p = dict(p, slippage_bps_each_side=20)
        cost = economics(pos['entry'], pos['initial'], pos['entry']*2, pos['qty'],
                         spread, p)['invested_twd']
    return round(float(net_exit(price, pos['qty'], spread, p))-cost, 4)


def simulate(books, daily, days, rule, horizon, trailing, p, common=False):
    cash = peak = p['capital_twd']
    drawdown = 0
    active, trades = {}, []
    monthly = dict.fromkeys((day[:7] for day in days), 0.)
    rejected = Counter()
    for i, day in enumerate(days):
        opened = 0
        if i + (20 if common else horizon) <= len(days):
            for r in daily[day]:
                if rule not in r['rules']:
                    continue
                if opened == 2 or len(active) == 5:
                    break
                s = r['symbol']
                if s in active or any(z['sector'] == r['sector'] for z in active.values()):
                    continue
                bar = books[day].get(s)
                if not bar:
                    rejected['missing_open'] += 1
                    continue
                order = position(r, bar['open'], p)
                if not order or order['cost']+20 > cash:
                    rejected['size_or_gap'] += 1
                    continue
                active[s] = dict(r, **order, start=i)
                opened += 1
                cash -= order['cost']
        marked = 0
        for s, pos in list(active.items()):
            bar = books[day].get(s)
            if not bar:
                return dict(incomplete=True, missing=(day,s)), trades
            age = i-pos['start']+1
            exit_info = exit_step(pos, bar, age, horizon, trailing)
            if not exit_info:
                marked += pos['cost']+sell(pos, bar['close'], p)
                continue
            price, reason = exit_info
            net = sell(pos, price, p)
            cash += pos['cost']+net
            monthly[day[:7]] += net
            trades.append(dict(pos, exit_day=day, age=age, sale=price, reason=reason,
                               net=net, stress=sell(pos, price, p, True)))
            del active[s]
        peak = max(peak, cash+marked)
        drawdown = max(drawdown, 1-(cash+marked)/peak)
    if active:
        raise ValueError('Unsettled positions')
    by_symbol = Counter()
    for r in trades:
        by_symbol[r['symbol']] += r['net']
    total = sum(r['net'] for r in trades)
    if abs(total-(cash-p['capital_twd'])) > .01:
        raise ValueError('Ledger mismatch')
    return dict(n=len(trades), wins=sum(t['net']>0 for t in trades), net=round(total,2),
                stress=round(sum(t['stress'] for t in trades),2), dd=round(drawdown*100,2),
                monthly={k:round(v,2) for k,v in monthly.items()},
                without_best=round(total-max([0,*by_symbol.values()]),2),
                avg_days=round(fmean(t['age'] for t in trades),2) if trades else None,
                exits=Counter(t['reason'] for t in trades), rejected=rejected), trades


def stable(a):
    if a.get('incomplete'):
        return False
    return (a['n'] >= 20 and a['net']>0 and a['stress']>0 and a['dd']<=5 and
            a['without_best']>0 and all(v>0 for v in a['monthly'].values()))


def compare(books, daily, start, end, p):
    days = [d for d in daily if start <= d <= end]
    stats, ledger = {}, []
    for rule in RULES:
        for trailing in (False, True):
            for horizon in HORIZONS:
                key = f"{rule}_{'trail' if trailing else 'fixed'}_{horizon}"
                args = books, daily, days, rule, horizon, trailing, p
                a, trades = simulate(*args)
                aligned, _ = simulate(*args, common=True)
                stats[key] = dict(a, aligned_net=aligned.get('net'), aligned_n=aligned.get('n'),
                                  qualified=stable(a) and aligned.get('net', 0)>0)
                ledger.extend(dict(strategy=key, **r) for r in trades)
    return stats, ledger


def blend_checks(train, test):
    """For a fixed long-only blend, any sum of months is bounded by the best component."""
    if not train or train.keys() != test.keys() or any(
            x.get('incomplete') for x in [*train.values(), *test.values()]):
        return {'status': 'INCOMPLETE'}
    months = sorted(next(iter(test.values()))['monthly'])
    # Work in cents. A displayed sum of two rounded months can differ by at most one cent.
    upper, pair = min((max(sum(round(x['monthly'][m]*100) for m in pair)
                           for x in test.values()), pair) for pair in combinations(months, 2))
    stress = max(round(train[k]['stress']*100)+round(test[k]['stress']*100) for k in test)
    survivors = [k for k, x in train.items() if x['qualified']]
    return dict(status='COMPLETE', validation_pair=pair, pair_upper=upper/100,
                stress_two_period_upper=stress/100, rules=len(test),
                equal_survivors={m:round(fmean(test[k]['monthly'][m] for k in survivors),2)
                                 for m in months} if survivors else {},
                cannot_be_positive_each_month=upper < -1,
                cannot_be_positive_both_stress=stress < -1)


def run(restore=False):
    if restore:
        adaptive.restore()
    books, index, breadth, _ = adaptive.load()
    sectors, flows, hashes = sources(books, restore)
    p = policy()
    daily = signals(books, index, breadth, sectors, flows, p)
    train, a = compare(books, daily, *PERIODS['selection'], p)
    eligible = [key for key, result in train.items() if result['qualified']]
    picked = max(eligible, key=lambda k: train[k]['stress'], default='cash')
    test, b = compare(books, daily, *PERIODS['validation'], p)
    result = dict(blends=blend_checks(train,test), selected=picked, passed=picked!='cash' and test[picked]['qualified'],
                  sectors=len(sectors), sessions=len(books), selection=train, validation=test)
    OUT.mkdir(exist_ok=True, parents=True)
    for name, obj in [('sources', hashes), ('results', result)]:
        (OUT/(name+'.json')).write_text(json.dumps(obj, indent=2)+'\n', encoding='utf8', newline='\n')
    adaptive.write_csv(OUT/'trades.csv', a+b)
    adaptive.write_csv(OUT/'comparison.csv', [
        dict(strategy=k, selection_net=train[k]['net'], selection_pass=train[k]['qualified'],
             validation_net=v['net'], trades=v['n'], wins=v['wins'], dd_pct=v['dd'],
             stress=v['stress'], excluding_best=v['without_best'], aligned=v['aligned_net'],
             validation_pass=v['qualified'], **v['monthly']) for k,v in test.items()
        if not v.get('incomplete') and not train[k].get('incomplete')])
    adaptive.write_csv(OUT/'coverage.csv', [dict(day=d, asof=rs[0]['asof'], state=rs[0]['state'],
        ranked=len(rs), missing_flow=sum(r['flow'] is None for r in rs),
        **{k:sum(k in r['rules'] for r in rs) for k in RULES}) for d,rs in daily.items()])
    adaptive.write_csv(CACHE/'ranked.csv', [r for batch in daily.values() for r in batch])
    print('selected', picked, 'validated', result['passed'])
    for k,v in test.items():
        print(k, train[k].get('net'), v.get('n'), v.get('net'), v.get('stress'),
              v.get('aligned_net'), v.get('qualified'))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restore', action='store_true')
    run(parser.parse_args().restore)
