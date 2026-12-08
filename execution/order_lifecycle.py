"""Owned order identities, exact cancellation and bounded replacement chains.

No replacement is sent here. Broker-confirmed terminal orders provide bounded
context to the original research, pretrade review and executor.
"""
from datetime import datetime,timedelta,timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3

from .ownership import is_manual_diagnostic

TW=timezone(timedelta(hours=8))
PENDING={'SEND_PENDING','SUBMITTED','ACKNOWLEDGED','PARTIALLY_FILLED','UNCONFIRMED'}
CANCELLED={'CANCELLED','PARTIALLY_FILLED_CANCELLED'}


def instant(value):
    d=datetime.fromisoformat(value)
    if d.tzinfo is None:raise ValueError('ORDER_TIMEZONE_REQUIRED')
    return d.astimezone(TW)


def load_policy(root):
    path=Path(root)/'config/order_management_live.json'
    if not path.exists():return None
    c=json.loads(path.read_text(encoding='utf-8-sig'))
    if c.get('enabled') is not True:return None
    ranges={'check_seconds':(15,60),'position_check_seconds':(30,300),'buy_review_seconds':(60,1800),
        'sell_review_seconds':(30,300),'profit_order_review_seconds':(60,1800),
        'agent_retry_seconds':(30,600),'max_replacements_per_chain':(1,5),
        'minimum_profit_exit_twd':(1,50),'desired_profit_risk_multiple':(.5,2)}
    if c.get('version')!='order-cycle-v1':raise ValueError('INVALID_ORDER_POLICY_VERSION')
    if type(c.get('stop_on_session_low')) is not bool:raise ValueError('INVALID_ORDER_STOP_POLICY')
    for key,(lo,hi) in ranges.items():
        value=c.get(key)
        if type(value) not in (int,float) or not math.isfinite(value) or not lo<=value<=hi:
            raise ValueError('INVALID_ORDER_POLICY:'+key)
    for key in set(ranges)-{'desired_profit_risk_multiple'}:
        if type(c[key]) is not int:raise ValueError('ORDER_POLICY_INTEGER_REQUIRED:'+key)
    c['sha256']=hashlib.sha256(json.dumps(c,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return c


def owned(detail,side):
    return (side in ('BUY','SELL') and not is_manual_diagnostic(detail)
        and detail.get('analysis_source')=='TW_OPPORTUNITY_FLOW'
        and detail.get('time_in_force')=='ROD' and detail.get('market_session')=='INTRADAY_ODD_LOT')


def read_orders(db_path):
    p=Path(db_path).resolve();con=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True,timeout=2)
    try:
        con.execute('BEGIN');rows=con.execute('SELECT decision_id,symbol,side,started_at,status,detail_json FROM execution_attempts ORDER BY started_at,rowid').fetchall()
    finally:con.close()
    result=[]
    for did,symbol,side,at,status,raw in rows:
        d=json.loads(raw or '{}')
        if not owned(d,side):continue
        qty=int(d.get('quantity') or 0);filled=int(d.get('filled_quantity') or 0)
        if not 0<=filled<=qty<=999 or qty==0:continue
        try:submitted=instant(d.get('submitted_at') or at)
        except (TypeError,ValueError):continue
        meta=d.get('order_management') or {}
        result.append(dict(decision_id=did,symbol=symbol,side=side,started_at=at,
            submitted_at=submitted.isoformat(),status=status,quantity=qty,filled_quantity=filled,
            remaining_quantity=qty-filled,limit_price=d.get('limit_price'),
            can_cancel=status in ('ACKNOWLEDGED','PARTIALLY_FILLED') and
                d.get('send_return_code',d.get('return_code'))==0 and bool(d.get('seq13')),
            cancel_requested=bool(d.get('order_cancel_requested_at') or d.get('exit_cancel_requested_at')),
            cancel_result=d.get('order_cancel_result'),
            cancel_verified_at=d.get('broker_cancel_verified_at'),
            chain_root=meta.get('chain_root') or did,management=meta,
            buy_plan=d.get('buy_plan'),entry_plan=d.get('entry_plan'),exit_plan=d.get('exit_plan'),
            exit_contract=d.get('flow_exit_contract'),analysis_reason=d.get('analysis_reason')))
    return result


def replacement_contexts(orders,at,policy):
    today=instant(at.isoformat()).date();groups={};result={};generations={}
    for row in orders:
        if instant(row['submitted_at']).date()!=today:continue
        groups.setdefault((row['symbol'],row['side']),[]).append(row)
    for key,rows in groups.items():
        canceled=[r for r in rows if r['status'] in CANCELLED and r['cancel_verified_at']]
        if canceled:
            generations[key]=hashlib.sha256(json.dumps([(r['decision_id'],r['cancel_verified_at'],r['filled_quantity']) for r in canceled]).encode()).hexdigest()
        last=rows[-1]
        if last['status'] not in CANCELLED or not last['cancel_verified_at']:continue
        if not last['management'].get('replan_requested'):
            if last['side']=='BUY' and last['management'].get('cancel_review_action')=='CANCEL_ONLY':
                result[key]=dict(blocked=True,reason='ORDER_CANCELLED_WITHOUT_REPLAN',remaining_quantity=0,parent_decision_id=last['decision_id'])
            continue
        chain=[r for r in rows if r['chain_root']==last['chain_root']]
        original=next((r for r in chain if r['decision_id']==last['chain_root']),None)
        if original is None:
            result[key]=dict(blocked=True,reason='REPLACEMENT_CHAIN_ORIGIN_MISSING',remaining_quantity=0,parent_decision_id=last['decision_id']);continue
        fills=sum(r['filled_quantity'] for r in chain);remaining=original['quantity']-fills
        if remaining<=0:continue
        if len(chain)-1>=policy['max_replacements_per_chain']:
            result[key]=dict(blocked=True,reason='REPLACEMENT_CHAIN_LIMIT',remaining_quantity=remaining,parent_decision_id=last['decision_id']);continue
        result[key]=dict(blocked=False,chain_root=original['decision_id'],parent_decision_id=last['decision_id'],
            original_quantity=original['quantity'],filled_before_current=fills,remaining_quantity=remaining,
            generation=generations.get(key),cancel_verified_at=last['cancel_verified_at'],
            previous_limit=last['limit_price'],agent_reason=last['management'].get('agent_reason'),
            advisory_limit=last['management'].get('advisory_limit'),
            original_plan=original.get('buy_plan'))
    return result,generations


def request_cancel_order(project_root,session,decision_id,*,stopped=lambda:False,
                         reason='',replan=False,advisory_limit=None):
    """Cancel exact owned SEQ13 once; shares/cash remain reserved until replay."""
    from .auto_advice_executor import LiveExecutionConfig
    from .execution_store import ExecutionStore
    from .capital_crosscheck import validate_seq13
    from capital_check import unpack
    root=Path(project_root)
    if stopped() or not LiveExecutionConfig.load(root/'config/execution_live.json').enabled:
        raise ValueError('ORDER_CANCEL_NOT_ACTIVE')
    if session.ensure_ready().ready is not True:raise ValueError('ORDER_CANCEL_BROKER_NOT_READY')
    store=ExecutionStore(root/'data/execution/live_execution.sqlite3',must_exist=True);at=datetime.now(TW)
    with store._connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute('SELECT symbol,side,status,detail_json FROM execution_attempts WHERE decision_id=?',(decision_id,)).fetchone()
        if not row:raise ValueError('ORDER_CANCEL_ORDER_MISSING')
        symbol,side,status,raw=row;d=json.loads(raw or '{}')
        if status in ('FILLED','CANCELLED','PARTIALLY_FILLED_CANCELLED','EXPIRED','PARTIALLY_FILLED_EXPIRED'):
            return dict(status='ORDER_ALREADY_TERMINAL_CANCEL_NOT_SENT',broker_cancel_sent=False,replacement_sent=False)
        if not owned(d,side) or status not in ('ACKNOWLEDGED','PARTIALLY_FILLED') or d.get('send_return_code',d.get('return_code'))!=0:
            raise ValueError('ORDER_CANCEL_UNVERIFIED_OR_NOT_OWNED')
        if not store.ai_trading_enabled(symbol):raise ValueError('ORDER_CANCEL_AI_DISABLED')
        submitted=instant(d['submitted_at'])
        if (submitted.date()!=at.astimezone(TW).date() or not '09:00:00'<=at.strftime('%H:%M:%S')<'13:30:00'):
            raise ValueError('ORDER_CANCEL_OUTSIDE_ORIGINAL_SESSION')
        if d.get('order_cancel_requested_at') or d.get('exit_cancel_requested_at'):
            return dict(status='CANCEL_ALREADY_REQUESTED_WAIT_FOR_BROKER',replacement_sent=False,shares_released=False)
        seq=validate_seq13(str(d.get('seq13') or ''))
        if stopped():raise ValueError('ORDER_CANCEL_STOPPED')
        meta=d.get('order_management') or {}
        meta.update(chain_root=meta.get('chain_root') or decision_id,
            cancel_review_action='CANCEL_AND_REPLAN' if replan else 'CANCEL_ONLY',
            replan_requested=bool(replan),agent_reason=str(reason)[:2000],advisory_limit=advisory_limit)
        d.update(order_management=meta,order_cancel_requested_at=at.isoformat())
        if side=='SELL':d['exit_cancel_requested_at']=at.isoformat()
        con.execute('UPDATE execution_attempts SET detail_json=? WHERE decision_id=?',(json.dumps(d,ensure_ascii=False),decision_id))
        store._insert_event(con,decision_id,'ORDER_CANCEL_REQUEST_CLAIMED',at.isoformat(),dict(side=side,replan_requested=bool(replan)))
    try:
        if stopped():raise ValueError('ORDER_CANCEL_STOPPED_BEFORE_SEND')
        code=unpack(session._skO.CancelOrderBySeqNo(session.user,False,session.account,seq))
        result=dict(status='CANCEL_REQUESTED_WAIT_FOR_BROKER' if code==0 else 'CANCEL_REJECTED_NEEDS_RECONCILIATION',
                    return_code=code,replacement_sent=False,shares_released=False,cash_released=False)
    except Exception as exc:
        result=dict(status='CANCEL_UNCONFIRMED_NEEDS_RECONCILIATION',error_type=type(exc).__name__,
                    replacement_sent=False,shares_released=False,cash_released=False)
    with store._connect() as con:
        # Preserve any fills/reconciliation written while the SDK call was running.
        con.execute('BEGIN IMMEDIATE')
        fresh=con.execute('SELECT detail_json FROM execution_attempts WHERE decision_id=?',(decision_id,)).fetchone()
        current=json.loads(fresh[0]);current['order_cancel_result']=result
        con.execute('UPDATE execution_attempts SET detail_json=? WHERE decision_id=?',(json.dumps(current,ensure_ascii=False),decision_id))
    store.append_event(decision_id,'ORDER_CANCEL_SEND_RESULT',result)
    return result


def validate_replacement_before_send(store,decision_id,symbol,side,quantity,metadata,*,at=None):
    if not metadata:return
    from .risk_guard import RiskRejected
    policy=load_policy(Path(store.path).resolve().parents[2])
    if not policy:raise RiskRejected('ORDER_REPLACEMENT_POLICY_NOT_ACTIVE')
    if symbol in store.pending_reconciliation_symbols(exclude_decision_id=decision_id):
        raise RiskRejected('ORDER_REPLACEMENT_WAIT_FOR_FINAL_BROKER_STATE')
    orders=[r for r in read_orders(store.path) if r['decision_id']!=decision_id]
    contexts,_=replacement_contexts(orders,at or datetime.now(TW),policy)
    current=contexts.get((symbol,side))
    if not current or current.get('blocked'):raise RiskRejected('ORDER_REPLACEMENT_NOT_AUTHORIZED')
    for key in ('chain_root','parent_decision_id','generation','original_quantity','filled_before_current'):
        if current.get(key)!=metadata.get(key):raise RiskRejected('ORDER_REPLACEMENT_STATE_CHANGED')
    if not 0<quantity<=current['remaining_quantity']:
        raise RiskRejected('ORDER_REPLACEMENT_EXCEEDS_CONFIRMED_REMAINDER')
