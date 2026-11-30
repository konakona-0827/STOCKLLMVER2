"""Frozen three-arm numeric shadow comparison. No broker, account, model or fills."""
from collections import Counter
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil

from opportunity_flow.common import TAIPEI, ROOT, canonical, digest, policy, read, stamp
from opportunity_flow.data import load_dataset
from opportunity_flow.engine import build
from opportunity_flow.modular_strategy import CONFIG, LiveStrategy
from .engine import source_archive, resolve


def sources():
    result={k:hashlib.sha256(v.encode()).hexdigest() for k,v in source_archive().items()}
    for name in ('opportunity_flow/engine.py','opportunity_flow/modular_strategy.py'):
        result['_shared/'+name]=hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
    return result


def register(dataset_path, output, at=None):
    """Calibrate ONE volatility-scaled tolerance using completed past bars only."""
    at=stamp(at or datetime.now(TAIPEI))
    output=Path(output).resolve()
    if not output.is_relative_to(ROOT/'research-runs'):raise ValueError('ISOLATED_SHADOW_OUTPUT_REQUIRED')
    dataset=load_dataset(dataset_path);base=read(CONFIG)
    base['mode']='PAPER_ONLY'
    profiles={};calibration_ends={}
    for symbol in base['watchlist']:
        bars=[b for b in dataset['grouped'].get(symbol,[]) if b['date']<at.date().isoformat()
              and stamp(b['retrieved_at'])<=at][-21:]
        if len(bars)<21:raise ValueError('PROFILE_CALIBRATION_HISTORY_MISSING:'+symbol)
        calibration_ends[symbol]=bars[-1]['date']
        tr=[max(b['high']-b['low'],abs(b['high']-bars[i-1]['close']),abs(b['low']-bars[i-1]['close']))
            for i,b in enumerate(bars) if i]
        tolerance=round(min(.02,max(.005,sum(tr)/len(tr)/bars[-1]['close']*.25)),6)
        profiles[symbol]=dict(version=1,
            hypothesis='未驗證假說：S02觸帶容忍度按已完成20日真實波幅縮放；其他規則及成本不變。',
            skills={'S02':{'parameters':{'touch_tolerance':str(tolerance)}}})
    variants={}
    for name, selection, custom in (
        ('fixed_common','FIXED',False),
        ('dynamic_common','COMPLETED_DAILY_UNIVERSE',False),
        ('fixed_profiles','FIXED',True)):
        config=deepcopy(base)
        config['candidate_selection']['mode']=selection
        config['profiles']=profiles if custom else {}
        variants[name]=config
    record=dict(schema_version=1,mode='PAPER_ONLY',scope='PAIRED_NUMERIC_SHADOW_NO_FILLS',
        registered_at=at.isoformat(),common_policy=policy(),common_initial_cash_twd=policy()['capital_twd'],
        common_position_quantity=0,common_minimum_fee_reserve_twd=20,common_buy_cash_buffer_rate=.01,
        profile_formula='clip(0.25 * mean(TR20) / last_completed_close, 0.005, 0.02)',
        profile_calibration_completed_through=calibration_ends,
        dataset_manifest_sha256=dataset['manifest_sha256'],source_sha256=sources(),arms=variants,
        outcome_status='UNMATURED_NO_FILL_MODEL',
        limitations=['ONE_DATASET_AND_QUOTE_FRAME_FOR_ALL_ARMS','NO_LLM_OR_EVENT_CLEARANCE',
            'EMPTY_POSITION_STATIC_SCENARIOS_NOT_ACCOUNT_RETURNS','NO_PROFITABILITY_OR_WIN_RATE_ESTIMATE',
            'UNVERIFIED_CORPORATE_ACTION_ADJUSTMENT','NO_POST_RESULT_PARAMETER_TUNING'])
    record['study_id']=digest(record)
    # Validate the configurations before creating the exclusive registration.
    output.mkdir(parents=True,exist_ok=False)
    try:
        (output/'dataset').mkdir()
        for name in ('bars.csv','sessions.csv','master.json','rejected.json','manifest.json'):
            if (Path(dataset_path)/name).is_file():shutil.copyfile(Path(dataset_path)/name,output/'dataset'/name)
        for name, config in variants.items():
            file=output/(name+'.json');file.write_text(canonical(config),encoding='utf-8')
            LiveStrategy(file,research=True)
        (output/'registration.json').write_text(canonical(record)+'\n',encoding='utf-8')
    except BaseException:
        # Retain a failed registration for diagnosis; it has no completion file.
        raise
    return record


