"""Rolling quarterly evaluation: no fitted choice uses exits on or after selection day."""
import json
from collections import Counter, defaultdict
from statistics import fmean

from opportunity_flow.cycle import RULES, TERMS, accepts, allocation, cost_proxy, factors, growth, regime, size, target_move
from opportunity_flow.common import policy
from research.rolling_trade.cycle_data import CACHE, OUT, universe
from research.rolling_trade.adaptive import write_csv
from research.rolling_trade.policy import tick
from research.rolling_trade.rotation_study import sell

START='2022-01-01'


def quarter(d):
    return d[:4]+'Q'+str((int(d[5:7])-1)//3+1)


def load(members):
    def read(s,n):
        data=json.loads((CACHE/f'{s}_{n}.json').read_bytes())['data']
        if any(r['stock_id']!=s for r in data):
            raise ValueError(s)
        return data
    prices={r['date']:r['close'] for r in read('TAIEX',0)}
    books={d:{} for d in sorted(prices)}
    revenue,flow={},{}
    for s in members:
        for b in read(s,0):
            d=b['date']
            if d in books and 0<b['min']<=min(b['open'],b['close'])<=max(b['open'],b['close'])<=b['max'] and b['Trading_Volume']>0:
                books[d][s]=dict(open=b['open'],close=b['close'],high=b['max'],low=b['min'],
                                 volume=b['Trading_Volume'],turnover_twd=b['Trading_money'])
        gross=defaultdict(dict)
        for r in read(s,1):
            gross[r['date']][r['name']]=r['buy']
        flow[s]={d:sum(v.values()) for d,v in gross.items() if len(v)==5}
        revenue[s]=read(s,2)
    return books,[prices[d] for d in books],flow,revenue


def prepare(members,books,index,flow,revenue,p):
    days=list(books)
    records={}
    for i in range(61,len(days)):
        d=days[i]
        prior=days[i-61:i]
        hist=[books[t] for t in prior]
        state=regime(index[i-61:i])
        rows=[]
        for s,row in factors(hist,index[i-61:i],members,p).items():
            if not accepts(row,state,'strength'):
                continue
            bars=[b[s] for b in hist]
            row.update(asof=prior[-1],cost_proxy=cost_proxy(bars[-20:],[flow[s].get(t) for t in prior[-20:]]),
                       growth=growth(revenue[s],prior[-1]),verified_growth=growth(revenue[s],prior[-1],True),
                       moves={h:target_move(bars,h) for h in TERMS})
            rows.append(row)
        records[d]=(state,sorted(rows,key=lambda r:(-r['rs'],-r['sector_rank'],r['symbol'])))
    return records


def simulate(books,records,p,schedule,strict=False):
    cash=p['capital_twd']
    held={}
    trades=[]
    curve=[]
    for d,(state,rows) in records.items():
        key=schedule.get(quarter(d),'cash')
        limit=0
        if key!='cash':
            rule,term=key.split('_')
            term=int(term)
            limit=allocation(state,rule)
            opened=0
            for raw in rows:
                if len(held)>=limit or opened>=2:
                    break
                row=dict(raw,growth=raw['verified_growth']) if strict else raw
                s=row['symbol']
                if not accepts(row,state,rule) or s in held or any(h['sector']==row['sector'] for h in held.values()):
                    continue
                b=books[d].get(s)
                if not b:
                    continue
                ask=b['open']
                move=row['moves'][term]
                e=size(dict(row,move=move),ask,ask-tick(ask-.001),p,cash)
                if not e:
                    continue
                cash-=e['invested_twd']
                held[s]=dict(symbol=s,sector=row['sector'],day=d,state=state,arm=key,age=0,term=term,
                             entry=ask,initial=e['stop'],target=e['target'],qty=e['quantity'],cost=e['invested_twd'],
                             spread=e['spread_reserve'],rs=row['rs'],sector_rank=row['sector_rank'],
                             growth=row['growth'],proxy=row['cost_proxy'],last=ask)
                opened+=1
        marked=0
        for s,h in list(held.items()):
            h['age']+=1
            b=books[d].get(s)
            if not b:
                h['gap']=True
                marked+=h['cost']+sell(h,h['last'],p)
                continue
            h['last']=b['close']
            if b['open']<=h['initial']:
                price,reason=b['open'],'GAP_STOP'
            elif b['open']>=h['target']:
                price,reason=h['target'],'TARGET'
            elif b['low']<=h['initial']:
                price,reason=h['initial'],'BOTH_STOP' if b['high']>=h['target'] else 'STOP'
            elif b['high']>=h['target']:
                price,reason=h['target'],'TARGET'
            elif h['age']>=h['term']:
                price,reason=b['close'],'TIME'
            else:
                marked+=h['cost']+sell(h,h['last'],p)
                continue
            net=sell(h,price,p)
            trades.append(dict(h,exit=d,reason=reason,price=price,net=net,stress=sell(h,price,p,True)))
            cash+=h['cost']+net
            del held[s]
        curve.append(dict(day=d,state=state,arm=key,limit=limit,positions=len(held),
                          cash=round(cash,4),equity=round(cash+marked,4)))
    return trades, curve, list(held.values())


def schedule_for(day,days,arms):
    cutoff=[d for d in days if d<day][-252:]
    candidates={}
    for key,trades in arms.items():
        sample=[r for r in trades if cutoff[0]<=r['exit']<day and not r.get('gap')]
        if len(sample)<12:
            continue
        stress=sum(t['stress'] for t in sample)
        best=Counter()
        for t in sample:
            best[t['symbol']]+=t['net']
        ex=sum(best.values())-max(best.values())
        if min(stress,ex)>0:
            candidates[key]=min(stress,ex)
    return max(candidates,key=candidates.get,default='cash')


def summary(trades,curve,held):
    closed=[t for t in trades if t['exit']>=START]
    years=Counter()
    states=Counter()
    symbols=Counter()
    for t in closed:
        years[t['exit'][:4]]+=t['net']
        states[t['state']]+=t['net']
        symbols[t['symbol']]+=t['net']
    base=[c['equity'] for c in curve if c['day']<START][-1]
    peak=base
    dd=0
    for c in curve:
        if c['day']>=START:
            peak=max(peak,c['equity'])
            dd=max(dd,1-c['equity']/peak)
    net=round(sum(years.values()),2)
    stress=round(sum(t['stress'] for t in closed),2)
    ex=round(net-max([0,*symbols.values()]),2)
    yearly={str(y):round(years[str(y)],2) for y in range(2022,2027)}
    return dict(n=len(closed),wins=sum(t['net']>0 for t in closed),net=net,stress=stress,
                equity_change=round(curve[-1]['equity']-base,2),dd=round(dd*100,2),open=len(held),
                without_best=ex,years=yearly,states={k:round(v,2) for k,v in states.items()},
                gaps=sum(bool(t.get('gap')) for t in closed),
                consistent=min(yearly.values())>0 and min(stress,ex)>0 and dd<=.05 and len(closed)>=60)


def run():
    members,hashes=universe()
    books,index,flow,revenue=load(members)
    p=policy()
    records=prepare(members,books,index,flow,revenue,p)
    quarters={quarter(d):d for d in reversed(records) if d>=START}
    out={}
    all_trades=[]
    for strict in (False,True):
        prefix='strict' if strict else 'lag'
        arms={}
        for rule in RULES:
            for h in TERMS:
                key=f'{rule}_{h}'
                if strict and rule in ('strength','rotation','institution'):
                    arms[key]=baseline[key]
                    out[prefix+'_'+key]=out['lag_'+key]
                    continue
                t,c,o=simulate(books,records,p,dict.fromkeys(quarters,key),strict)
                # Populate the first trailing window with closed 2021 examples.
                # Capital starts fresh for each evaluated 2022-26 portfolio.
                warm={d:v for d,v in records.items() if d<START}
                prior,_,_=simulate(books,warm,p,dict.fromkeys(map(quarter,warm),key),strict)
                arms[key]=prior+t
                out[prefix+'_'+key]=summary(t,c,o)
                if not strict or rule=='pilot':
                    all_trades.extend(dict(strategy=prefix+'_'+key,**r) for r in t)
        if not strict:
            baseline=arms
        schedule={q:schedule_for(d,list(books),arms) for q,d in sorted(quarters.items())}
        t,c,o=simulate(books,records,p,schedule,strict)
        out[prefix+'_walk']=dict(summary(t,c,o),schedule=schedule)
        write_csv(OUT/(prefix+'_equity.csv'),c)
        all_trades.extend(dict(strategy=prefix+'_walk',**r) for r in t)
    write_csv(OUT/'trades.csv',all_trades)
    write_csv(OUT/'regime.csv',[dict(day=d,asof=list(books)[list(books).index(d)-1],
              state=st,qualified=len(rows),pilot_matches=sum(accepts(dict(r,growth=r['verified_growth']),st,'pilot') for r in rows))
              for d,(st,rows) in records.items() if d>=START])
    write_csv(OUT/'comparison.csv',[dict(strategy=k,**{f:n[f] for f in
              ('n','wins','net','stress','dd','without_best','equity_change','open','gaps','consistent')},
              **n['years'],**n['states']) for k,n in out.items()])
    for name,obj in [('sources',hashes),('results',out),('members',members)]:
        (OUT/(name+'.json')).write_text(json.dumps(obj,indent=2,sort_keys=True)+'\n',encoding='utf8',newline='\n')
    for k,v in out.items():
        print(k,v['n'],v['net'],v['stress'],v['dd'],list(v['years'].values()),v['consistent'])


if __name__=='__main__':
    OUT.mkdir(exist_ok=True,parents=True)
    run()
