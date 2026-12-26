"""Durable periodic supervision of BOTH BUY and SELL orders, without direct sends."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from execution.order_lifecycle import PENDING,read_orders,replacement_contexts,instant
from .common import TAIPEI,digest
from .data import validate_quote
from .etf_trend_sleeve import DECISION_PREFIX as SLEEVE_DECISION_PREFIX


class Journal:
    def __init__(self,state):
        self.path=Path(state)/'order_supervision.sqlite3';self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS orders(decision_id TEXT PRIMARY KEY,status TEXT NOT NULL,next_review REAL NOT NULL,token TEXT,data TEXT NOT NULL)')

    @contextmanager
    def connect(self):
        c=sqlite3.connect(self.path,timeout=5)
        try:
            with c:yield c
        finally:c.close()

    def get(self,did):
        with self.connect() as c:r=c.execute('SELECT status,next_review,token,data FROM orders WHERE decision_id=?',(did,)).fetchone()
        return dict(status=r[0],next_review=r[1],token=r[2],data=json.loads(r[3])) if r else None

    def save(self,order,status,next_review=0,*,token=None,reason=None):
        data={k:order.get(k) for k in ('symbol','side','submitted_at','quantity','filled_quantity','remaining_quantity','limit_price')}
        data.update(reason=reason,checked_at=datetime.now(TAIPEI).isoformat())
        with self.connect() as c:c.execute('INSERT OR REPLACE INTO orders VALUES(?,?,?,?,?)',
            (order['decision_id'],status,next_review,token,json.dumps(data,ensure_ascii=False)))

    def claim(self,order,now):
        from uuid import uuid4
        with self.connect() as c:
            c.execute('BEGIN IMMEDIATE');r=c.execute('SELECT next_review FROM orders WHERE decision_id=?',(order['decision_id'],)).fetchone()
            if r and r[0]>now:return None
            token=uuid4().hex;data={k:order.get(k) for k in ('symbol','side','quantity','filled_quantity','remaining_quantity')}
            c.execute('INSERT OR REPLACE INTO orders VALUES(?,?,?,?,?)',(order['decision_id'],'AGENT_REVIEW',now+240,token,json.dumps(data)))
            return token


def request_for(order,quote,snapshot,policy):
    from candidate_analyzer import object_schema
    schema=object_schema(dict(order_ref=dict(type='string'),symbol=dict(type='string'),
        action=dict(type='string',enum=['WAIT','CANCEL_ONLY','CANCEL_AND_REPLAN']),reason=dict(type='string'),
        next_review_seconds=dict(type='integer',minimum=30,maximum=600),
        advisory_limit=dict(type=['number','null'])))
    clean={k:order.get(k) for k in ('symbol','side','submitted_at','quantity','filled_quantity','remaining_quantity','limit_price','buy_plan','entry_plan','exit_plan','analysis_reason')}
    clean['order_ref']=digest(order['decision_id'])[:16]
    return dict(store=False,instructions='''你是本系統已送委託的週期監管代理，使用繁體中文。
只可 WAIT、CANCEL_ONLY、CANCEL_AND_REPLAN；不能在本回覆直接送新買賣單。
核對原計畫、已成交及剩餘股數、最新有效零股買賣價、原失效價、目標與委託等待時間。
固定限價買單等待回落是合法狀態；現價高於限價本身不是應追價的理由。不要為增加成交次數而追價。
買進假說失效或不值得繼續等待可撤單；只有原假說仍有依據但需重定價／股數，才選 CANCEL_AND_REPLAN。
即時風險賣單長時間高於目前買價時，優先撤單後重審；預掛停利未到目標時可繼續等待。
advisory_limit 只是建議，不能變成替代單授權；新買須重新雙方研究與下單前複核，新賣須重新持倉與下單前複核。
撤單受理不是撤單完成。必須等券商確認最後成交／撤單、刷新持倉及可用資金後才重審剩餘量；不得重複送出原股數。
無法確認委託或行情時選 WAIT，說明缺口。''',
        input=json.dumps(dict(order=clean,quote={k:quote.get(k) for k in ('quote_timestamp','bid','ask','last_price','low','high')},
            account={k:snapshot.get(k) for k in ('checked_at','budget_status','current_buy_budget_twd')},
            limits=dict(max_replacements_per_chain=policy['max_replacements_per_chain'],
                        minimum_profit_exit_twd=policy['minimum_profit_exit_twd'])),ensure_ascii=False),
        text=dict(format=dict(type='json_schema',name='pending_order_management',strict=True,schema=schema)),max_output_tokens=None)


def validate_decision(plan,order):
    if (plan.get('order_ref')!=digest(order['decision_id'])[:16] or plan.get('symbol')!=order['symbol']
            or plan.get('action') not in ('WAIT','CANCEL_ONLY','CANCEL_AND_REPLAN')
            or not isinstance(plan.get('reason'),str) or not plan['reason'].strip()
            or type(plan.get('next_review_seconds')) is not int or not 30<=plan['next_review_seconds']<=600):
        raise ValueError('INVALID_ORDER_MANAGEMENT_DECISION')
    limit=plan.get('advisory_limit')
    if limit is not None:
        from execution.planned_entry import validate_price
        validate_price(limit,'ETF' if order['symbol'].startswith('00') else 'STOCK')
    return plan


class OrderCycle:
    def __init__(self,runtime,state,policy,clock=None):
        self.runtime=runtime;self.policy=policy;self.journal=Journal(state)
        self.now=clock or (lambda:datetime.now(TAIPEI))
        self.orders=[];self.contexts={};self.generations={};self.last_summary=[]

    def reconcile(self,at=None):
        at=at or datetime.now(TAIPEI);self.orders=read_orders(self.runtime.store.path)
        self.contexts,self.generations=replacement_contexts(self.orders,at,self.policy)
        for order in self.orders:
            prior=self.journal.get(order['decision_id'])
            if order['status'] not in PENDING:
                context=self.contexts.get((order['symbol'],order['side']))
                state=('REPLAN_BLOCKED' if context.get('blocked') else 'REPLAN_READY') if context and context.get('parent_decision_id')==order['decision_id'] else order['status']
                if prior is None or prior['status']!=state:self.journal.save(order,state,reason=context.get('reason') if context else None)
        self._summarize()

    def _summarize(self):
        rows=[]
        for order in self.orders:
            j=self.journal.get(order['decision_id'])
            if order['status'] not in PENDING and (not j or j['status'] not in ('REPLAN_READY','REPLAN_BLOCKED')):continue
            rows.append(dict(order_ref=digest(order['decision_id'])[:16],symbol=order['symbol'],side=order['side'],
                broker_ledger_status=order['status'],state=j['status'] if j else 'AWAITING_REVIEW',
                quantity=order['quantity'],filled_quantity=order['filled_quantity'],remaining_quantity=order['remaining_quantity'],
                next_review_at=datetime.fromtimestamp(j['next_review'],TAIPEI).isoformat() if j and j['next_review'] else None,
                reason=(j['data'].get('reason') if j else None)))
        self.last_summary=rows

    def pending_symbols(self):return sorted({r['symbol'] for r in self.orders if r['status'] in PENDING})
    def replan_symbols(self):return sorted({s for (s,side),c in self.contexts.items() if side=='BUY' and not c.get('blocked')})

    def run(self,dataset,at=None):
        runtime=self.runtime;reports=[]
        runtime.refresh()
        at=at or self.now();now=at.timestamp()
        from .execution_bridge import verified_snapshot
        verified_snapshot(runtime.snapshot,at,need_buying_power=False)
        self.reconcile(at)
        pending=[r for r in self.orders if r['status'] in PENDING]
        symbols=sorted({r['symbol'] for r in pending if r['can_cancel'] and not r['cancel_requested']
                        and not r['decision_id'].startswith(SLEEVE_DECISION_PREFIX)})
        quotes=runtime.fetch_quotes(symbols,dataset) if symbols else {}
        for order in pending:
            did=order['decision_id'];q=quotes.get(order['symbol']) or {}
            if did.startswith(SLEEVE_DECISION_PREFIX):
                # Rule-only sleeve: its ROD order is never cancelled or replanned by the order agent.
                self.journal.save(order,'RULE_SLEEVE_ROD_NO_AGENT',now+self.policy['check_seconds'],
                    reason='0050 趨勢獨立額度的盤中零股 ROD 委託；不經 AI 撤改單，未成交部分收盤失效後由規則於下個交易日重新判斷。');continue
            if order['cancel_requested']:
                result=(order.get('cancel_result') or {}).get('status','CANCEL_REQUESTED_WAIT_FOR_BROKER')
                self.journal.save(order,result,now+self.policy['check_seconds'],reason='等待券商最後成交及撤單確認；原股數與圈存尚未釋放。');continue
            if not order['can_cancel']:
                self.journal.save(order,'UNCONFIRMED_ORDER_NO_REPLACEMENT',now+self.policy['check_seconds'],reason='券商受理／序號未核實，不撤不重送。');continue
            age=(at-instant(order['submitted_at'])).total_seconds()
            threshold=(self.policy['buy_review_seconds'] if order['side']=='BUY' else
                       self.policy['profit_order_review_seconds'] if order.get('exit_plan') else self.policy['sell_review_seconds'])
            checked=q if q.get('ask') is not None or order['side']=='BUY' else {**q,'ask':q.get('bid')}
            _,problem=validate_quote(checked,order['symbol'],q.get('exchange'),self.now(),60)
            if not problem and (q.get('source')!='CAPITAL_SKCOM' or q.get('exchange') not in ('TWSE','TPEX') or q.get('source_market_number')!={'TWSE':5,'TPEX':6}.get(q.get('exchange'))):problem='ORDER_MARKET_UNVERIFIED'
            if problem:
                self.journal.save(order,'AWAITING_FRESH_ORDER_QUOTE',now+self.policy['check_seconds'],reason=problem);continue
            stop=(order.get('buy_plan') or {}).get('invalidation_price')
            invalid_buy=order['side']=='BUY' and stop is not None and (
                q['bid']<=stop or q['last_price']<=stop or q.get('low') is not None and q['low']<=stop)
            if age<threshold and not invalid_buy:
                self.journal.save(order,'INITIAL_WAIT',now+min(threshold-age,self.policy['check_seconds']));continue
            token=self.journal.claim(order,now)
            if token is None:continue
            try:
                # A thesis already invalidated by today's observed low must not
                # wait for a model call before stopping the unfilled purchase.
                urgent_sell=order['side']=='SELL' and not order.get('exit_plan') and q['bid']<float(order['limit_price'])
                if invalid_buy or urgent_sell:
                    plan=dict(action='CANCEL_ONLY' if invalid_buy else 'CANCEL_AND_REPLAN',
                        reason='原買進失效價已被當日價格碰到，撤掉剩餘買單。' if invalid_buy else '即時退出單等待超過期限且有效買價低於原限價；撤單確認後重審剩餘量。',
                        next_review_seconds=self.policy['check_seconds'],advisory_limit=None)
                else:
                    raw,_=runtime.provider(request_for(order,q,runtime.snapshot,self.policy))
                    plan=validate_decision(json.loads(raw),order)
                if plan['action']=='WAIT':
                    self.journal.save(order,'AGENT_WAIT',self.now().timestamp()+plan['next_review_seconds'],reason=plan['reason']);continue
                if not (invalid_buy or urgent_sell):
                    runtime.refresh();verified_snapshot(runtime.snapshot,self.now(),need_buying_power=False)
                    fresh=runtime.fetch_quotes([order['symbol']],dataset).get(order['symbol']) or {}
                    checked=fresh if fresh.get('ask') is not None or order['side']=='BUY' else {**fresh,'ask':fresh.get('bid')}
                    _,problem=validate_quote(checked,order['symbol'],fresh.get('exchange'),self.now(),60)
                    if not problem and (fresh.get('source')!='CAPITAL_SKCOM' or fresh.get('exchange') not in ('TWSE','TPEX') or fresh.get('source_market_number')!={'TWSE':5,'TPEX':6}.get(fresh.get('exchange'))):problem='ORDER_MARKET_UNVERIFIED'
                    price_key='ask' if order['side']=='BUY' else 'bid'
                    if problem or abs(float(fresh.get(price_key,0))/float(q[price_key])-1)>.003:
                        self.journal.save(order,'ORDER_REVIEW_PRICE_CHANGED',now+self.policy['check_seconds'],reason=problem or '價格已改變，先重新規劃。');continue
                if runtime.stopped() or runtime.read_only:
                    self.journal.save(order,'READ_ONLY_OR_STOPPED',now+self.policy['check_seconds']);continue
                result=runtime.cancel_order(did,reason=plan['reason'],replan=plan['action']=='CANCEL_AND_REPLAN',advisory_limit=plan.get('advisory_limit'))
                reports.append(dict(symbol=order['symbol'],side=order['side'],**result))
                self.journal.save(order,result['status'],now+self.policy['check_seconds'],reason=plan['reason'])
            except Exception as exc:
                from config import redact
                self.journal.save(order,'ORDER_AGENT_OR_CANCEL_ERROR',now+self.policy['agent_retry_seconds'],reason=redact(type(exc).__name__+':'+str(exc))[:500])
        self._summarize()
        return dict(reports=reports,orders=deepcopy(self.last_summary),replan_symbols=self.replan_symbols(),
                    state='PENDING_BROKER_CONFIRMATION' if pending else 'NO_PENDING_ORDERS')
