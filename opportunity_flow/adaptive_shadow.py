"""Long-only numeric research. Every input to a decision predates its outcome."""
from math import ceil
from statistics import fmean

from opportunity_flow.engine import economics
from research.rolling_trade.policy import legal_price

FAMILIES = ('cross', 'breakout', 'pullback', 'reversal')


def market_state(index, advances):
    """Use completed TAIEX levels and five-session mean advancing fraction."""
    if len(index) < 21 or len(advances) < 5:
        return 'UNKNOWN'
    breadth = fmean(advances[-5:])
    avg = fmean(index[-20:])
    if index[-1] > avg and index[-1] > index[-21] and breadth >= .5:
        return 'BULL'
    if index[-1] < avg and index[-1] < index[-21] and breadth < .5:
        return 'BEAR'
    return 'MIXED'


def families(bars):
    closes = [round(b['close']*100) for b in bars[-21:]]
    a, b = bars[-2:]
    five, prev = sum(closes[-5:]), sum(closes[-6:-1])
    if 2*prev <= sum(closes[-11:-1]) and 2*five > sum(closes[-10:]) and five > prev:
        yield 'cross'
    if b['close'] > max(x['high'] for x in bars[-21:-1]):
        yield 'breakout'
    if five*4 > sum(closes[-20:]) and b['low'] <= five/500 < b['close'] and b['close'] > a['close']:
        yield 'pullback'
    if a['close'] < bars[-3]['close'] and b['close'] > max(a['high'], b['open']):
        yield 'reversal'


def levels(bars, ask, spread, atr):
    """Bound support distance by volatility. Target uses completed five-day paths."""
    if len(bars) < 41 or atr <= 0 or ask <= spread or spread < 0:
        return None
    support = min(x['low'] for x in bars[-3:])
    distance = max(.8*atr, min(1.25*atr, ask-support+.1*atr), 2*spread)
    stop = legal_price(ask-distance)
    sample = bars[-41:]
    moves = sorted(max(r['high'] for r in sample[i:i+5])/sample[i]['open']-1
                   for i in range(len(sample)-4))
    reach = min(.10, moves[ceil(.75*len(moves))-1])
    target = legal_price(ask*(1+reach))
    if not spread < stop < ask < target:
        return None
    return stop, target, sum(x >= target/ask-1-1e-9 for x in moves)/len(moves)


def plan(bars, ask, bid, atr, p):
    spread = round(ask-bid, 6)
    bounds = levels(bars, ask, spread, atr)
    if not bounds or bid <= 0:
        return None
    stop, target, reach = bounds
    if ask-stop < p['minimum_stop_atr']*atr:
        return None
    # 20% of a single allocation, as in S05. Reserve the minimum cash buffer.
    cap = p['capital_twd']*p['allocation_fraction']*.2
    risk = p['capital_twd']*p['maximum_position_risk_fraction']
    for qty in range(min(999, int((cap-20)/ask), int(risk/(ask-stop))+1), 0, -1):
        e = economics(ask, stop, target, qty, spread, p)
        if e['invested_twd'] <= cap and e['modeled_loss_twd'] <= risk:
            return dict(e, reach=round(reach, 4))
    return None


def blockers(e, p):
    return [name for name, bad in (
        ('NET_PROFIT', e['net_profit_twd'] < p['minimum_net_profit_twd']),
        ('NET_RETURN', e['net_return'] < p['minimum_net_return']),
        ('REWARD_RISK', e['reward_risk'] is None or e['reward_risk'] < p['minimum_reward_risk']))
        if bad]


def estimate(history, current, invested):
    """Equal weight per entry session. History = (entry index, net / invested)."""
    groups = {}
    for idx, ret in history:
        if current-60 <= idx <= current-5:
            groups.setdefault(idx, []).append(ret)
    n = sum(map(len, groups.values()))
    ev = None
    if len(groups) >= 8 and n >= 20:
        ev = round(invested*fmean(fmean(g) for g in groups.values()), 4)
    return dict(samples=n, sessions=len(groups), ev=ev)


def decision(state, e, p, history, current):
    stats = estimate(history, current, e['invested_twd'])
    reasons = blockers(e, p)
    if state != 'BULL':
        reasons.append('MARKET')
    if stats['ev'] is None:
        reasons.append('INSUFFICIENT_HISTORY')
    elif stats['ev'] <= 0:
        reasons.append('NONPOSITIVE_EV')
    return dict(stats, reasons='|'.join(reasons), reviewable=not reasons, scope='SHADOW_ONLY')
