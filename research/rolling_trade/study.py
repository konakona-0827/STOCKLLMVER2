"""Freeze local evidence, compare hypotheses, and publish a reproducible study.

Run: python -m research.rolling_trade.study --source <live-checkout> --output <new-dir>
No broker/model/network API, credential file, or live-setting mutation is used.
"""
import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3

from .policy import (Profile, build_plan, commission, features, legal_price,
                     net_sale, profiles)
from .replay import (choose_rolling, make_position, single_outcome, simulate,
                     simulate_quotes, stable_choices, summarize_run)

TW=timezone(timedelta(hours=8))
DAYS=('2026-12-01','2026-12-02','2026-12-03','2026-12-04','2026-12-07')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path,data):
    Path(path).write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf8')


def csv_save(path,rows):
    if not rows:return
    columns=list(dict.fromkeys(k for r in rows for k in r))
    with Path(path).open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,columns);writer.writeheader()
        for r in rows:
            writer.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else v
                             for k,v in r.items()})


def connect(path):
    c=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True);c.execute('BEGIN')
    return c


def freeze(source):
    """Whitelist normalized prices/plans; no raw account or broker payload leaves."""
    source=Path(source);dataset=source/'local_data/modular_strategy_market'
    manifest_bytes=(dataset/'manifest.json').read_bytes();manifest=json.loads(manifest_bytes)
    for name,expected in manifest['files'].items():
        if sha(dataset/name)!=expected:raise ValueError('DATASET_HASH_MISMATCH:'+name)
    book=defaultdict(list)
    for row in csv.DictReader((dataset/'bars.csv').open(encoding='utf-8-sig',newline='')):
        symbol=row['symbol']
        if not (len(symbol)==4 and symbol.isdigit() and symbol[0]!='0'):continue
        if row['date']>DAYS[-1]:continue
        try:
            b={k:float(row[k]) for k in ('open','high','low','close','volume')}
            if not 0<b['low']<=min(b['open'],b['close'])<=max(b['open'],b['close'])<=b['high']:continue
            b.update(date=row['date'],retrieved_at=row['retrieved_at'],
                     turnover_twd=float(row['turnover_twd']) if row['turnover_twd'] else None)
            book[symbol].append(b)
        except ValueError:continue
    if (dataset/'manifest.json').read_bytes()!=manifest_bytes:
        raise ValueError('DATASET_CHANGED_DURING_FREEZE')
    for bars in book.values():bars.sort(key=lambda b:b['date'])
    pools={};pool_sources={};quotes={};candidate_states=defaultdict(Counter);candidate_reasons=defaultdict(Counter)
    def quote(symbol,q,received,origin):
        try:
            ts=datetime.fromisoformat(q['quote_timestamp']);rt=datetime.fromisoformat(received)
            if ts.tzinfo is None or rt.tzinfo is None or ts.date().isoformat() not in DAYS:return
            if ts.date()!=rt.date() or not 0<=(rt-ts).total_seconds()<=120:return
            if not 0<float(q['bid'])<=float(q['ask']):return
            key=(symbol,q['quote_timestamp'],float(q['bid']),float(q['ask']))
            row=dict(symbol=symbol,at=q['quote_timestamp'],received_at=received,
                bid=float(q['bid']),ask=float(q['ask']),last_price=q.get('last_price'),origin=origin)
            if key not in quotes or received<quotes[key]['received_at']:quotes[key]=row
        except (KeyError,ValueError,TypeError):return
    for day in DAYS:
        folder=source/'reports/trading_daily'/day
        reports=sorted(folder.glob('postclose*'))
        if not reports:raise ValueError('ARCHIVED_REPORT_REQUIRED:'+day)
        selected=read(reports[-1]/'daily_selection.json')
        selection=selected.get('selection',{})
        if not selection.get('signal_symbols'):
            selection=(selected.get('archived_intraday_selection') or {}).get('selection',{})
        if not selection.get('signal_symbols'):raise ValueError('ARCHIVED_POOL_REQUIRED:'+day)
        pools[day]=sorted(set(selection['signal_symbols'])|set(selected.get('seed_watchlist',[])))
        pool_sources[day]=dict(report=reports[-1].relative_to(source).as_posix(),
                              source_sha256=sha(reports[-1]/'daily_selection.json'))
        for report in folder.iterdir():
            p=report/'quote_quality.json'
            if p.exists():
                d=read(p)
                for q in d.get('quotes',[]):
                    if q.get('quote_status')=='LIVE' and q.get('is_trial') is False:
                        quote(q['symbol'],q,d['checked_at'],'ARCHIVED_LIVE_QUOTE')
    cycle_files=0;pool_available={}
    for file in sorted((source/'local_data/modular_strategy_live/cycles').glob('*/candidates.json')):
        rows=read(file)
        if not rows or not str(rows[0].get('evaluated_at',''))[:10] in DAYS:continue
        cycle_files+=1
        observed_day=rows[0]['evaluated_at'][:10]
        if set(pools[observed_day]).issubset({c['symbol'] for c in rows}):
            at=rows[0]['evaluated_at']
            if observed_day not in pool_available or at<pool_available[observed_day]:pool_available[observed_day]=at
        for c in rows:
            day=c['evaluated_at'][:10];symbol=c['symbol']
            candidate_states[(day,symbol)].update([c['state']])
            candidate_reasons[(day,symbol)].update(c.get('reasons',[]))
            if c.get('quote') and c.get('quote_problem') is None and not c.get('hypothetical_reference'):
                quote(symbol,c['quote'],c['evaluated_at'],'ARCHIVED_VALIDATED_CANDIDATE')
    actual=[];buyplans={}
    account=source.parent/'STOCKLLMVER2'
    ledger=connect(account/'data/execution/live_execution.sqlite3')
    healthrow=ledger.execute('select checked_at,payload_json from broker_refresh_snapshots order by id desc limit 1').fetchone()
    health=json.loads(healthrow[1]);checks={x['decision_id']:x for x in health.get('broker_order_reconciliation',[])}
    for did,symbol,side,at,status,raw in ledger.execute(
            "select decision_id,symbol,side,started_at,status,detail_json from execution_attempts where started_at>=? order by started_at",(DAYS[0],)):
        d=json.loads(raw or '{}');tw=datetime.fromisoformat(at).astimezone(TW).isoformat()
        if tw[:10]>DAYS[-1]:continue
        check=checks.get(did,{});fills=check.get('broker_replay_fill_details') or d.get('broker_replay_fill_details') or []
        qty=sum(int(x['quantity']) for x in fills)
        price=sum(float(x['price_twd'])*int(x['quantity']) for x in fills)/qty if qty else None
        actual.append(dict(symbol=symbol,side=side,at=tw,status=status,
            submitted_qty=d.get('quantity'),filled_qty=int(d.get('filled_quantity') or 0),
            verified_price=price,price_verified=qty==int(d.get('filled_quantity') or 0) and qty>0,
            limit_price=d.get('limit_price')))
    ledger.close()
    flow=connect(source/'local_data/modular_strategy_live/flow.sqlite3')
    for raw, in flow.execute('select payload from handoffs'):
        payload=json.loads(raw)
        if str(payload.get('generated_at',''))[:10] not in DAYS:continue
        for x in payload.get('recommendations',[]):
            if x.get('decision')=='BUY':
                buyplans[x['symbol']]=dict(target=x.get('target_price'),stop=x.get('invalidation_price'),
                    holding_sessions=x.get('holding_days'),planned_entry=x.get('suggested_price'))
    flow.close()
    states=[dict(day=d,symbol=s,states=dict(c),reasons=dict(candidate_reasons[(d,s)])) for (d,s),c in sorted(candidate_states.items())]
    return dict(schema_version=1,as_of=datetime.now(TW).isoformat(),sessions=list(DAYS),
        book=dict(book),pools=pools,actual_trades=actual,buyplans=buyplans,
        quotes=sorted(quotes.values(),key=lambda q:(q['at'],q['symbol'])),candidate_states=states,
        provenance=dict(dataset_manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
            dataset_files=manifest['files'],pool_sources=pool_sources,cycle_files=cycle_files,
            original_pool_first_observed_at=pool_available,
            account_checked_at=healthrow[0],daily_execution='REGULAR_MARKET_OHLC_PROXY',
            quotes='SPARSE_ARCHIVED_ODDLOT_BOOKS_NO_DEPTH_OR_QUEUE_CERTIFICATION',
            actual_fees_verified=False,raw_prices_corporate_actions_verified=False))


