"""Daily OHLC scenario engine, explicitly not an odd-lot fill backtest."""
from collections import Counter

from .policy import build_plan, commission, legal_price, net_sale


def exit_event(position, bar, session_index, *, slippage=.001):
    """Prior completed highs set trailing stops; never ratchet on today's high."""
    if session_index<=position['entry_index']:
        return None
    p=position['profile'];stop=position['stop'];peak=position['peak']
    trailing = p.trail_fraction and peak>=position['entry']*(1+p.trail_activation)
    if trailing: stop=max(stop,legal_price(peak*(1-p.trail_fraction)))
    reason=None;price=None
    if bar['open']<=stop:reason,price='GAP_BELOW_STOP',bar['open']
    elif bar['open']>=position['target']:reason,price='GAP_ABOVE_TARGET',bar['open']
    elif session_index-position['entry_index']>p.holding_sessions:
        reason,price='TIME_REVIEW_NEXT_OPEN',bar['open']
    elif bar['low']<=stop:
        reason,price=('TRAILING_STOP' if trailing and stop>position['stop'] else 'STOP'),stop
        if bar['high']>=position['target']:reason='BOTH_TOUCHED_STOP_FIRST'
    elif bar['high']>=position['target']:reason,price='TARGET',position['target']
    if reason:
        return dict(reason=reason,price=legal_price(price*(1-slippage)),
                    ambiguity=reason=='BOTH_TOUCHED_STOP_FIRST')
    return None


def make_position(plan, profile, symbol, day, index):
    return dict(plan,symbol=symbol,entry_day=day,entry_index=index,
                peak=plan['entry'],profile=profile)


def summarize_run(result, start):
    curve=[r for r in result['curve'] if r['day']>=start]
    before=[r for r in result['curve'] if r['day']<start]
    opening=before[-1]['equity'] if before else result['capital']
    trades=[r for r in result['trades'] if r['exit_day']>=start]
    peak=opening;dd=0
    for r in curve:
        peak=max(peak,r['equity']);dd=max(dd,peak-r['equity'])
    wins=[x['net_pnl'] for x in trades if x['net_pnl']>0]
    losses=[x['net_pnl'] for x in trades if x['net_pnl']<=0]
    return dict(net_equity_change=round(curve[-1]['equity']-opening,4) if curve else 0,
        realized_net=round(sum(x['net_pnl'] for x in trades),4),
        closed=len(trades),wins=len(wins),losses=len(losses),
        win_rate=len(wins)/len(trades) if trades else None,
        mean_win=sum(wins)/len(wins) if wins else None,
        mean_loss=sum(losses)/len(losses) if losses else None,
        max_drawdown_twd=round(dd,4),open_positions=len(result['open_positions']),
        end_equity=curve[-1]['equity'] if curve else opening,
        new_entries=sum(x['day']>=start for x in result['entries']))


