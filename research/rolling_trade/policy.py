"""Versioned candidate and plan hypotheses shared by replay and shadow planning."""
from dataclasses import asdict, dataclass
from math import ceil, floor
from statistics import median


@dataclass(frozen=True)
class Profile:
    name: str
    family: str = 'cross'
    pool: str = 'archived'
    stop_fraction: float = .04
    target_fraction: float = .08
    trail_fraction: float = .025
    trail_activation: float = .04
    holding_sessions: int = 5
    maximum_gap: float = .04
    minimum_gap: float = -.03
    maximum_return_5d: float = .25
    minimum_net_upside: float = 10
    minimum_reward_risk: float = 1.3
    position_budget: float = 1000
    risk_budget: float = 50
    require_prior_low: bool = True
    structural: bool = False

    def export(self):
        return asdict(self)


def profiles():
    result = [Profile('cash_control', family='cash', pool='expanded'),
              Profile('structural_control', family='pool', structural=True,
                      trail_fraction=0, minimum_net_upside=50, minimum_reward_risk=1.5,
                      maximum_gap=1, minimum_gap=-1, maximum_return_5d=99,
                      require_prior_low=False)]
    for family in ('cross', 'trend', 'pullback', 'breakout', 'rebound'):
        for style, stop, target, trail, horizon in (
                ('tight', .025, .05, .015, 3), ('balanced', .04, .08, .025, 5),
                ('patient', .06, .12, .04, 5)):
            result.append(Profile(f'{family}_{style}', family=family,
                pool='archived' if family in ('cross', 'rebound') else 'expanded',
                stop_fraction=stop, target_fraction=target, trail_fraction=trail,
                trail_activation=target*.6, holding_sessions=horizon))
    result.append(Profile('cross_no_trail', trail_fraction=0))
    result.append(Profile('cross_profit_floor_25', minimum_net_upside=25))
    result.append(Profile('cross_allocation_2000', position_budget=2000))
    return result


def tick(price):
    if price < 10: return .01
    if price < 50: return .05
    if price < 100: return .1
    if price < 500: return .5
    if price < 1000: return 1
    return 5


def legal_price(price, upwards=False):
    step = tick(price)
    return round((ceil(price/step-1e-9) if upwards else floor(price/step+1e-9))*step, 2)


def commission(gross, minimum=1):
    return max(minimum, floor(gross*.001425+1e-9))


def tax(gross):
    return ceil(gross*.003-1e-9)


def net_sale(price, qty, minimum=1):
    gross = round(price*qty, 6)
    return gross-commission(gross, minimum)-tax(gross)


def features(history):
    """Caller supplies only available, consecutive completed sessions."""
    if len(history) < 26:
        return None
    closes = [x['close'] for x in history]
    avg = lambda xs: sum(xs)/len(xs)
    tr = [max(b['high']-b['low'], abs(b['high']-a['close']), abs(b['low']-a['close']))
          for a,b in zip(history,history[1:])]
    ma5, ma10, ma20 = avg(closes[-5:]), avg(closes[-10:]), avg(closes[-20:])
    prior_ma5, prior_ma10 = avg(closes[-6:-1]), avg(closes[-11:-1])
    volume_mean = avg([x['volume'] for x in history[-21:-1]])
    turnover = [x.get('turnover_twd') for x in history[-20:]]
    if any(x is None for x in turnover):
        return None
    excursions = [max(x['high'] for x in history[i+1:i+6])/history[i]['close']-1
                  for i in range(max(0,len(history)-35),len(history)-5)]
    return dict(close=closes[-1], ma5=ma5, ma10=ma10, ma20=ma20,
        ma20_rising=ma20>avg(closes[-25:-5]),
        cross=prior_ma5<=prior_ma10 and ma5>ma10 and ma5>prior_ma5,
        return5=closes[-1]/closes[-6]-1, return20=closes[-1]/closes[-21]-1,
        prior_low=history[-1]['low'], prior_high=history[-1]['high'],
        prior_resistance=max(x['high'] for x in history[-21:-1]),
        volume_ratio=history[-1]['volume']/volume_mean if volume_mean else 0,
        turnover20=avg(turnover), atr=avg(tr[-14:]),
        historical_5d_median=median(excursions) if excursions else 0,
        last_low=history[-1]['low'])