def actual_summary(inputs,minimum_fee=1):
    holdings={};closed=[]
    for trade in inputs['actual_trades']:
        if not trade['filled_qty'] or not trade['price_verified']:continue
        s=trade['symbol'];qty=trade['filled_qty'];px=trade['verified_price']
        if trade['side']=='BUY':
            holdings[s]=dict(qty=qty,entry=px,at=trade['at'],cost=px*qty+commission(px*qty,minimum_fee))
        elif s in holdings:
            p=holdings.pop(s)
            if p['qty']!=qty:raise ValueError('PARTIAL_LOTS_NEED_EXPLICIT_RECONSTRUCTION')
            closed.append(dict(symbol=s,entry=p['entry'],exit=px,qty=qty,
                entry_day=p['at'][:10],exit_day=trade['at'][:10],
                gross_difference=round((px-p['entry'])*qty,4),
                estimated_net=round(net_sale(px,qty,minimum_fee)-p['cost'],4)))
    open_rows=[]
    for s,p in holdings.items():
        b=next((x for x in inputs['book'][s] if x['date']==DAYS[-1]),None)
        q=next((x for x in reversed(inputs['quotes']) if x['symbol']==s and x['at'][:10]==DAYS[-1]),None)
        # Historical odd-lot quote and regular daily close remain separate marks.
        open_rows.append(dict(symbol=s,qty=p['qty'],entry=p['entry'],
            daily_close=b['close'] if b else None,
            daily_liquidation_estimate=round(net_sale(legal_price(b['close']*.999),p['qty'],minimum_fee)-p['cost'],4) if b else None,
            last_archived_oddlot_bid=q['bid'] if q else None,
            oddlot_quote_at=q['at'] if q else None,
            oddlot_mark_estimated_net=round(net_sale(q['bid'],p['qty'],minimum_fee)-p['cost'],4) if q else None))
    return dict(closed=closed,open=open_rows,realized_estimated_net=round(sum(x['estimated_net'] for x in closed),4),
        daily_liquidation_total=round(sum(x['estimated_net'] for x in closed)+sum(x['daily_liquidation_estimate'] or 0 for x in open_rows),4),
        scope='CONFIRMED_FILLS_WITH_ASSUMED_FEES; OPEN_MARK_IS_NOT_REALIZED')


