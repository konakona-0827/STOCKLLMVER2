"""Foreground research plus a separate, serialized live execution worker."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import importlib.util
from pathlib import Path
import threading
import time

from .common import ROOT,TAIPEI,read,save,stamp,digest
from .recovery import observe


def resolve_account_root(explicit=None):
    from runtime_paths import resolve_state_root,validate_state_root
    return validate_state_root(explicit) if explicit else resolve_state_root(ROOT)


def doctor(explicit=None):
    root=resolve_account_root(explicit)
    cfg=read(root/'config/execution_live.json')
    deps={name:importlib.util.find_spec(name) is not None for name in ('openai','agents','jsonschema','comtypes','tkinter')}
    return dict(account_state_root=str(root),existing_account_reused=True,dependencies=deps,
        executor_enabled=cfg.get('enabled') is True,planned_limits_enabled=cfg.get('planned_limits_enabled') is True,
        commission_assumption_twd=cfg.get('minimum_commission_twd',cfg.get('min_buy_fee_reserve_twd',20)),
        broker_login_tested=False,orders_sent=0,ready=all(deps.values()) and cfg.get('enabled') is True)


def quote_rotation(research,priority_cursor,explore_cursor,limit=20):
    """Keep reviewed plans first; rotate other eligible plans ahead of blocked research."""
    ready=[c['symbol'] for c in research if c['state']=='RESEARCH_READY'][:limit]
    preferred=[c['symbol'] for c in research if c['symbol'] not in ready
               and isinstance(c.get('packet'),dict) and c['packet'].get('selected_routes')]
    other=[c['symbol'] for c in research if c['symbol'] not in ready and c['symbol'] not in preferred]
    capacity=limit-len(ready)
    reserve=min(4,len(other),max(0,capacity-1)) if preferred else capacity

    def rotate(items,cursor,size):
        if not items:return [],0
        cursor%=len(items);size=min(size,len(items))
        return (items+items)[cursor:cursor+size],(cursor+size)%len(items)

    active,priority_cursor=rotate(preferred,priority_cursor,capacity-reserve)
    explore,explore_cursor=rotate(other,explore_cursor,capacity-len(active))
    return ready+active+explore,priority_cursor,explore_cursor


class LiveCoordinator:
    def __init__(self,account_root,state,p,stop_event=None,*,read_only=False,runtime=None,on_change=None):
        from .legacy_runtime import LegacyRuntime
        from .execution_bridge import ExecutionBridge
        self.state=Path(state);self.state.mkdir(parents=True,exist_ok=True)
        self.policy=p;self.stop=stop_event or threading.Event()
        self.runtime=runtime or LegacyRuntime(account_root,self.state/'broker',p['model'],read_only=read_only,stop_event=self.stop)
        from .activity import activity_for
        self.activity=activity_for(self.runtime)
        self.on_change=on_change
        self.bridge=ExecutionBridge(self.runtime,self.state,p)
        self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='flow-execution')
        self.future=None;self.pending=None;self.last_refresh=0;self.last_quote_refresh=0;self.quote_cursor=0;self.quotes={};self.events={};self.contexts={};self.snapshot={}
        self.lock=threading.RLock();self.closed=False;self.dataset=None
        self.last_maintenance=0
        self.priority_quote_cursor=0
        self.broker_read_error=None
        self.quote_feed_error=None
        self.session_reset_failures=0
        self.session_recovery_requested=False
        self.research_refresh_required=False
        self.modular_rotation_key=None
        self.symbol_rotation=None

    def check_session_recovery(self,errors):
        failed=any('CapitalReplySessionError' in str(error) and 'Reply reset failed: rc=9999' in str(error)
                   for error in (errors or []))
        if not failed:
            self.session_reset_failures=0
            return False
        self.session_reset_failures+=1
        self.record_broker_read_error(RuntimeError('BROKER_REPLY_RESET_FAILED:rc=9999'))
        from .recovery import market_closed_reason
        # Closed-day rc=9999 is the broker being offline; a process restart cannot fix it.
        if self.session_reset_failures>=3 and not self.session_recovery_requested and not market_closed_reason(time.time()):
            from .recovery import get_probe
            probe=get_probe()
            if probe is not None:
                self.session_recovery_requested=True
                observe('BROKER_SESSION_RESTART_REQUESTED')
                probe.request_restart('BROKER_REPLY_RESET_FAILED')
        return True

    def publish(self,**extra):
        with self.lock:
            rows=[]
            for row in self.snapshot.get('inventory_comparison',[]):
                symbol=row['symbol'];basis=(self.snapshot.get('ai_committed_positions') or [])
                cost=next((b for b in basis if b['symbol']==symbol),{})
                broker_cost=(self.snapshot.get('verified_position_costs') or {}).get(symbol) or {}
                rows.append(dict(symbol=symbol,broker_qty=row.get('broker_cash_qty'),
                    manual_qty=max(0,int(row.get('broker_cash_qty') or 0)-int(row.get('ai_qty') or 0)),
                    ai_qty=row.get('ai_qty'),broker_cost=broker_cost.get('average_unit_cost_twd') if broker_cost.get('verified') else None,
                    ai_cost=cost.get('average_unit_cost_twd'),user_handoff=self.runtime.handoff_context(symbol,int(row.get('ai_qty') or 0))))
            status=dict(system='TW Opportunity Flow Live',checked_at=self.snapshot.get('checked_at'),
                account_identity=self.runtime.account_identity,budget_status=self.snapshot.get('budget_status'),
                buy_budget_twd=self.snapshot.get('current_buy_budget_twd'),positions=rows,
                read_only=self.runtime.read_only,stopping=self.stop.is_set(),execution_running=self.future is not None,
                broker_quote_count=len(self.quotes),quote_feed_error=self.quote_feed_error,
                errors=self.snapshot.get('errors',[]),**extra)
            modular=getattr(self.runtime,'modular_strategy',None)
            if modular is not None:status['modular_strategy']=modular.status
            if getattr(self.runtime,'rolling_plan',None):status['rolling_plan']=self.runtime.rolling_plan
            sleeve=getattr(self.runtime,'etf_trend_sleeve',None)
            if sleeve is not None:status['etf_trend_sleeve']=deepcopy(sleeve.status)
            cycle=getattr(self.runtime,'order_cycle',None)
            if cycle:status['order_management']=dict(policy=self.runtime.order_policy,orders=deepcopy(cycle.last_summary))
            if self.symbol_rotation is not None:
                status['quote_rotation']=self.symbol_rotation.coverage(datetime.now(TAIPEI))
            save(self.state/'live_status.json',status)
            if self.on_change is not None:self.on_change()
            return status

    def refresh_account(self):
        with self.lock:
            observe('ACCOUNT_CHECK_STARTED')
            try:
                self.snapshot=self.runtime.refresh()
            except (TimeoutError, RuntimeError) as exc:
                observe('ACCOUNT_CHECK_FAILED')
                self.record_broker_read_error(exc)
                self.check_session_recovery([str(exc)])
                raise
            finally:
                self.last_refresh=time.monotonic()
            if self.check_session_recovery(self.snapshot.get('errors')):
                return self.snapshot
            if self.broker_read_error is not None:
                if (self.snapshot.get('inventory_checked') is not True or self.snapshot.get('errors')
                        or self.snapshot.get('reconciliation_errors')):
                    self.publish()
                    return self.snapshot
                self.record_broker_event('BROKER_READ_RECOVERED', checked_at=self.snapshot.get('checked_at'))
                self.broker_read_error=None
                self.session_recovery_requested=False
            self.publish()
            observe('ACCOUNT_RECONCILED' if self.snapshot.get('inventory_checked') is True
                and not self.snapshot.get('errors') and not self.snapshot.get('reconciliation_errors')
                else 'ACCOUNT_CHECK_FAILED')
            return self.snapshot

    def record_broker_event(self, kind, **detail):
        from .state import Ledger
        ledger=Ledger(self.state)
        try:
            ledger.feed(datetime.now(TAIPEI).isoformat(),kind,detail)
        finally:
            ledger.close()

    def record_broker_read_error(self, exc):
        from config import redact
        error=redact(f'{type(exc).__name__}: {exc}')
        self.last_refresh=time.monotonic()
        changed=error!=self.broker_read_error
        self.broker_read_error=error
        self.quotes={}
        self.pending=None
        self.snapshot={**self.snapshot,'status':'ERROR','errors':[error],
                       'inventory_checked':False,'broker_inventory_verified':False,
                       'buy_sources_verified':False,'budget_status':'BLOCKED',
                       'current_buy_budget_twd':'0','buy_block_reasons':['BROKER_READ_UNVERIFIED']}
        self.publish()
        if changed:
            self.record_broker_event('BROKER_READ_ERROR',error=error)

    def pulse(self,dataset,previous=None):
        from .company_events import current_events,for_symbols
        from execution.broker_runtime import QuoteFeedError
        self.dataset=dataset
        if time.monotonic()-self.last_refresh>=60 or not self.snapshot:self.refresh_account()
        if time.monotonic()-self.last_quote_refresh>=60:
            held=[s for s,q in self.runtime.store.ai_positions().items() if q>0]
            modular=getattr(self.runtime,'modular_strategy',None)
            if modular is not None:
                modular.refresh_candidates(dataset,datetime.now(TAIPEI),self.policy)
                rotation_key=digest([modular.version,dataset.get('manifest_sha256'),
                                     datetime.now(TAIPEI).date().isoformat(),sorted(modular.watchlist)])
                if self.modular_rotation_key!=rotation_key:
                    try:saved=read(self.state/'candidate_rotation.json')
                    except (OSError,ValueError):saved={}
                    from .quote_rotation import SymbolRotation
                    self.symbol_rotation=SymbolRotation(modular.watchlist,rotation_key,saved)
                    self.modular_rotation_key=rotation_key
                by_symbol={c['symbol']:c for c in (previous or {}).get('candidates',[])}
                research=[by_symbol.get(s,dict(symbol=s,state='MODULAR_STRATEGY_WAIT')) for s in modular.watchlist]
                selected=self.symbol_rotation.select(research,modular.selection['quote_batch_size'])
            else:
                research=sorted([c for c in (previous or {}).get('candidates',[]) if c.get('packet')],
                    key=lambda c:(c['state'] not in ('RESEARCH_READY','REVIEW_PENDING','REVIEW_IN_FLIGHT','REVIEW_DEFERRED_LIVE_QUOTE'),-c.get('rank_score',0),c['symbol']))
                if not research:
                    from .engine import build
                    p=self.runtime.effective_policy(self.policy)
                    research=[build(s,dataset,datetime.now(TAIPEI),p) for s in dataset['grouped']]
                    research=sorted([c for c in research if c['state'] in ('REVIEW_PENDING','ECONOMIC_BLOCKED')],
                        key=lambda c:(c['state']!='REVIEW_PENDING',-c.get('rank_score',0),c['symbol']))
                selected,self.priority_quote_cursor,self.quote_cursor=quote_rotation(
                    research,getattr(self,'priority_quote_cursor',0),self.quote_cursor)
            cycle=getattr(self.runtime,'order_cycle',None)
            watched=(cycle.pending_symbols()+cycle.replan_symbols()) if cycle else []
            symbols=list(dict.fromkeys(held+watched+selected))
            try:
                from .execution_bridge import fetch_buy_quotes
                fresh=fetch_buy_quotes(self.runtime,symbols,dataset) if symbols else {}
            except QuoteFeedError as exc:
                with self.lock:
                    changed = self.quote_feed_error != str(exc)
                    self.quote_feed_error = str(exc)
                    self.quotes = {}
                    self.pending = None
                    self.last_quote_refresh = time.monotonic()
                    self.publish()
                    if changed:
                        self.record_broker_event('QUOTE_FEED_BLOCKED', reason=str(exc))
                raise
            except (TimeoutError, RuntimeError) as exc:
                with self.lock:
                    self.record_broker_read_error(exc)
                raise
            if modular is not None:
                from .quote_rotation import retained_quotes
                checked=datetime.now(TAIPEI)
                self.symbol_rotation.record(selected,fresh,checked)
                save(self.state/'candidate_rotation.json',self.symbol_rotation.export())
                self.quotes=retained_quotes(self.quotes,fresh,[*modular.watchlist,*held],checked)
            else:
                self.quotes=fresh
            if self.quote_feed_error:
                from .data import validate_quote
                checked = datetime.now(TAIPEI)
                if any(validate_quote(q, s, q.get('exchange'), checked, 60)[1] is None
                       and q.get('source_market_number') == {'TWSE': 5, 'TPEX': 6}.get(q.get('exchange'))
                       for s, q in fresh.items()):
                    self.quote_feed_error = None
                    self.record_broker_event('QUOTE_FEED_RECOVERED')
            source=current_events(self.state/'company_events',datetime.now(TAIPEI))
            markets={s:(dataset.get('master',{}).get(s) or {}).get('exchange') or bars[-1]['exchange']
                     for s,bars in dataset['grouped'].items() if bars}
            for s in symbols:
                if s not in markets:markets[s]=(self.quotes.get(s) or {}).get('exchange')
            from .cycle_live import TERM
            horizon=TERM if getattr(modular,'cycle',None) else self.policy['holding_sessions']
            self.events=for_symbols(source,markets,datetime.now(TAIPEI),horizon)
            self.last_quote_refresh=time.monotonic()
        self.runtime.disclosures=deepcopy(self.events)
        # Reconcile context after any fills/handoff; quote errors never use MIS as execution evidence.
        self.contexts=self.runtime.contexts(dataset,self.quotes)
        self.publish()
        return self.runtime.effective_policy(self.policy),deepcopy(self.quotes),deepcopy(self.events),deepcopy(self.contexts)

    def offer(self,result,dataset):
        self.drain()
        from .execution_audit import record
        candidates=result['candidates']
        record(self.state,candidates,'OFFER_RECEIVED')
        if self.stop.is_set() or self.broker_read_error:
            record(self.state,candidates,'BLOCKED','USER_STOPPED' if self.stop.is_set() else 'BROKER_READ_UNVERIFIED')
            return
        ready=any(c['state']=='RESEARCH_READY' for c in result['candidates'])
        # The execution worker needs approved plans only, not another complete
        # copy of every stock's frozen history and cached model responses.
        selected=dict(candidates=[deepcopy(c) for c in result['candidates'] if c['state']=='RESEARCH_READY'])
        if self.future is not None:
            if ready:
                if self.pending:record(self.state,self.pending[0]['candidates'],'SUPERSEDED','FRESH_RESEARCH_REPLACED_PENDING')
                self.pending=(selected,dataset)
                record(self.state,selected['candidates'],'QUEUED','WAITING_FOR_EXECUTION_WORKER')
        elif ready or any(q>0 for q in self.runtime.store.ai_positions().values()) or (
                getattr(self.runtime,'order_cycle',None) and self.runtime.order_cycle.pending_symbols()) or self.sleeve_due():
            self.pending=None
            record(self.state,selected['candidates'],'QUEUED')
            self.future=self.pool.submit(self.bridge.step,selected,dataset,datetime.now(TAIPEI))

    def drain(self):
        if self.future is not None and self.future.done():
            try:
                report=self.future.result();save(self.state/'latest_flow_execution.json',report)
                if (report.get('order_management') or {}).get('replan_symbols'):
                    self.research_refresh_required=True;self.last_quote_refresh=0
                failed={b.get('symbol') for b in report.get('blocked',[]) if b.get('reason')=='FRESH_TRADE_ECONOMICS_FAILED'}
                if failed:
                    self.research_refresh_required=True;self.last_quote_refresh=0
                    if self.pending:
                        previous,ds=self.pending
                        self.pending=(dict(candidates=[c for c in previous['candidates'] if c['symbol'] not in failed]),ds)
                latest=getattr(self.runtime,'snapshot',None)
                if latest and latest.get('checked_at')!=self.snapshot.get('checked_at'):
                    self.snapshot=deepcopy(latest)
                self.publish(last_execution=report)
            except Exception as exc:
                error=dict(status='EXECUTION_CYCLE_ERROR',error=type(exc).__name__+':'+str(exc)[:180])
                save(self.state/'latest_flow_execution.json',error);self.publish(last_execution=error)
            self.future=None
        if self.future is None and self.pending is not None and not self.stop.is_set() and not self.broker_read_error:
            result,dataset=self.pending;self.pending=None
            self.future=self.pool.submit(self.bridge.step,result,dataset,datetime.now(TAIPEI))

    def maintenance(self,force=False):
        """Existing holdings keep their exit path even if daily collection fails."""
        self.drain()
        if not self.stop.is_set() and time.monotonic()-self.last_refresh>=60:
            try:self.refresh_account()
            except (TimeoutError,RuntimeError):return  # Next scheduled pass retries; no manual re-enable.
        cycle=getattr(self.runtime,'order_cycle',None)
        needs_orders=bool(cycle and cycle.pending_symbols())
        needs_positions=bool(cycle and any(q>0 for q in self.runtime.store.ai_positions().values())) or self.sleeve_due()
        interval=(self.runtime.order_policy['check_seconds'] if needs_orders else
                  self.runtime.order_policy['position_check_seconds'] if needs_positions else 60)
        if ((force or needs_orders or needs_positions) and self.runtime.can_trade_now() and self.dataset is not None
                and time.monotonic()-self.last_maintenance>=interval):
            self.last_maintenance=time.monotonic()
            self.offer(dict(candidates=[]),self.dataset)

    def sleeve_due(self):
        sleeve=getattr(self.runtime,'etf_trend_sleeve',None)
        if sleeve is None:return False
        try:
            from .etf_trend_sleeve import SYMBOL
            return sleeve.due(int(self.runtime.store.ai_positions().get(SYMBOL,0)))
        except Exception:
            return False

    def transfer(self,symbol,quantity,cost=None):
        with self.lock:
            result=self.runtime.transfer(symbol,quantity,cost)
            self.snapshot=deepcopy(self.runtime.snapshot);self.contexts={};self.last_refresh=0
            self.publish(last_handoff=result)
            return result

    def close(self):
        if self.closed:return
        self.stop.set();self.pool.shutdown(wait=True,cancel_futures=True)
        with self.lock:self.runtime.close();self.closed=True
