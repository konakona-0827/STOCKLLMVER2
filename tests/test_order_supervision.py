"""Real isolated ledger + fake SDK: no account, network, or financial side effects."""
from copy import deepcopy
from datetime import datetime,timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from config import CODE_ROOT,TAIPEI
from execution.execution_store import ExecutionStore
from execution.models import Side
from execution.order_lifecycle import load_policy,read_orders,replacement_contexts,request_cancel_order,validate_replacement_before_send
from opportunity_flow.common import digest
from opportunity_flow.order_cycle import OrderCycle

AT=datetime(2026,12,8,10,tzinfo=TAIPEI)
class Clock(datetime):
    @classmethod
    def now(cls,tz=None):return AT.astimezone(tz) if tz else AT.replace(tzinfo=None)

class Runtime:
    def __init__(self,root):
        self.root=root;self.store=ExecutionStore(root/'data/execution/live_execution.sqlite3')
        self.read_only=False;self.stopped=lambda:False
        self.snapshot=dict(checked_at=AT.isoformat(),status='OK',errors=[],inventory_checked=True,
            reconciliation_errors=[],broker_inventory_verified=True,budget_status='READY',current_buy_budget_twd=10000)
        self.quote=dict(symbol='1815',exchange='TWSE',source='CAPITAL_SKCOM',source_market_number=5,
            quote_status='LIVE',is_trial=False,quote_basis='capital_intraday_odd_lot',quote_timestamp=AT.isoformat(),
            last_price=100,bid=100,ask=100.5,low=98,high=102)
        self.session=SimpleNamespace(user='fake',account='fake',ensure_ready=Mock(return_value=SimpleNamespace(ready=True)),
            _skO=SimpleNamespace(CancelOrderBySeqNo=Mock(return_value=('accepted',0))))
        self.provider=Mock(side_effect=self.answer)
        self.cycle=OrderCycle(self,root/'cycle',load_policy(root),clock=lambda:AT)
    def answer(self,request):
        order=json.loads(request['input'])['order']
        return json.dumps(dict(order_ref=order['order_ref'],symbol=order['symbol'],action='CANCEL_AND_REPLAN',
            reason='Review original hypothesis and price after broker confirmation',next_review_seconds=60,advisory_limit=None)),{}
    def refresh(self):self.cycle.reconcile(AT);return self.snapshot
    def fetch_quotes(self,symbols,dataset):return {s:deepcopy(self.quote) for s in symbols}
    def cancel_order(self,did,**kwargs):
        with patch('execution.order_lifecycle.datetime',Clock):return request_cancel_order(self.root,self.session,did,**kwargs)

class SupervisionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        (self.root/'config').mkdir()
        (self.root/'config/execution_live.json').write_text('{"enabled":true}',encoding='utf8')
        (self.root/'config/order_management_live.json').write_text((CODE_ROOT/'config/order_management_live.json').read_text('utf8'),encoding='utf8')
        self.r=Runtime(self.root);self.s=self.r.store
    def order(self,did='D',side='BUY',qty=10,filled=0,management=None,status=None):
        d=dict(analysis_source='TW_OPPORTUNITY_FLOW',time_in_force='ROD',market_session='INTRADAY_ODD_LOT',
            submitted_at=(AT-timedelta(minutes=10)).isoformat(),seq13='1234567890123',send_return_code=0,
            quantity=qty,filled_quantity=filled,limit_price=100,required_twd_with_buffer=str(qty*102),
            buy_plan=dict(invalidation_price=95,target_price=110))
        if management:d['order_management']=management
        if side=='SELL':self.s.bootstrap_ai_qty('1815',qty)
        self.s.claim(did,'R','1815',side);self.s.mark_send_pending(did,d);self.s.mark_submitted(did,d)
        if filled:self.s.finish_with_fill(did,'PARTIALLY_FILLED',d,'1815',Side(side),filled)
        else:self.s.finish(did,status or 'ACKNOWLEDGED',d)
        return d
    def run_cycle(self):return self.r.cycle.run({})
    def confirm(self,did='D',filled=0):
        self.s.reconcile_broker_cancel(did,'1234567890123',filled);self.r.cycle.reconcile(AT)
    def context(self):return self.r.cycle.contexts.get(('1815','BUY'))
    def test_flat_buy_is_reviewed_and_receipt_never_releases_or_replaces(self):
        self.order();report=self.run_cycle()
        self.assertEqual(self.s.ai_positions(),{})
        self.assertEqual(report['reports'][0]['status'],'CANCEL_REQUESTED_WAIT_FOR_BROKER')
        self.assertFalse(report['reports'][0]['replacement_sent']);self.assertIsNone(self.context())
        self.assertEqual(self.s.pending_reconciliation_symbols(),{'1815'})
        self.confirm();self.assertEqual(self.context()['remaining_quantity'],10)
    def test_partial_buy_only_allows_confirmed_remainder(self):
        self.order(filled=3);self.run_cycle();self.confirm(filled=3);meta=self.context()
        self.assertEqual(meta['remaining_quantity'],7)
        self.s.claim('NEW','R','1815','BUY')
        validate_replacement_before_send(self.s,'NEW','1815','BUY',7,meta,at=AT)
        with self.assertRaisesRegex(Exception,'EXCEEDS_CONFIRMED_REMAINDER'):
            validate_replacement_before_send(self.s,'NEW','1815','BUY',10,meta,at=AT)
    def test_partial_sell_does_not_repeat_original_quantity(self):
        self.order(side='SELL',filled=3);self.r.quote['bid']=99;self.run_cycle();self.confirm(filled=3)
        self.assertEqual(self.r.cycle.contexts[('1815','SELL')]['remaining_quantity'],7)
        self.assertEqual(self.s.get_ai_qty('1815'),7);self.r.provider.assert_not_called()
    def test_fill_racing_cancel_is_preserved(self):
        self.order()
        def racing(*args):
            with self.s._connect() as c:
                d=json.loads(c.execute('SELECT detail_json FROM execution_attempts WHERE decision_id=?',('D',)).fetchone()[0])
                d['filled_quantity']=10
                c.execute('UPDATE execution_attempts SET status=?,detail_json=? WHERE decision_id=?',('FILLED',json.dumps(d),'D'))
            return 'accepted',0
        self.r.session._skO.CancelOrderBySeqNo.side_effect=racing
        self.run_cycle();self.r.cycle.reconcile(AT)
        self.assertEqual(read_orders(self.s.path)[0]['filled_quantity'],10);self.assertIsNone(self.context())
    def test_fill_during_model_review_prevents_cancel(self):
        self.order();answer=self.r.answer
        def finish(request):
            with self.s._connect() as c:c.execute("UPDATE execution_attempts SET status='FILLED' WHERE decision_id='D'")
            return answer(request)
        self.r.provider.side_effect=finish;report=self.run_cycle()
        self.assertEqual(report['reports'][0]['status'],'ORDER_ALREADY_TERMINAL_CANCEL_NOT_SENT')
        self.r.session._skO.CancelOrderBySeqNo.assert_not_called()
    def test_restart_after_cancel_never_repeats_sdk(self):
        self.order();self.run_cycle()
        self.r.cycle=OrderCycle(self.r,self.root/'cycle',load_policy(self.root),clock=lambda:AT)
        self.run_cycle();self.r.session._skO.CancelOrderBySeqNo.assert_called_once()
    def test_wait_review_deadline_survives_restart(self):
        self.order()
        def wait(request):
            raw,_=self.r.answer(request);d=json.loads(raw);d['action']='WAIT';return json.dumps(d),{}
        self.r.provider.side_effect=wait;self.run_cycle()
        self.r.cycle=OrderCycle(self.r,self.root/'cycle',load_policy(self.root),clock=lambda:AT)
        self.run_cycle();self.r.provider.assert_called_once();self.r.session._skO.CancelOrderBySeqNo.assert_not_called()
    def test_unknown_send_is_not_cancelled_or_replaced(self):
        self.order(status='UNCONFIRMED');self.run_cycle()
        self.r.provider.assert_not_called();self.r.session._skO.CancelOrderBySeqNo.assert_not_called()
        self.assertEqual(self.r.cycle.last_summary[0]['state'],'UNCONFIRMED_ORDER_NO_REPLACEMENT')
    def test_broken_buy_thesis_cancels_without_new_buy(self):
        self.order();self.r.quote['low']=94;self.run_cycle();self.confirm()
        self.r.provider.assert_not_called();self.assertTrue(self.context()['blocked'])
    def test_new_buy_invalidated_early_does_not_wait_three_minutes(self):
        self.order();self.r.quote['bid']=94
        with self.s._connect() as c:
            d=json.loads(c.execute('SELECT detail_json FROM execution_attempts').fetchone()[0])
            d['submitted_at']=(AT-timedelta(seconds=10)).isoformat()
            c.execute('UPDATE execution_attempts SET detail_json=?',(json.dumps(d),))
        self.run_cycle();self.r.session._skO.CancelOrderBySeqNo.assert_called_once()
        self.r.provider.assert_not_called()
    def test_unverified_native_quote_blocks_review(self):
        self.order();self.r.quote['source_market_number']=0;self.run_cycle()
        self.r.provider.assert_not_called();self.r.session._skO.CancelOrderBySeqNo.assert_not_called()
    def test_unverified_second_quote_blocks_cancel(self):
        self.order();fetch=self.r.fetch_quotes;count=[0]
        def changed(*args):
            count[0]+=1;v=fetch(*args)
            if count[0]>1:v['1815']['source']='OTHER'
            return v
        self.r.fetch_quotes=changed;self.run_cycle();self.r.session._skO.CancelOrderBySeqNo.assert_not_called()
    def test_manual_order_never_managed(self):
        self.order()
        with self.s._connect() as c:
            d=json.loads(c.execute('SELECT detail_json FROM execution_attempts').fetchone()[0]);d['analysis_source']='MANUAL'
            c.execute('UPDATE execution_attempts SET detail_json=?',(json.dumps(d),))
        self.run_cycle();self.r.provider.assert_not_called();self.assertEqual(self.r.cycle.orders,[])
    def test_rejected_cancel_stays_reserved_and_is_not_repeated(self):
        self.order();self.r.session._skO.CancelOrderBySeqNo.return_value=('rejected',1002)
        self.run_cycle();self.run_cycle();self.r.session._skO.CancelOrderBySeqNo.assert_called_once()
        self.assertEqual(self.s.pending_reconciliation_symbols(),{'1815'});self.assertIsNone(self.context())
    def test_pending_child_and_chain_limit_block_further_replacement(self):
        self.order();self.run_cycle();self.confirm();meta=self.context()
        self.order('CHILD',management=meta);self.r.cycle.reconcile(AT);self.assertIsNone(self.context())
        with self.assertRaisesRegex(Exception,'WAIT_FOR_FINAL_BROKER_STATE'):
            validate_replacement_before_send(self.s,'NEW','1815','BUY',10,meta,at=AT)
    def test_chain_fill_totals_and_replacement_limit(self):
        self.order(filled=3);self.run_cycle();self.confirm(filled=3)
        for index in range(3):
            meta=self.context();did='CHILD'+str(index)
            self.order(did,qty=meta['remaining_quantity'],management=meta)
            self.r.cancel_order(did,replan=True);self.confirm(did)
        self.assertTrue(self.context()['blocked']);self.assertEqual(self.context()['reason'],'REPLACEMENT_CHAIN_LIMIT')