def actual_entry_experiments(inputs):
    variants=[('original_levels',None),('tight_3pct',Profile('tight_3pct',stop_fraction=.03,target_fraction=.06)),
              ('trail_2pct',Profile('trail_2pct',stop_fraction=.05,target_fraction=.10,trail_fraction=.02,trail_activation=.03)),
              ('avoid_extended_trail',Profile('avoid_extended_trail',stop_fraction=.04,target_fraction=.08,
                                           trail_fraction=.02,trail_activation=.03))]
    rows=[]
    for trade in inputs['actual_trades']:
        if trade['side']!='BUY' or not trade['filled_qty'] or not trade['price_verified']:continue
        s=trade['symbol'];day=trade['at'][:10];price=trade['verified_price'];qty=trade['filled_qty']
        hist=[b for b in inputs['book'][s] if b['date']<day and b['retrieved_at']<day][-60:];f=features(hist)
        for name,profile in variants:
            if name=='avoid_extended_trail' and f and f['return5']>.25:
                rows.append(dict(variant=name,symbol=s,entry_day=day,status='ENTRY_AVOIDED',net_pnl=0,
                                 reason='PRIOR_COMPLETED_FIVE_DAY_RETURN_ABOVE_25PCT'));continue
            original=inputs['buyplans'][s]
            if profile is None:
                profile=Profile(name,trail_fraction=0,holding_sessions=original['holding_sessions'])
                stop,target=original['stop'],original['target']
            else:stop,target=legal_price(price*(1-profile.stop_fraction)),legal_price(price*(1+profile.target_fraction))
            plan=dict(entry=price,qty=qty,buy_cost=price*qty+commission(price*qty),stop=stop,target=target)
            result=single_outcome(s,day,plan,profile,inputs['book'][s],inputs['sessions'])
            rows.append(dict(variant=name,symbol=s,entry_day=day,entry=price,qty=qty,stop=stop,target=target,**result))
    totals={name:round(sum(x.get('net_pnl') or 0 for x in rows if x['variant']==name),4) for name,_ in variants}
    return dict(rows=rows,totals=totals,
        scope='FIX_ACTUAL_ENTRY_PRICE_AND_QUANTITY; DAILY_EXIT_PROXIES; SAME_DAY_EXITS_FORBIDDEN; CENSORED_MARKS_INCLUDED')


def quote_entry_support(inputs,day,symbol):
    qs=[q for q in inputs['quotes'] if q['symbol']==symbol and q['at'][:10]==day]
    return dict(archived_book_count=len(qs),first_book_at=qs[0]['received_at'] if qs else None,
                first_ask=qs[0]['ask'] if qs else None,
                scope='COVERAGE_ONLY_NOT_PROOF_OF_OPEN_FILL')