class Comparison:
    def __init__(self, root):
        self.root=Path(root).resolve()
        if not self.root.is_relative_to(ROOT/'research-runs'):raise ValueError('ISOLATED_SHADOW_OUTPUT_REQUIRED')
        self.registration=read(self.root/'registration.json')
        r=self.registration
        if r.get('mode')!='PAPER_ONLY' or digest({k:v for k,v in r.items() if k!='study_id'})!=r.get('study_id'):
            raise ValueError('SHADOW_REGISTRATION_CHANGED')
        if sources()!=r['source_sha256']:raise ValueError('SHADOW_SOURCE_CHANGED_NEW_REGISTRATION_REQUIRED')
        self.dataset=load_dataset(self.root/'dataset')
        if self.dataset['manifest_sha256']!=r['dataset_manifest_sha256']:raise ValueError('SHADOW_DATASET_CHANGED')
        self.strategies={name:LiveStrategy(self.root/(name+'.json'),research=True) for name in r['arms']}
        if any(read(self.root/(name+'.json'))!=cfg for name,cfg in r['arms'].items()):
            raise ValueError('SHADOW_ARM_CHANGED')

    def universe(self, at):
        for strategy in self.strategies.values():strategy.refresh_candidates(self.dataset,stamp(at))
        return sorted({s for strategy in self.strategies.values() for s in strategy.watchlist})

    def observe(self, quotes, at, dataset_path=None):
        at=stamp(at);r=self.registration
        if at<stamp(r['registered_at']):raise ValueError('OBSERVATION_PRECEDES_REGISTRATION')
        if sources()!=r['source_sha256']:raise ValueError('SHADOW_SOURCE_CHANGED_NEW_REGISTRATION_REQUIRED')
        if dataset_path is not None:
            updated=load_dataset(dataset_path)
            folder=self.root/'datasets'/updated['manifest_sha256']
            if not folder.exists():
                folder.mkdir(parents=True)
                for name in ('bars.csv','sessions.csv','master.json','rejected.json','manifest.json'):
                    if (Path(dataset_path)/name).is_file():shutil.copyfile(Path(dataset_path)/name,folder/name)
            # Rules and calibration stay frozen while all arms receive the same
            # newly completed daily data. Do not keep a second growing history.
            self.dataset=updated
        universe=self.universe(at)
        # A single shared input object is used by all arms. Neither arm's
        # outcomes or exclusions can replace a missing stock or its quote.
        common=dict(at=at.isoformat(),dataset_manifest_sha256=self.dataset['manifest_sha256'],quotes=quotes)
        input_id=digest(common);arms={}
        for name,strategy in self.strategies.items():
            rows=[]
            for symbol in strategy.watchlist:
                try:
                    features=strategy.daily_features(symbol,self.dataset,at)
                    held=dict(quantity=0,sellable_quantity=0)
                    signals=[dict(strategy.engine.modules[k].evaluate(features,held,c['parameters']),skill=k,
                                  priority=c['priority'],position_ratio=c['position_ratio'])
                             for k,c in strategy.engine.profile(symbol).items() if c['enabled'] and k not in ('S01','S03')]
                    daily_action=resolve(signals,held)['action']
                except (ValueError,KeyError,TypeError,ArithmeticError):daily_action='DATA_ERROR'
                signal=strategy.entry(symbol,self.dataset,quotes.get(symbol),at,0)
                context=dict(source='ISOLATED_PAPER_STATIC_CONTEXT',held_qty=0,average_cost_twd=None,
                    available_cash_twd=r['common_initial_cash_twd'],risk_by_stop={},trading_enabled=True,
                    pending_execution=False,minimum_fee_reserve_twd=r['common_minimum_fee_reserve_twd'],
                    buy_cash_buffer_rate=r['common_buy_cash_buffer_rate'],modular_strategy=signal)
                c=build(symbol,self.dataset,at,r['common_policy'],quotes.get(symbol),account=context)
                routes=next((e['facts'] for e in (c.get('packet') or {}).get('evidence',[])
                             if e['evidence_id']=='E_ECONOMICS'),[])
                opinion='RESEARCH' if c['state']=='REVIEW_PENDING' else 'REJECT' if c['state']=='ECONOMIC_BLOCKED' else 'WATCH'
                rows.append(dict(symbol=symbol,research_opinion=opinion,numeric_state=c['state'],
                    completed_daily_action=daily_action,
                    reasons=c['reasons'],signal=signal,packet_id=(c.get('packet') or {}).get('packet_id'),
                    quote_evidence_id=(quotes.get(symbol) or {}).get('evidence_id'),scenarios=routes,
                    order_permission=False))
            arms[name]=dict(shared_input_id=input_id,watchlist=list(strategy.watchlist),
                states=dict(Counter(row['numeric_state'] for row in rows)),
                opinions=dict(Counter(row['research_opinion'] for row in rows)),rows=rows)
            arms[name]['completed_daily_actions']=dict(Counter(row['completed_daily_action'] for row in rows))
        result=dict(mode='PAPER_ONLY',scope=r['scope'],study_id=r['study_id'],shared_input_id=input_id,
            at=at.isoformat(),union_symbols=len(universe),quotes_present=len(set(quotes)&set(universe)),
            arms=arms,orders_sent=0,fills=[],outcome_status=r['outcome_status'])
        folder=self.root/'observations'/input_id
        folder.mkdir(parents=True,exist_ok=False)
        (folder/'input.json').write_text(canonical(common)+'\n',encoding='utf-8')
        (folder/'result.json').write_text(canonical(result)+'\n',encoding='utf-8')
        return result


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='command',required=True)
    reg=sub.add_parser('register');reg.add_argument('--dataset',required=True);reg.add_argument('--output',required=True)
    obs=sub.add_parser('observe');obs.add_argument('--study',required=True);obs.add_argument('--quotes')
    obs.add_argument('--dataset');obs.add_argument('--at')
    args=parser.parse_args()
    if args.command=='register':
        result=register(args.dataset,args.output)
        print(json.dumps(dict(study_id=result['study_id'],registered_at=result['registered_at'],
                              profile_formula=result['profile_formula']),ensure_ascii=False))
    else:
        quotes=read(args.quotes) if args.quotes else {}
        if isinstance(quotes,list):quotes={q['symbol']:q for q in quotes}
        if 'quotes' in quotes and isinstance(quotes['quotes'],list):quotes={q['symbol']:q for q in quotes['quotes']}
        result=Comparison(args.study).observe(quotes,args.at or datetime.now(TAIPEI),args.dataset)
        print(json.dumps(dict(shared_input_id=result['shared_input_id'],at=result['at'],
            arms={k:{n:v[n] for n in ('states','opinions','completed_daily_actions')} for k,v in result['arms'].items()},
            outcome_status=result['outcome_status']),ensure_ascii=False))