class ProfitAndSchedulingTests(unittest.TestCase):
    def test_stop_pending_profit_order_cancels_before_risk_replan(self):
        import test_profit_exit_position_manager as f
        from opportunity_flow.legacy_runtime import LegacyRuntime
        r=LegacyRuntime.__new__(LegacyRuntime);r.order_policy={'enabled':True};r.stopped=lambda:False
        r.provider=Mock();r.account=lambda:dict(available_cash_cents=1000000,capital_limit_twd=10000)
        r.config=SimpleNamespace(economic_minimum_commission_twd=1)
        c=f.holding();c.update(pending_execution=True,pending_exit=dict(decision_id='D',cancel_requested=False),
            exit_context=dict(triggers=['ORIGINAL_INVALIDATION_TOUCHED']),max_sell_qty=0)
        with patch('position_analyzer.validate'):
            result,response=r.review_exits([c])
        self.assertEqual(response['management_plans'][0]['action'],'CANCEL_EXIT_AND_REVIEW')
        self.assertEqual(response['cancellations'][0]['decision_id'],'D');r.provider.assert_not_called()
        self.assertEqual(result['decisions'][0]['decision'],'HOLD')
    def test_pending_buy_maintenance_runs_with_empty_holdings(self):
        import time
        from threading import Event
        from opportunity_flow.live import LiveCoordinator
        c=LiveCoordinator.__new__(LiveCoordinator)
        c.stop=Event();c.drain=Mock();c.offer=Mock();c.last_refresh=time.monotonic();c.last_maintenance=0;c.dataset={}
        c.runtime=SimpleNamespace(order_cycle=SimpleNamespace(pending_symbols=lambda:['1815']),
            order_policy=dict(check_seconds=30,position_check_seconds=60),store=SimpleNamespace(ai_positions=lambda:{}),can_trade_now=lambda:True)
        c.maintenance();c.offer.assert_called_once_with(dict(candidates=[]),{})
    def test_effective_profit_floor_r_target_and_observed_low_stop(self):
        import profit_exit
        import test_profit_exit_position_manager as f
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name);(root/'config').mkdir()
        (root/'config/order_management_live.json').write_text((CODE_ROOT/'config/order_management_live.json').read_text('utf8'),encoding='utf8')
        with patch.object(profit_exit,'ROOT',root):
            self.assertEqual(profit_exit.policy()['minimum_net_profit_twd'],10)
            c=f.holding();c['low']=125
            r=profit_exit.refresh(c,f.RULES,at=f.AT)
            self.assertIn('ORIGINAL_INVALIDATION_TOUCHED',r['triggers']);self.assertTrue(r['urgent_review'])
            self.assertGreater(r['profit_standard']['desired_net_profit_twd'],10)
            self.assertEqual(r['profit_standard']['desired_profit_risk_multiple'],1)
    def bridge_fixture(self):
        import test_flow_execution_bridge as f
        f.BridgeTests.setUp(self)
        self.runtime.positions={'1111':10};self.runtime.quote.update(bid=110,ask=110.5,last_price=110)
        original=self.runtime.review_exits
        def review(candidates):
            result,response=original(candidates)
            for p in response['management_plans']:p['exit_intent']='PROFIT'
            return result,response
        self.runtime.review_exits=review
    def test_actual_bridge_carries_profit_contract_to_final_quote(self):
        self.bridge_fixture();fetch=self.runtime.fetch_quotes;calls=[0]
        def quotes(*args):
            calls[0]+=1;rows=fetch(*args)
            if calls[0]>=3:
                for q in rows.values():q.update(bid=99,ask=99.5,last_price=99)
            return rows
        self.runtime.fetch_quotes=quotes
        report=self.bridge.step(dict(candidates=[]),self.ds,self.now)
        self.assertFalse(self.runtime.sent)
        self.assertTrue(any(b['reason']=='PROFIT_EXIT_FINAL_PRICE_BELOW_NET_FLOOR' for b in report['blocked']),report)
    def test_thin_s01_profit_returns_to_position_review_instead_of_repeating_block(self):
        self.bridge_fixture();self.runtime.order_policy={'enabled':True}
        self.runtime.quote.update(bid=101,ask=101.5,last_price=101)
        self.runtime.modular_strategy=SimpleNamespace(exit=Mock(return_value=dict(quantity=5,skill='S01',version='test')))
        seen=[]
        def hold(candidates):
            seen.extend(deepcopy(candidates))
            return dict(decisions=[]),dict(validation='VALID',management_plans=[dict(symbol='1111',action='HOLD',exit_intent='NONE')])
        self.runtime.review_exits=hold
        with patch('profit_exit.policy',return_value=dict(minimum_net_profit_twd=10)):
            report=self.bridge.step(dict(candidates=[]),self.ds,self.now)
        self.assertFalse(report['blocked'],report);self.assertFalse(self.runtime.sent)
        self.assertEqual(seen[0]['modular_profit_signal']['skill'],'S01')
        self.assertNotIn('modular_exit',seen[0])
    def test_actual_profitable_handoff_retains_contract_and_unique_identity(self):
        self.bridge_fixture();report=self.bridge.step(dict(candidates=[]),self.ds,self.now)
        self.assertFalse(report['blocked'],report);self.assertEqual(len(self.runtime.sent),1)
        row=self.runtime.sent[0]['recommendations'][0]
        self.assertEqual(row['flow_exit_contract']['intent'],'PROFIT')
        self.assertEqual(len(row['decision_id']),50)
        self.assertNotEqual(row['decision_id'],'flow-sell:'+digest(['order_revision','1111',5])[:40])

if __name__=='__main__':unittest.main()