def quote_anchor_study(inputs):
    """Separate late-observed ask entries from earlier ordinary-market opens."""
    first={};rows=[]
    for q in sorted(inputs['quotes'],key=lambda x:x['received_at']):
        day=q['received_at'][:10];s=q['symbol']
        if s in inputs['pools'].get(day,[]) and '09:00'<=q['at'][11:16]<'13:30':
            first.setdefault((day,s),q)
    for (day,s),q in first.items():
        hist=[b for b in inputs['book'].get(s,[]) if b['date']<day and b['retrieved_at']<day][-60:]
        for p in profiles():
            if p.name not in ('cross_balanced','cross_no_trail','rebound_balanced'):continue
            plan,reasons=build_plan(p,hist,q['ask'],True)
            outcome=single_outcome(s,day,plan,p,inputs['book'][s],inputs['sessions']) if plan else {}
            rows.append(dict(day=day,symbol=s,profile=p.name,first_received_at=q['received_at'],
                first_ask=q['ask'],rejections=reasons,
                plan={k:plan[k] for k in ('entry','stop','target','qty')} if plan else None,outcome=outcome))
    return dict(scope='OBSERVED_FIRST_ASK_ENTRY_WITH_REGULAR_DAILY_EXIT_PROXY; NOT_PORTFOLIO_OR_VERIFIED_FILLS',rows=rows)


