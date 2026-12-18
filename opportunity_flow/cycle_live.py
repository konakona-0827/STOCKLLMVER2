"""Daily public information for one capped long-only FLOW entry. No broker access."""
from datetime import timedelta
from hashlib import sha256
import json
from math import isfinite
import threading
import time

from .common import ROOT, digest
from .cycle import accepts, cost_proxy, factors, growth, regime, size, target_move
from .data import plan_quote_problem

TERM = 20
SKILL = 'CYCLE20'


def public_json(url, params):
    try:
        import requests as client
    except ImportError:
        import httpx as client
    response = client.get(url,params=params,timeout=10)
    response.raise_for_status()
    return response.json()


def fetch(dataset, symbol, start, end):
    if symbol=='TAIEX':
        from datetime import date
        month=date.fromisoformat(start).replace(day=1)
        result=[]
        while month.isoformat()<=end:
            d=public_json('https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK',
                          dict(date=month.strftime('%Y%m01'),response='json'))
            col=d['fields'].index('發行量加權股價指數')
            for r in d['data']:
                year,m,day=map(int,r[0].split('/'))
                session=date(year+1911,m,day).isoformat()
                if start<=session<=end:
                    result.append(dict(date=session,close=float(r[col].replace(',',''))))
            month=(month+timedelta(days=32)).replace(day=1)
        return result
    params = dict(dataset=dataset, data_id=symbol, start_date=start, end_date=end)
    payload = public_json('https://api.finmindtrade.com/api/v4/data',params)
    if payload.get('status') != 200 or not payload.get('data'):
        raise ValueError('PUBLIC_DATA_UNAVAILABLE')
    data = payload['data']
    if any(r['stock_id'] != symbol or not start <= r['date'] <= end for r in data):
        raise ValueError('PUBLIC_DATA_SCOPE')
    return data


def members():
    raw = (ROOT/'reports/cycle_20261218/members.json').read_bytes().replace(b'\r\n', b'\n')
    if sha256(raw).hexdigest() != '4662bb388035ff0e0c4b99d144f02e9f251f3b734a2822086418876f4860cb0e':
        raise ValueError('CYCLE_UNIVERSE_CHANGED')
    return json.loads(raw)


def screen(ds, at, p, get=fetch):
    sessions = [d for d in ds['sessions'] if d<at.date().isoformat()][-61:]
    through = ds['manifest'].get('calendar_verified_through') or ds['manifest'].get('end','')
    if len(sessions)!=61 or through < (at.date()-timedelta(days=1)).isoformat():
        raise ValueError('CYCLE_CALENDAR_STALE')
    asof = sessions[-1]
    index = get('TaiwanStockPrice','TAIEX',sessions[0],asof)
    if [r['date'] for r in index]!=sessions:
        raise ValueError('CYCLE_INDEX_DATES')
    levels = [float(r['close']) for r in index]
    if not all(isfinite(x) and x>0 for x in levels):
        raise ValueError('CYCLE_INDEX_INVALID')
    state = regime(levels)
    info = dict(asof=asof, state=state, term=TERM, index_hash=digest(index), checked=0)
    if state!='BULL':
        return info, {}
    universe = members()
    history = {d:{} for d in sessions}
    for s in universe:
        if any(e.get('date') in history for e in ds['errors'].get(s,[])):
            continue
        for b in ds['grouped'].get(s,[]):
            if b['date'] in history and b['exchange']=='TWSE' and b['volume']>0:
                history[b['date']][s]=b
    rows=factors(list(history.values()),levels,universe,p)
    if len(rows)<20:
        raise ValueError('CYCLE_UNIVERSE_INCOMPLETE')
    approved={}
    for r in sorted(rows.values(),key=lambda x:(-x['rs'],-x['sector_rank'],x['symbol'])):
        if not accepts(r,state,'rotation') or r['ret10']>=.12 or r['close']>1.05*r['ma10']:
            continue
        s=r['symbol']
        bars=[book[s] for book in history.values()]
        rev=get('TaiwanStockMonthRevenue',s,(at.date()-timedelta(days=560)).isoformat(),asof)
        yoy=growth(rev,asof,True)
        info['checked']+=1
        if yoy is None or yoy<=0:
            continue
        buys=get('TaiwanStockInstitutionalInvestorsBuySell',s,sessions[-20],asof)
        by_day={d:{} for d in sessions[-20:]}
        for b in buys:
            by_day[b['date']][b['name']]=int(b['buy'])
        totals=[sum(v.values()) if len(v)==5 else None for v in by_day.values()]
        if not isfinite(yoy) or not all(n is not None and n>=0 for n in totals):
            continue
        r.update(growth=yoy, cost_proxy=cost_proxy(bars[-20:],totals), move=target_move(bars,TERM),
                 state=state, asof=asof, term=TERM, inputs=digest([index,buys,rev]))
        if accepts(r,state,'pilot'):
            approved[s]=r
    return info, approved


class Screen:
    """Do not stall position supervision while waiting for public data."""
    def __init__(self):
        self.key = self.worker = None
        self.info, self.rows = {}, {}
        self.retry = 0
        self.lock = threading.Lock()

    def poll(self, ds, at, p):
        key=(id(ds),ds.get('manifest_sha256'),at.date())
        with self.lock:
            if key!=self.key:
                self.key, self.info, self.rows, self.retry = key, {'state':'PENDING'}, {}, 0
            if time.monotonic()>=self.retry and not (self.worker and self.worker.is_alive()):
                def run():
                    try:
                        info, rows = screen(ds,at,p)
                        retry = float('inf')
                    except Exception as exc:
                        status = getattr(getattr(exc,'response',None),'status_code',None)
                        info, rows = dict(state='UNAVAILABLE',error=type(exc).__name__,http_status=status), {}
                        retry = time.monotonic()+(3600 if status in (402,429) else 300)
                    with self.lock:
                        if self.key==key:
                            self.info,self.rows,self.retry=info,rows,retry
                self.worker=threading.Thread(target=run,name='cycle-evidence',daemon=True)
                self.worker.start()
            return self.info,self.rows


def routes(row, q, p, account):
    if (not q or q.get('low') is None or p['holding_sessions']!=TERM or
            account.get('held_qty') or account.get('pending_execution') or account.get('order_replan')):
        return []
    e=size(row,q['ask'],q['bid'],p,account['available_cash_twd'],
           max(20,account.get('minimum_fee_reserve_twd',0)),q['low'])
    if not e:
        return []
    def level(price,kind):
        return dict(price=price,kind=kind,date=row['asof'],known_on=row['asof'])
    route=dict(entry=e['entry'],stop=level(e['stop'],'CYCLE_ATR'),
               target=level(e['target'],'CYCLE_20_SESSION_EXCURSION_P75'),
               economics=e,kind='CYCLE20_ASK',eligible=True,blockers=[],
               target_distance_atr=(e['target']-e['entry'])/row['atr'],
               target_required_return=e['target']/e['entry']-1,existing_modeled_risk_twd=0,
               allocation_remaining_twd=account['available_cash_twd'],
               waiting_for='RESEARCH_AND_EXECUTION_DATA',requires_resistance_and_horizon_review=True)
    if plan_quote_problem(route,q):
        return []
    return [dict(route,route_id=digest(route)[:16])]
