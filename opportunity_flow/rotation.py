"""Point-in-time rotation research. Contains no order or broker interface."""
from collections import defaultdict
from statistics import median, fmean

from opportunity_flow.engine import economics
from research.rolling_trade.policy import legal_price, tick

HORIZONS = (3, 5, 10, 20)
RULES = ('relative', 'sector', 'flow', 'rotation', 'defensive')


def ranks(values):
    """Percentile of each value, assigning the same midpoint to ties."""
    groups = defaultdict(list)
    for key, value in values.items():
        groups[value].append(key)
    result = {}
    for value in sorted(groups):
        rank = (len(result)+len(groups[value])/2)/len(values)
        result.update(dict.fromkeys(groups[value], rank))
    return result


def snapshot(previous, index, sectors, flows, p):
    """Inputs end on T-1. Missing flow is never imputed as a sale or zero."""
    if len(previous) != 21 or len(index) != 21 or len(flows) != 5:
        raise ValueError('Expected 21 completed sessions and five flow reports')
    peers = defaultdict(dict)
    records = {}
    benchmark = index[-1]/index[0]-1
    for s in sorted(sectors):
        bars = [b.get(s) for b in previous]
        if not all(bars):
            continue
        closes = [b['close'] for b in bars]
        ret = closes[-1]/closes[0]-1
        sector = sectors[s]
        peers[sector][s] = ret
        if (fmean(b['volume'] for b in bars[1:]) < p['minimum_average_volume_shares'] or
                fmean(b['turnover_twd'] for b in bars[1:]) < p['minimum_average_turnover_twd']):
            continue
        atr = fmean(max(b['high'], a['close'])-min(b['low'], a['close'])
                    for a,b in zip(bars[-15:-1], bars[-14:]))
        if atr <= 0:
            continue
        r5 = closes[-1]/closes[-6]-1
        row = dict(symbol=s, sector=sector, atr=atr, close=closes[-1], ret20=ret,
                   excess=ret-benchmark, ret5=r5, ma5=fmean(closes[-5:]),
                   ma20=fmean(closes[-20:]), rising=closes[-1]>closes[-2],
                   breakout=closes[-1]>max(b['high'] for b in bars[:-1]),
                   reclaim=bars[-1]['low']<=fmean(closes[-5:])<=closes[-1],
                   flow=None, foreign=None, trust=None, dealer=None, positive_days=0)
        if all(s in daily for daily in flows):
            volume = sum(b['volume'] for b in bars[-5:])
            for j, key in enumerate(('foreign','trust','dealer','flow')):
                row[key] = sum(daily[s][j] for daily in flows)/volume
            row['positive_days'] = sum(daily[s][-1]>0 for daily in flows)
        records[s] = row
    sector_median = {k:median(v.values()) for k,v in peers.items() if len(v)>=3}
    sector_rank = ranks(sector_median)
    rs = ranks({s:.7*r['ret20']+.3*r['ret5'] for s,r in records.items()})
    for s,r in records.items():
        k = r['sector']
        if k not in sector_median:
            continue
        yield dict(r, rs=rs[s], sector_rank=sector_rank[k], sector_excess=sector_median[k]-benchmark,
                   peer_excess=r['ret20']-sector_median[k])


def choose(row, state, rule):
    if rule not in RULES:
        raise ValueError(rule)
    if row['rs'] < .8 or row['excess'] <= 0:
        return False
    if rule == 'relative':
        return True
    if row['sector_rank'] < .5 or row['sector_excess'] <= 0 or row['peer_excess'] <= 0:
        return False
    if rule == 'sector':
        return True
    if row['flow'] is None or row['flow'] <= 0 or row['positive_days'] < 3:
        return False
    if rule == 'flow':
        return True
    if state == 'BULL':
        return row['breakout'] and row['close'] > row['ma20']
    if state == 'MIXED':
        return row['reclaim'] and row['rising'] and row['ma5'] > row['ma20']
    if state == 'BEAR' and rule == 'rotation':
        return (row['rising'] and row['ret5'] < 0 and row['close'] > row['ma20']
                and row['trust'] > 0 and row['foreign'] > 0)
    return False


def position(row, entry, p):
    spread = tick(entry-.001)
    if entry <= spread or not .97 <= entry/row['close'] <= 1.04:
        return None
    stop = legal_price(entry-max(1.5*row['atr'], 2*spread))
    if stop <= spread:
        return None
    limit = p['capital_twd']*p['maximum_position_risk_fraction']
    cap = p['capital_twd']*p['allocation_fraction']*.2
    # A sizing reference only. Exit is determined by the price path, not this level.
    ref = legal_price(entry+2*(entry-stop), True)
    for n in range(min(999, int((cap-20)/entry), int(limit/(entry-stop))+1), 0, -1):
        e = economics(entry, stop, ref, n, spread, p)
        if e['modeled_loss_twd'] <= limit and e['invested_twd'] <= cap:
            return dict(entry=entry, initial=stop, qty=n, cost=e['invested_twd'], spread=spread,
                        risk=e['modeled_loss_twd'], stop=stop, peak=entry)
    return None


def exit_step(pos, bar, age, horizon, trailing):
    """Only yesterday's stop can be hit today. Today's high updates tomorrow."""
    if bar['open'] <= pos['stop']:
        return bar['open'], 'GAP'
    if bar['low'] <= pos['stop']:
        return pos['stop'], 'TRAIL' if pos['stop'] > pos['initial'] else 'STOP'
    if age >= horizon:
        return bar['close'], 'TIME'
    pos['peak'] = max(pos['peak'], bar['high'])
    if trailing and pos['peak'] >= pos['entry']+2*pos['atr']:
        pos['stop'] = max(pos['stop'], legal_price(pos['peak']-1.5*pos['atr']))
    return None