def study(inputs):
    book=inputs['book'];sessions=inputs['sessions'];pools={d:set(v) for d,v in inputs['pools'].items()}
    registry={p.name:p for p in profiles()};runs={};metrics=[]
    for name,profile in registry.items():
        run=simulate(book,sessions,pools,{d:profile for d in sessions});runs[name]=run
        metrics.append(dict(profile=name,**summarize_run(run,sessions[0])))
    metrics.sort(key=lambda x:(-x['net_equity_change'],x['profile']))
    best=registry[metrics[0]['profile']]
    choices={d:choose_rolling(d,runs,'cross_balanced',lookback=10) for d in sessions}
    rolling=simulate(book,sessions,pools,{d:registry[x['profile']] for d,x in choices.items()})
    controllers=[]
    for min_days,edge,hold in [(2,50,2),(3,50,3),(3,100,3),(4,100,3),(3,150,3)]:
        selected=stable_choices(sessions,runs,'cross_balanced',minimum_days=min_days,
                                minimum_edge=edge,minimum_hold=hold)
        controlled=simulate(book,sessions,pools,{d:registry[x['profile']] for d,x in selected.items()})
        controllers.append(dict(minimum_days=min_days,minimum_edge=edge,minimum_hold=hold,
            choices=selected,metrics=summarize_run(controlled,sessions[0]),run=controlled))
    controllers.sort(key=lambda x:-x['metrics']['net_equity_change'])
    quote_runs={};quote_metrics=[]
    for name,p in registry.items():
        qr=simulate_quotes(book,sessions,pools,inputs['quotes'],{d:p for d in sessions})
        quote_runs[name]=qr;stale=qr['curve'][-1]['stale_valuation_symbols']
        quote_metrics.append(dict(profile=name,**summarize_run(qr,sessions[0]),
            stale_end_marks=stale,validation_status='INSUFFICIENT_EXIT_COVERAGE' if stale else
            'NO_TRADES' if not qr['entries'] else 'SPARSE_BOOK_PROXY_ONLY'))
    quote_metrics.sort(key=lambda x:-x['net_equity_change'])
    fees20=simulate(book,sessions,pools,{d:best for d in sessions},minimum_fee=20)
    slip30=simulate(book,sessions,pools,{d:best for d in sessions},slippage=.003)
    # Same selected family constrained to the original pool isolates universe expansion.
    original_only=replace(best,pool='archived',name=best.name+'_original_pool')
    matched=simulate(book,sessions,pools,{d:original_only for d in sessions})
    actual_buys={(t['at'][:10],t['symbol']) for t in inputs['actual_trades'] if t['side']=='BUY' and t['filled_qty']}
    state_map={(x['day'],x['symbol']):x['states'] for x in inputs['candidate_states']}
    opportunities=[];candidate_audit=[];index={s:{b['date']:b for b in bars} for s,bars in book.items()}
    all_dates=sorted({b['date'] for bars in book.values() for b in bars})
    for day in sessions:
        known_dates=[d for d in all_dates if d<day]
        for s in pools[day]:
            if s not in index or day not in index[s]:
                candidate_audit.append(dict(day=day,symbol=s,in_original_pool=True,
                    status='DAILY_OUTCOME_MISSING',eligible_profiles=[],profile_rejections={},
                    archived_states=state_map.get((day,s),{})))
        for symbol,bars in book.items():
            if day not in index[symbol]:continue
            history=[b for b in bars if b['date']<day and b['retrieved_at']<day][-60:]
            if not history or not known_dates or history[-1]['date']!=known_dates[-1]:
                if symbol in pools[day]:candidate_audit.append(dict(day=day,symbol=symbol,in_original_pool=True,
                    status='HISTORY_STALE_OR_UNAVAILABLE',eligible_profiles=[],profile_rejections={},
                    archived_states=state_map.get((day,symbol),{})))
                continue
            expected=known_dates[-len(history):]
            if [b['date'] for b in history]!=expected:
                if symbol in pools[day]:candidate_audit.append(dict(day=day,symbol=symbol,in_original_pool=True,
                    status='HISTORY_GAP',eligible_profiles=[],profile_rejections={},
                    archived_states=state_map.get((day,symbol),{})))
                continue
            found=[];rejected={}
            for profile in registry.values():
                if profile.structural:continue
                plan,reasons=build_plan(profile,history,index[symbol][day]['open'],symbol in pools[day])
                if not plan:rejected[profile.name]=reasons;continue
                outcome=single_outcome(symbol,day,plan,profile,bars,sessions)
                found.append(dict(profile=profile.name,family=profile.family,entry=plan['entry'],qty=plan['qty'],
                    stop=plan['stop'],target=plan['target'],prior_score=round(plan['score'],6),**outcome))
            if symbol in pools[day] or found:
                f=features(history) or {}
                candidate_audit.append(dict(day=day,symbol=symbol,in_original_pool=symbol in pools[day],
                    actually_bought=(day,symbol) in actual_buys,status='EVALUATED',
                    return5=f.get('return5'),return20=f.get('return20'),ma20=f.get('ma20'),
                    eligible_profiles=[x['profile'] for x in found],profile_rejections=rejected,
                    archived_states=state_map.get((day,symbol),{})))
            if not found:continue
            scored=[x for x in found if x['net_pnl'] is not None]
            winner=max(scored,key=lambda x:x['net_pnl']) if scored else found[0]
            support=quote_entry_support(inputs,day,symbol)
            opportunities.append(dict(day=day,symbol=symbol,in_original_pool=symbol in pools[day],
                actually_bought=(day,symbol) in actual_buys,
                archived_states=state_map.get((day,symbol),{}),
                eligible_profiles=[x['profile'] for x in found],hindsight_best_profile=winner['profile'],
                hindsight_best_net=winner['net_pnl'],hindsight_status=winner['status'],
                scenarios=found,**support))
    opportunities.sort(key=lambda x:-(x['hindsight_best_net'] if x['hindsight_best_net'] is not None else -1e9))
    # Use the second-round anti-churn controller for the next SHADOW session.
    controller=controllers[0]
    extended=stable_choices([*sessions,'NEXT_VERIFIED_SESSION'],runs,'cross_balanced',
        minimum_days=controller['minimum_days'],minimum_edge=controller['minimum_edge'],
        minimum_hold=controller['minimum_hold'])
    next_choice=extended['NEXT_VERIFIED_SESSION']
    # No next-session opening or live ask exists: emit research candidates only.
    next_profile=registry[next_choice['profile']];shadow=[]
    for s,bars in book.items():
        hist=[b for b in bars if b['date']<=sessions[-1]][-60:]
        if not hist or hist[-1]['date']!=sessions[-1]:continue
        # Expanded-pool policies are directly reusable; archived-pool membership must refresh.
        p,_=build_plan(next_profile,hist,hist[-1]['close'],True)
        if p:shadow.append(dict(symbol=s,score=p['score'],reference_price=p['entry'],
            provisional_stop=p['stop'],provisional_target=p['target'],provisional_qty=p['qty']))
    shadow.sort(key=lambda x:(-x['score'],x['symbol']))
    return dict(metrics=metrics,runs=runs,rolling=rolling,rolling_choices=choices,
        stable_controllers=controllers,quote_runs=quote_runs,quote_metrics=quote_metrics,
        rolling_metrics=summarize_run(rolling,sessions[0]),
        best_in_sample=best.export(),sensitivity=dict(
            minimum_fee_20=summarize_run(fees20,sessions[0]),
            slippage_30bps_each_side=summarize_run(slip30,sessions[0]),
            same_profile_original_pool=summarize_run(matched,sessions[0])),
        opportunities=opportunities,candidate_audit=candidate_audit,actual=actual_summary(inputs),
        actual_entry_experiments=actual_entry_experiments(inputs),
        next_shadow=dict(status='RESEARCH_ONLY_REQUIRES_NEW_SESSION_QUOTE_AND_ALL_LIVE_APPROVALS',
            profile=next_profile.export(),selection=next_choice,candidates=shadow[:30],
            controller={k:controller[k] for k in ('minimum_days','minimum_edge','minimum_hold')},
            in_sample_research_alternative=best.export(),
            pricing='CLOSE_REFERENCE_ONLY_NOT_ORDER_PRICE',archived_pool_must_refresh=True,
            execution_enabled=False,orders_sent=0))