def simulate(book, sessions, pools, profiles_by_day, *, minimum_fee=1, capital=10000,
             cash_reserve=5000, maximum_positions=3, slippage=.001):
    """Cash-constrained portfolio; sale proceeds settle after two later sessions.

    All executions are regular-market daily price proxies, including gap fills.
    Missing bars freeze valuations and prevent orders; they do not become zeros.
    """
    cash=capital;pending=[];held={};trades=[];entries=[];curve=[];blocked=Counter()
    last_mark={}
    lookup={s:{b['date']:b for b in bars} for s,bars in book.items()}
    for index,day in enumerate(sessions):
        settled=[p for p in pending if p[0]<=index]
        cash+=sum(p[1] for p in settled);pending=[p for p in pending if p[0]>index]
        for symbol,position in list(held.items()):
            bar=lookup[symbol].get(day)
            if not bar:
                blocked['HELD_MISSING_BAR']+=1;continue
            event=exit_event(position,bar,index,slippage=slippage)
            if event:
                proceeds=net_sale(event['price'],position['qty'],minimum_fee)
                pending.append((index+2,proceeds))
                trades.append(dict(symbol=symbol,entry_day=position['entry_day'],exit_day=day,
                    profile=position['profile'].name,entry=position['entry'],exit=event['price'],
                    qty=position['qty'],net_pnl=round(proceeds-position['buy_cost'],4),
                    reason=event['reason'],ambiguity=event['ambiguity']))
                del held[symbol]
            else:
                position['peak']=max(position['peak'],bar['high'])
        profile=profiles_by_day[day];proposals=[]
        for symbol,bars in book.items():
            if symbol in held:continue
            bar=lookup[symbol].get(day)
            if not bar:continue
            # Features are available before the session. Today's outcomes never enter.
            history=[b for b in bars if b['date']<day and b.get('retrieved_at','')<day][-60:]
            if len(history)<26 or history[-1]['date']!=previous_session(book,day,sessions,index):
                blocked['HISTORY_STALE_OR_SHORT']+=1;continue
            expected=[d for d in book_sessions(book) if d<day][-len(history):]
            if [b['date'] for b in history]!=expected:
                blocked['HISTORY_GAP']+=1;continue
            plan,reasons=build_plan(profile,history,bar['open'],symbol in pools.get(day,set()),
                                    minimum_fee=minimum_fee,slippage=slippage)
            if plan:proposals.append((plan['score'],symbol,plan))
            else:blocked.update(reasons)
        for score,symbol,plan in sorted(proposals,key=lambda x:(-x[0],x[1])):
            if len(held)>=maximum_positions:
                blocked['PORTFOLIO_SLOTS']+=1;continue
            if cash-plan['buy_cost']<cash_reserve-1e-8:
                blocked['CASH_RESERVE_OR_UNSETTLED_PROCEEDS']+=1;continue
            held[symbol]=make_position(plan,profile,symbol,day,index)
            # Entry-day high may precede the fill; do not use it to ratchet the stop.
            cash-=plan['buy_cost']
            entries.append(dict(day=day,symbol=symbol,profile=profile.name,score=score,
                entry=plan['entry'],qty=plan['qty'],in_original_pool=symbol in pools.get(day,set())))
        liquidation=0;missing_marks=[]
        for symbol,pos in held.items():
            b=lookup[symbol].get(day)
            if b:last_mark[symbol]=b['close']
            mark=last_mark.get(symbol,pos['entry'])
            liquidation+=net_sale(legal_price(mark*(1-slippage)),pos['qty'],minimum_fee)
            if not b:missing_marks.append(symbol)
        equity=cash+sum(p[1] for p in pending)+liquidation
        curve.append(dict(day=day,equity=round(equity,4),cash=round(cash,4),
            unsettled=round(sum(p[1] for p in pending),4),holdings=len(held),
            missing_marks=missing_marks,profile=profile.name))
    return dict(capital=capital,curve=curve,trades=trades,entries=entries,
        open_positions=[dict(symbol=s,entry_day=p['entry_day'],entry=p['entry'],qty=p['qty'],
                             profile=p['profile'].name) for s,p in held.items()],blocked=dict(blocked))


_session_cache=(None,[])


def book_sessions(book):
    global _session_cache
    if _session_cache[0] is not book:
        _session_cache=(book,sorted({b['date'] for bars in book.values() for b in bars}))
    return _session_cache[1]


def previous_session(book,day,sessions,index):
    dates=book_sessions(book)
    prior=[d for d in dates if d<day]
    return prior[-1] if prior else None