def eligible(profile, f, opening, in_pool):
    reasons = []
    if profile.pool=='archived' and not in_pool: reasons.append('OUTSIDE_ARCHIVED_POOL')
    if f['turnover20']<100_000_000: reasons.append('LIQUIDITY_BELOW_100M')
    gap = opening/f['close']-1
    if not profile.minimum_gap <= gap <= profile.maximum_gap: reasons.append('OPEN_GAP')
    if f['return5']>profile.maximum_return_5d: reasons.append('FIVE_DAY_OVEREXTENSION')
    if profile.require_prior_low and opening<f['prior_low']: reasons.append('OPEN_BELOW_PRIOR_LOW')
    family=profile.family
    signal = (family=='pool' or
        family=='cross' and f['cross'] or
        family=='trend' and f['close']>f['ma20'] and f['ma20_rising'] and f['return20']>0
            and 0<f['return5']<.15 and f['close']/f['ma5']<1.06 or
        family=='pullback' and f['ma20_rising'] and f['ma5']>f['ma20']
            and f['last_low']<=f['ma5']*1.015 and f['close']>=f['ma5']
            and 0<f['return20']<.35 or
        family=='breakout' and f['close']>f['prior_resistance'] and f['volume_ratio']>=1.3 or
        family=='rebound' and f['return20']<-.10 and f['return5']>0
            and f['close']>f['ma5'] and opening>=f['ma20'])
    if not signal: reasons.append('NO_FAMILY_SIGNAL')
    return reasons


def structural_levels(history, entry, atr):
    supports=[];targets=[]
    for a,b,c in zip(history,history[1:],history[2:]):
        if b['low']<a['low'] and b['low']<=c['low']: supports.append(b['low'])
        if b['high']>a['high'] and b['high']>=c['high']: targets.append(b['high'])
    supports.append(history[-1]['low'])
    targets.extend(max(b['high'] for b in history[-n:]) for n in (20,60))
    stops=[p for p in supports if p<entry and entry-p>=.6*atr]
    overhead=[p for p in targets if p>entry]
    return (max(stops),min(overhead)) if stops and overhead else (None,None)


def build_plan(profile, history, opening, in_pool, *, minimum_fee=1, slippage=.001):
    """A shadow proposal only. No today's high/low/close is accepted by this API."""
    f=features(history)
    if not f: return None, ['INSUFFICIENT_OR_INVALID_HISTORY']
    reasons=eligible(profile,f,opening,in_pool)
    if reasons: return None,reasons
    entry=legal_price(opening*(1+slippage),True)
    if profile.structural:
        stop,target=structural_levels(history,entry,f['atr'])
    else:
        stop=legal_price(entry*(1-profile.stop_fraction))
        target=legal_price(entry*(1+profile.target_fraction))
    if stop is None or target is None or not 0<stop<entry<target:
        return None,['STRUCTURAL_LEVELS_MISSING']
    max_qty=min(999,int(profile.position_budget/entry))
    best=None
    for qty in range(max_qty,0,-1):
        buy=entry*qty+commission(entry*qty,minimum_fee)
        loss=buy-net_sale(legal_price(stop*(1-slippage)),qty,minimum_fee)
        gain=net_sale(legal_price(target*(1-slippage)),qty,minimum_fee)-buy
        if buy<=profile.position_budget and loss<=profile.risk_budget:
            best=dict(entry=entry,stop=stop,target=target,qty=qty,buy_cost=buy,
                planned_net_upside=gain,planned_net_downside=loss,
                reward_risk=gain/loss if loss>0 else 0,features=f)
            break
    if not best: return None,['CAPITAL_OR_RISK_LIMIT']
    if best['planned_net_upside']<profile.minimum_net_upside: reasons.append('NET_UPSIDE_FLOOR')
    if best['reward_risk']<profile.minimum_reward_risk: reasons.append('REWARD_RISK_FLOOR')
    if reasons: return None,reasons
    # Ranking uses only prior completed prices/volume and today's opening gap.
    score=(min(f['return20'],.35)*2+min(f['return5'],.2)+min(f['volume_ratio'],3)*.02
           -abs(opening/f['close']-1)*2-f['atr']/entry*.2)
    if profile.family=='rebound':score=f['return5']-abs(opening/f['ma20']-1)
    return dict(best,score=score,profile=profile.name),[]