def publish(output,inputs,result):
    save(output/'source_manifest.json',inputs['provenance'])
    save(output/'profiles.json',[p.export() for p in profiles()])
    save(output/'profile_metrics.json',result['metrics'])
    save(output/'actual_trade_comparison.json',dict(actual=result['actual'],
                exit_experiments=result['actual_entry_experiments']))
    save(output/'rolling_choices.json',dict(choices=result['rolling_choices'],metrics=result['rolling_metrics']))
    save(output/'sensitivity.json',result['sensitivity'])
    save(output/'stable_controllers.json',[{k:v for k,v in x.items() if k!='run'} for x in result['stable_controllers']])
    save(output/'quote_metrics.json',result['quote_metrics'])
    save(output/'quote_anchor_diagnostic.json',quote_anchor_study(inputs))
    csv_save(output/'quote_entries.csv',[dict(experiment=n,**r) for n,run in result['quote_runs'].items() for r in run['entries']])
    csv_save(output/'quote_trades.csv',[dict(experiment=n,**r) for n,run in result['quote_runs'].items() for r in run['trades']])
    csv_save(output/'quote_equity.csv',[dict(experiment=n,**r) for n,run in result['quote_runs'].items() for r in run['curve']])
    save(output/'next_session_shadow.json',result['next_shadow'])
    csv_save(output/'portfolio_entries.csv',[dict(experiment=n,**r) for n,run in result['runs'].items() for r in run['entries']])
    csv_save(output/'portfolio_trades.csv',[dict(experiment=n,**r) for n,run in result['runs'].items() for r in run['trades']])
    csv_save(output/'portfolio_equity.csv',[dict(experiment=n,**r) for n,run in result['runs'].items() for r in run['curve']])
    csv_save(output/'rolling_equity.csv',result['rolling']['curve'])
    csv_save(output/'rolling_trades.csv',result['rolling']['trades'])
    csv_save(output/'candidate_opportunities.csv',result['opportunities'])
    csv_save(output/'candidate_audit.csv',result['candidate_audit'])
    save(output/'candidate_coverage.json',dict(
        original_pool_by_day={d:len(v) for d,v in inputs['pools'].items()},
        unique_original_symbols=len({s for v in inputs['pools'].values() for s in v}),
        valid_archived_books=len(inputs['quotes']),
        original_with_books=len({(q['at'][:10],q['symbol']) for q in inputs['quotes'] if q['symbol'] in inputs['pools'].get(q['at'][:10],[])}),
        opportunities=len(result['opportunities']),
        opportunities_in_original=sum(x['in_original_pool'] for x in result['opportunities']),
        opportunities_outside_original=sum(not x['in_original_pool'] for x in result['opportunities'])))
    best=result['metrics'][0];actual=result['actual'];lines=[
        '# 近期交易滾動修正研究：2026-12-01 至 2026-12-07','',
        '本研究依使用者要求暫不以擬合風險排除試驗；事後挑選與逐日滾動結果分開列示。',
        '研究位於獨立分支，未修改正式程式／帳本／設定，未呼叫券商或模型，沒有送撤單。','',
        '## 已確認成交與原策略結果','',
        f"四筆已平倉按假設費稅估計合計 {actual['realized_estimated_net']:.2f} 元；含未平倉部位依普通交易日線收盤及滑價估計的清算變動 {actual['daily_liquidation_total']:.2f} 元。後者不是已實現損益，亦非正式帳戶報酬率。",'',
        '| 股票 | 買入 | 賣出 | 股數 | 費稅後估計 |','|---|---:|---:|---:|---:|']
    for t in actual['closed']:lines.append(f"| {t['symbol']} | {t['entry']} | {t['exit']} | {t['qty']} | {t['estimated_net']:.2f} |")
    lines+=['','## 同一資金條件的策略比較','',
        '原正式成交不與模擬成交混算。以下控制組是結構價位的數值代理，並非重現原 LLM 的買賣決策。所有模擬使用普通交易日線 OHLC，不能當作當時零股可成交的證明。','',
        '| 方案 | 淨值變動（含浮動估值） | 已平倉淨利 | 平倉筆數 | 最大回撤 |','|---|---:|---:|---:|---:|']
    for m in result['metrics']:
        lines.append(f"| {m['profile']} | {m['net_equity_change']:.2f} | {m['realized_net']:.2f} | {m['closed']} | {m['max_drawdown_twd']:.2f} |")
    r=result['rolling_metrics'];lines.append(f"| 逐日滾動（不看當日結果） | {r['net_equity_change']:.2f} | {r['realized_net']:.2f} | {r['closed']} | {r['max_drawdown_twd']:.2f} |")
    lines+=['','## 第二輪：限制策略切換與零股報價驗證','',
        '第一輪每日追逐最佳策略的結果並未改善，因此新增最低觀察日、優勢差額及最短保留期。下表控制器參數亦為本期間事後比較，並非額外樣本。各日選型仍只讀前日以前資料。','',
        '| 觀察日／優勢元／保留日 | 淨值變動 | 已平倉淨利 |','|---|---:|---:|']
    for x in result['stable_controllers']:
        lines.append(f"| {x['minimum_days']}／{x['minimum_edge']}／{x['minimum_hold']} | {x['metrics']['net_equity_change']:.2f} | {x['metrics']['realized_net']:.2f} |")
    lines+=['','以下改以當時實際收到的有效零股 ask 入場、後續 bid 退出；決策時間用 received_at，隔日才能賣。深度及排隊未知，仍是報價支持情境；快照稀疏會漏掉期間停損或目標，期末過期估值另列。不可把這層結果當作日線模擬已獲券商驗證。','',
        '| 零股報價方案 | 診斷估值變動 | 平倉淨利 | 平倉筆數 | 驗證狀態 | 期末估值非當日的股票 |','|---|---:|---:|---:|---|---|']
    for m in result['quote_metrics']:
        lines.append(f"| {m['profile']} | {m['net_equity_change']:.2f} | {m['realized_net']:.2f} | {m['closed']} | {m['validation_status']} | {','.join(m['stale_end_marks']) or '無'} |")
    lines+=['','## 每日怎麼修正','',
        '事後最佳方案：`'+best['profile']+'`。逐日滾動只讀取決策日之前最多十個已完成觀測日的淨值變化，扣除半數區間回撤選型；含當時已知浮損。樣本不足兩日用 cross_balanced。已持倉保留進場時的退出規則，新選型只套用新買入，不用今天結果改寫今天決策。','',
        '| 決策日 | 新買採用方案 | 最晚可用結果日 |','|---|---|---|']
    for d,x in result['rolling_choices'].items():lines.append(f"| {d} | {x['profile']} | {x['last_outcome_day'] or '不足，使用預設'} |")
    lines+=['','## 固定實際買進，改變退出','',
        '固定已確認的買價及股數；從下一交易日才允許退出。以下均為普通交易日線代理、包含未成熟期末估值，並非重新確認的券商成交。','',
        '| 退出版本 | 五檔合計情境損益 |','|---|---:|']
    for n,v in result['actual_entry_experiments']['totals'].items():lines.append(f'| {n} | {v:.2f} |')
    lines+=['','## 當時未買候選與替代策略','',
        'candidate_audit.csv 逐一列出原候選的可用策略或排除原因，連缺資料、沒有適用策略的候選也保留。candidate_opportunities.csv 另外保存可評分候選日、是否屬原候選池、當時狀態、各策略結果及行情證據覆蓋。下表為事後按結果挑出的例子，只用於找假說，不能與受資金限制的組合結果相加，也不是當時能挑中它們的績效。','',
        '| 日期 | 股票 | 原候選池 | 事後最佳假說 | 情境結果 | 退出狀態 | 當日有效零股快照數 |','|---|---|---|---|---:|---|---:|']
    shown=[x for x in result['opportunities'] if not x['actually_bought'] and x['hindsight_best_net'] is not None][:20]
    for x in shown:lines.append(f"| {x['day']} | {x['symbol']} | {'是' if x['in_original_pool'] else '否，擴大搜尋'} | {x['hindsight_best_profile']} | {x['hindsight_best_net']:.2f} | {x['hindsight_status']} | {x['archived_book_count']} |")
    lines+=['','## 成本、成交與資料邊界','',
        '- 起始現金 10,000 元、現金保留 5,000 元、最多三檔；各方案每檔上限 1,000 元，只有 allocation_2000 明確放寬至 2,000 元。單筆模型風險上限 50 元；跳空與不可當日賣出仍可能超過。',
        '- 買賣各 0.1425% 佣金，整元無條件捨去且最低 1 元；賣出稅 0.3% 無條件進位。另各邊 10bps 滑價並依合法跳動單位取較差價。sensitivity.json 另列最低佣金 20 元、各邊 30bps。實收費稅未知。',
        '- 賣出款在兩個後續交易日才可再用；買入當日不賣。當日高低雙觸價採先停損；移動停損只用先前完成日高點；進場當日高點不作移動停損依據。期限檢討在期滿後下一開盤執行。',
        '- 特徵只用決策日前且當時已取得的完成日線。日內開盤作普通交易價格代理，選股時不讀該日高低收。日線有缺口就排除新買；持倉缺棒凍結估值並保留缺口。',
        '- 原候選池用每日封存；12/1收盤檔候選為重啟後的空結果，特別改讀其保存的盤中515檔來源，不以空結果取代當日名單。',
        '- 原始價格未還原、公司行動可比性未認證。僅五個交易日，未到期倉位以 OPEN_CENSORED_MARK 顯示，不充作已完成五日收益。',
        '- 有效零股快照僅證明覆蓋，不證明當日開盤可買到日線代理價格；缺深度、排隊及連續行情，不推定成交。策略表與實際成交表嚴格分開。','',
        '## 可執行的研究版本','',
        'policy.py 是回歸與下一輪影子計畫共用的唯一規則來源。next_session_shadow.json 採第二輪控制器，提供依最新完成日線的候選與暫定價位，仍須下一交易日有效零股行情、當日候選刷新、原研究及正式風控複核；execution_enabled=false。這次不因樣本內最佳就自動切換正式帳戶。','',
        '另在獨立分支實作 exit-intent-v1：持倉研究明確輸出 PROFIT／RISK／NONE；獲利退出在複核前後皆按最新送單價重算費後損益，低於原最低淨利就退回重新研究。沒有 trigger 標籤也適用，風險退出仍可接受虧損，預掛停利依核准限價檢查。這修補已確認的價格一致性缺口，並不等於已改善策略獲利，尚未部署。','',
        '執行：`python -m research.rolling_trade.study --input <inputs.json.gz> --output <新目錄>` 可完全離線重現。來源與規則雜湊在 source_manifest.json、validation.json。']
    (output/'README.md').write_text('\n'.join(lines)+'\n',encoding='utf8')
    save(output/'validation.json',dict(orders_sent=0,live_files_mutated=False,
        profile_count=len(result['metrics']),actual_closed_count=len(actual['closed']),
        original_candidate_days_expected=sum(len(v) for v in inputs['pools'].values()),
        original_candidate_days_audited=sum(x['in_original_pool'] for x in result['candidate_audit']),
        rolling_uses_strictly_prior_days=all(x['last_outcome_day'] is None or x['last_outcome_day']<d for d,x in result['rolling_choices'].items()),
        code_sha256={p.name:sha(p) for p in Path(__file__).parent.glob('*.py')},
        inputs_sha256=sha(output/'inputs.json.gz')))


def main():
    parser=argparse.ArgumentParser();group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--source',type=Path);group.add_argument('--input',type=Path)
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=False)
    inputs=freeze(args.source) if args.source else json.loads(gzip.decompress(args.input.read_bytes()))
    raw=json.dumps(inputs,ensure_ascii=False,separators=(',',':')).encode('utf8')
    (args.output/'inputs.json.gz').write_bytes(gzip.compress(raw,mtime=0))
    print(json.dumps(dict(stage='FROZEN',symbols=len(inputs['book']),quotes=len(inputs['quotes']),
        original_pools={d:len(v) for d,v in inputs['pools'].items()})),flush=True)
    result=study(inputs);publish(args.output,inputs,result)
    print(json.dumps(dict(stage='DONE',best=result['metrics'][0],rolling=result['rolling_metrics'],
        actual=result['actual']['realized_estimated_net'],exit_variants=result['actual_entry_experiments']['totals'],
        opportunities=len(result['opportunities'])),ensure_ascii=False),flush=True)


if __name__=='__main__':main()