def choose_rolling(day, prior_runs, default, *, lookback=10):
    """Pick using only equity observations strictly before today's decision."""
    choices=[]
    for name,run in prior_runs.items():
        full=[x for x in run['curve'] if x['day']<day]
        known=full[-lookback-1:]
        if len(known)<2:continue
        opening=run.get('capital',10000) if len(full)<=lookback else known[0]['equity']
        delta=known[-1]['equity']-opening
        peak=opening;dd=0
        for row in known:
            peak=max(peak,row['equity']);dd=max(dd,peak-row['equity'])
        score=delta-.5*dd
        choices.append((score,name,known[-1]['day']))
    if not choices:return dict(profile=default,score=None,last_outcome_day=None)
    score,name,last=max(choices,key=lambda x:(x[0],x[1]))
    return dict(profile=name,score=round(score,4),last_outcome_day=last)


def stable_choices(sessions,runs,default,*,minimum_days=3,minimum_edge=100,minimum_hold=3):
    """Reduce churn, without rewriting incumbent positions or inspecting today."""
    current=default;last_switch=-minimum_hold;result={}
    for index,day in enumerate(sessions):
        proposed=choose_rolling(day,runs,default)
        known=[x for x in runs[current]['curve'] if x['day']<day]
        incumbent=choose_rolling(day,{current:runs[current]},default)
        advantage=(proposed['score'] or 0)-(incumbent['score'] or 0)
        allowed=(len(known)>=minimum_days and index-last_switch>=minimum_hold
                 and advantage>=minimum_edge and proposed['profile']!=current)
        if allowed:current=proposed['profile'];last_switch=index
        result[day]=dict(profile=current,last_outcome_day=known[-1]['day'] if known else None,
            challenger=proposed['profile'],advantage=round(advantage,4),switched=allowed)
    return result


