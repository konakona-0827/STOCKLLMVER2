"""A falling market must not leave an immediate risk exit unreviewable."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from execution.execution_store import ExecutionStore
from execution.exit_cancel import pending_exit,request_cancel,reprice_review_needed,owned_exit_plan


AT=datetime(2026,12,7,10,tzinfo=timezone(timedelta(hours=8)))


class Clock(datetime):
    @classmethod
    def now(cls,tz=None):return AT


class PendingRiskExitTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        (self.root/'config').mkdir();(self.root/'config/execution_live.json').write_text('{"enabled":true}',encoding='utf8')
        self.store=ExecutionStore(self.root/'data/execution/live_execution.sqlite3');self.store.bootstrap_ai_qty('3707',12)
        self.detail=dict(analysis_source='TW_OPPORTUNITY_FLOW',broker_order_sent=True,time_in_force='ROD',
            market_session='INTRADAY_ODD_LOT',submitted_at=(AT-timedelta(minutes=10)).isoformat(),
            quantity=12,filled_quantity=0,limit_price='49.1',seq13='1234567890123',send_return_code=0)
        self.session=SimpleNamespace(ensure_ready=Mock(return_value=SimpleNamespace(ready=True)),
            user='TEST',account='TEST',_skO=SimpleNamespace(CancelOrderBySeqNo=Mock(return_value=('OK',0))))

    def order(self):
        self.store.claim('D','R','3707','SELL');self.store.mark_send_pending('D',self.detail)
        self.store.mark_submitted('D',self.detail);self.store.finish('D','ACKNOWLEDGED',self.detail)

    def test_own_immediate_flow_sell_is_discoverable_and_cancel_waits_for_reconciliation(self):
        self.order();self.assertEqual(pending_exit(self.store,'3707')['order_kind'],'FLOW_EXIT')
        with patch('execution.exit_cancel.datetime',Clock):result=request_cancel(self.root,self.session,'D')
        self.assertEqual(result['status'],'CANCEL_REQUESTED_WAIT_FOR_BROKER')
        self.assertEqual(self.store.get_ai_qty('3707'),12)
        self.assertEqual(self.store.pending_reconciliation_symbols(),{'3707'})
        self.assertFalse(result['replacement_sent']);self.assertFalse(result['shares_released'])

    def test_fresh_lower_bid_requests_cancel_review_but_trial_or_expired_quotes_do_not(self):
        self.order();p=pending_exit(self.store,'3707')
        q=dict(source='CAPITAL_SKCOM',source_market_number=5,exchange='TWSE',quote_timestamp=AT.isoformat(),
               quote_status='LIVE',is_trial=False,bid=48)
        self.assertTrue(reprice_review_needed(p,q,AT))
        self.assertFalse(reprice_review_needed(p,dict(q,is_trial=True),AT))
        self.assertFalse(reprice_review_needed(p,dict(q,quote_timestamp=(AT-timedelta(minutes=2)).isoformat()),AT))
        self.assertFalse(reprice_review_needed(dict(p,order_kind='PREPARED_PROFIT_EXIT'),q,AT))

    def test_foreign_or_unsent_orders_are_not_cancelable(self):
        self.assertIsNone(owned_exit_plan(dict(self.detail,analysis_source='MANUAL')))
        self.assertIsNone(owned_exit_plan(dict(self.detail,broker_order_sent=False)))

    def test_cancel_claim_prevents_duplicate_calls(self):
        self.order()
        with patch('execution.exit_cancel.datetime',Clock):
            request_cancel(self.root,self.session,'D');again=request_cancel(self.root,self.session,'D')
        self.assertEqual(again['status'],'CANCEL_ALREADY_REQUESTED_WAIT_FOR_BROKER')
        self.session._skO.CancelOrderBySeqNo.assert_called_once()


if __name__=='__main__':unittest.main()
