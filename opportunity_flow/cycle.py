"""Completed-session evidence shared by the quarterly study and live entry screen."""
from math import ceil, isfinite
from statistics import median, fmean
from collections import defaultdict

from opportunity_flow.rotation import ranks
from opportunity_flow.engine import economics
from research.rolling_trade.policy import legal_price

RULES = ('strength', 'rotation', 'institution', 'growth', 'combined', 'adaptive', 'pilot')
TERMS = (10, 15, 20)


def regime(index):
    if len(index)<51 or min(index[-51:])<=0:
        return 'UNKNOWN'
    fast, slow = fmean(index[-20:]), fmean(index[-50:])
    if index[-1] > fast > slow and fast > fmean(index[-30:-10]):
        return 'BULL'
    if index[-1] < fast < slow and fast < fmean(index[-30:-10]):
        return 'BEAR'
    return 'MIXED'


def allocation(state, rule):
    if rule=='pilot':
        return int(state=='BULL')
    # Each slot consumes no more than 10% of strategy capital.
    return {'BULL':5, 'MIXED':2, 'BEAR':0}.get(state,0) if rule=='adaptive' else 5


def growth(records, asof, strict=False):
    """Month t is not used before t+2 even if publication was earlier."""
    y,m = map(int,asof[:7].split('-'))
    latest = y*12+m-2
    values = {}
    for r in records:
        key = int(r['revenue_year'])*12+int(r['revenue_month'])
        pub = (r.get('create_time') or '')[:10]
        if key>latest or pub>asof or (strict and key>=latest-2 and not pub):
            continue
        value = r.get('revenue')
        if value is not None and float(value)>0:
            values[key]=float(value)
    if any(latest-j not in values for j in (0,1,2,12,13,14)):
        return None
    now = sum(values[latest-j] for j in range(3))
    prior = sum(values[latest-j-12] for j in range(3))
    return round(now/prior-1,6)


def cost_proxy(bars, buys):
    if len(bars)!=20 or len(buys)!=20 or any(x is None for x in buys):
        return None
    if any(b['volume']<=0 or not b.get('turnover_twd') for b in bars):
        return None
    vwap = [b['turnover_twd']/b['volume'] for b in bars]
    if any(not b['low']*.98<=v<=b['high']*1.02 for b,v in zip(bars,vwap)):
        return None
    total = sum(buys)
    return round(sum(v*n for v,n in zip(vwap,buys))/total,4) if total>0 else None


def factors(books, index, members, p):
    if len(books)!=61 or len(index)!=61:
        raise ValueError('61 completed sessions required')
    peers=defaultdict(list)
    rows={}
    for s,k in members.items():
        bars=[book.get(s) for book in books]
        if not all(bars):
            continue
        closes=[b['close'] for b in bars]
        ret10=closes[-1]/closes[-11]-1
        ret20=closes[-1]/closes[-21]-1
        peers[k].append((ret10,ret20))
        if (fmean(b['volume'] for b in bars[-20:])<p['minimum_average_volume_shares'] or
            fmean(b['turnover_twd'] or 0 for b in bars[-20:])<p['minimum_average_turnover_twd']):
            continue
        atr=fmean(max(b['high'],a['close'])-min(b['low'],a['close'])
                  for a,b in zip(bars[-15:-1],bars[-14:]))
        if atr<=0 or not isfinite(atr):
            continue
        rows[s]=dict(symbol=s,sector=k,ret10=ret10,ret20=ret20,atr=atr,close=closes[-1],
                     ma10=fmean(closes[-10:]),ma20=fmean(closes[-20:]),prior_low=bars[-1]['low'])
    rs=ranks({s:.6*r['ret20']+.4*r['ret10'] for s,r in rows.items()})
    groups={k:(median(x[0] for x in v),median(x[1] for x in v)) for k,v in peers.items() if len(v)>=3}
    sr=ranks({k:.6*a+.4*b for k,(a,b) in groups.items()})
    result={}
    for s,r in rows.items():
        k=r['sector']
        if k not in sr:
            continue
        a,b=groups[k]
        result[s]=dict(r, rs=rs[s],sector_rank=sr[k], sector10=a, sector20=b,
                       sector_accel=a-((1+b)/(1+a)-1),
                       excess=r['ret20']-(index[-1]/index[-21]-1))
    return result


def accepts(row, state, rule):
    if rule not in RULES:
        raise ValueError(rule)
    if not (row['rs']>=.7 and row['excess']>0 and row['ret10']>0 and
            row['close']>row['ma10']>row['ma20']):
        return False
    rotating=(row['sector_rank']>=.5 and row['sector10']>0 and row['ret20']>row['sector20']
              and (row['sector_accel']>0 or row['sector_rank']>=.75))
    cost=row.get('cost_proxy')
    supported=bool(cost and 1<=row['close']/cost<=1.15)
    growing=row.get('growth') is not None and row['growth']>0
    if rule=='pilot':
        return (state=='BULL' and rotating and supported and growing
                and row['ret10']<.12 and row['close']<=1.05*row['ma10'])
    return {'strength':True, 'rotation':rotating, 'institution':supported, 'growth':growing,
            'combined':rotating and supported and growing,
            'adaptive':rotating and ((supported or growing) if state=='BULL' else
                                     (state=='MIXED' and supported and growing))}[rule]


def target_move(bars, term):
    if term not in TERMS or len(bars)<60:
        raise ValueError('Incomplete target history')
    bars=bars[-60:]
    moves=sorted(max(b['high'] for b in bars[i:i+term])/bars[i]['open']-1
                 for i in range(len(bars)-term+1))
    return min(.18,moves[ceil(.75*len(moves))-1])


def size(row, ask, bid, p, cash, reserve=20, low=None):
    if not (0<bid<=ask and .97<=ask/row['close']<=1.04 and ask>=row['prior_low']):
        return None
    spread=round(ask-bid,6)
    stop=legal_price(ask-max(row['atr']*1.25,2*spread))
    target=legal_price(ask*(1+row['move']))
    if not spread<stop<bid<=ask<target or (low is not None and low<=stop):
        return None
    cap=min(1000,cash,p['capital_twd']*.1,p['capital_twd']*p['allocation_fraction'])
    risk=min(50,p['capital_twd']*p['maximum_position_risk_fraction'])
    for qty in range(min(999,int((cap-reserve)/ask),int(risk/(ask-stop))+1),0,-1):
        e=economics(ask,stop,target,qty,spread,p)
        if e['modeled_loss_twd']>risk or e['invested_twd']>cap:
            continue
        if (e['net_profit_twd']>=p['minimum_net_profit_twd'] and
            e['net_return']>=p['minimum_net_return'] and (e['reward_risk'] or 0)>=p['minimum_reward_risk']):
            return e
    return None