def simulate_quotes(book,sessions,pools,quotes,profiles_by_day,*,minimum_fee=1,
                    capital=10000,cash_reserve=5000,maximum_positions=3,slippage=.001):
    """Sparse historical odd-lot books: ask entry, bid exit, no depth proof.

    Decisions occur at received_at, not the older exchange timestamp. Missing
    intervening observations never count as a verified untouched stop/target.
    Results are book-supported scenarios, not reconstructed actual fills.
    """
    from itertools import groupby
    cash=capital;pending=[];held={};trades=[];entries=[];curve=[];blocked=Counter()
    day_index={d:i for i,d in enumerate(sessions)};marks={};last_books={}
    by_day={d:[] for d in sessions}
    for q in quotes:
        if q['received_at'][:10] in by_day:by_day[q['received_at'][:10]].append(q)
    for day in sessions:
        i=day_index[day]
        cash+=sum(value for due,value in pending if due<=i)
        pending=[(due,value) for due,value in pending if due>i]
        for received,group in groupby(sorted(by_day[day],key=lambda x:(x['received_at'],x['symbol'])),key=lambda q:q['received_at']):
            batch=list(group);candidates=[]
            for q in batch:
                s=q['symbol'];last_books[s]=q;marks[s]=q['bid']
                if s not in held:continue
                p=held[s];profile=p['profile'];peak=p['peak'];stop=p['stop']
                if profile.trail_fraction and peak>=p['entry']*(1+profile.trail_activation):
                    stop=max(stop,legal_price(peak*(1-profile.trail_fraction)))
                reason=None
                if i>p['entry_index']:
                    if q['bid']<=stop:reason='OBSERVED_BID_RISK_EXIT'
                    elif q['bid']>=p['target']:reason='OBSERVED_BID_TARGET_EXIT'
                    elif i-p['entry_index']>profile.holding_sessions:reason='TIME_REVIEW_AT_OBSERVED_BID'
                if reason:
                    px=legal_price(q['bid']*(1-slippage));proceeds=net_sale(px,p['qty'],minimum_fee)
                    pending.append((i+2,proceeds));trades.append(dict(symbol=s,entry_day=p['entry_day'],exit_day=day,
                        entry_at=p['entry_at'],exit_at=received,entry=p['entry'],exit=px,qty=p['qty'],
                        net_pnl=round(proceeds-p['buy_cost'],4),profile=profile.name,reason=reason,
                        actual_fill_verified=False,coverage='SPARSE_BOOKS_MAY_MISS_EARLIER_EXIT'))
                    del held[s]
                elif i>p['entry_index']:p['peak']=max(peak,q['bid'])
            profile=profiles_by_day[day]
            for q in batch:
                s=q['symbol']
                if s in held or s not in book:continue
                # Keep the original quote session gate, with no same-event re-entry.
                if any(t['symbol']==s and t['exit_at']==received for t in trades):continue
                time=q['at'][11:16]
                if not '09:00'<=time<'13:30':continue
                history=[b for b in book[s] if b['date']<day and b.get('retrieved_at','')<day][-60:]
                expected=[d for d in book_sessions(book) if d<day][-len(history):]
                if not history or [b['date'] for b in history]!=expected:continue
                plan,reasons=build_plan(profile,history,q['ask'],s in pools.get(day,set()),
                    minimum_fee=minimum_fee,slippage=slippage)
                if plan:candidates.append((plan['score'],s,plan,q))
                else:blocked.update(reasons)
            for score,s,plan,q in sorted(candidates,key=lambda x:(-x[0],x[1])):
                if s in held:continue
                if len(held)>=maximum_positions:blocked['SLOTS']+=1;continue
                if cash-plan['buy_cost']<cash_reserve:blocked['CASH_OR_SETTLEMENT']+=1;continue
                p=make_position(plan,profile,s,day,i);p['entry_at']=received;held[s]=p
                cash-=plan['buy_cost'];entries.append(dict(day=day,symbol=s,entry_at=received,
                    entry=plan['entry'],qty=plan['qty'],profile=profile.name,
                    actual_fill_verified=False))
        liquidation=sum(net_sale(legal_price(marks[s]*(1-slippage)),p['qty'],minimum_fee) for s,p in held.items())
        stale=[s for s in held if last_books[s]['received_at'][:10]!=day]
        equity=cash+sum(value for _,value in pending)+liquidation
        curve.append(dict(day=day,equity=round(equity,4),cash=round(cash,4),
            unsettled=round(sum(x[1] for x in pending),4),holdings=len(held),
            stale_valuation_symbols=stale,profile=profiles_by_day[day].name))
    return dict(capital=capital,trades=trades,entries=entries,curve=curve,blocked=dict(blocked),
        open_positions=[dict(symbol=s,entry=p['entry'],qty=p['qty'],last_bid=marks[s],
                             last_book_at=last_books[s]['received_at']) for s,p in held.items()])


def single_outcome(symbol,day,plan,profile,bars,sessions,*,minimum_fee=1,slippage=.001):
    idx=sessions.index(day);pos=make_position(plan,profile,symbol,day,idx)
    by={b['date']:b for b in bars};missing=[]
    for i in range(idx+1,len(sessions)):
        d=sessions[i];bar=by.get(d)
        if not bar:
            missing.append(d);continue
        if missing:
            return dict(status='UNSCORABLE_MISSING_PATH',missing_days=missing,net_pnl=None)
        event=exit_event(pos,bar,i,slippage=slippage)
        if event:
            return dict(status='CLOSED_PROXY',exit_day=d,exit=event['price'],reason=event['reason'],
                net_pnl=round(net_sale(event['price'],pos['qty'],minimum_fee)-pos['buy_cost'],4))
        pos['peak']=max(pos['peak'],bar['high'])
    last=by.get(sessions[-1])
    if not last or missing:return dict(status='UNSCORABLE_MISSING_PATH',net_pnl=None,missing_days=missing)
    mark=legal_price(last['close']*(1-slippage))
    return dict(status='OPEN_CENSORED_MARK',exit_day=None,mark_day=sessions[-1],mark_price=mark,
                reason='HORIZON_NOT_FINISHED',net_pnl=round(net_sale(mark,pos['qty'],minimum_fee)-pos['buy_cost'],4))
