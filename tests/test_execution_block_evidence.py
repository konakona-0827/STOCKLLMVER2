"""Keep enough evidence to distinguish changed conditions from execution gaps."""
import json
from contextlib import closing
import sqlite3
import tempfile
from pathlib import Path
import unittest

from opportunity_flow.execution_audit import outcome
from opportunity_flow.modular_strategy import EntryChangedError,require_matching_entry


class BlockEvidenceTests(unittest.TestCase):
    def test_changed_entry_keeps_reason_and_fields_without_account_data(self):
        frozen=dict(version='v1',action='BUY',selected_skill='S05',position_ratio=.1,
                    latest_completed_bar='2026-12-01')
        current={**frozen,'action':'WAIT','reason':'QUOTE_STALE_OR_FUTURE',
                 'account_id':'private','raw_reply':{'secret':'private'}}
        with self.assertRaises(EntryChangedError) as caught:
            require_matching_entry(frozen,current)
        error=caught.exception
        self.assertEqual(str(error),'MODULAR_ENTRY_CHANGED_OR_BLOCKED')
        self.assertEqual(error.evidence['changed_fields'],['action'])
        self.assertEqual(error.evidence['current']['reason'],'QUOTE_STALE_OR_FUTURE')
        self.assertNotIn('private',json.dumps(error.evidence))
        self.assertFalse(error.evidence['current_entry_allowed'])
        require_matching_entry(frozen,dict(frozen))

    def test_missing_entry_still_blocks_and_is_explained(self):
        for frozen,current in [(None,{'action':'BUY'}),({'action':'BUY'},None)]:
            with self.assertRaises(EntryChangedError) as caught:
                require_matching_entry(frozen,current)
            self.assertEqual(caught.exception.evidence['frozen'],frozen or {})
            self.assertEqual(caught.exception.evidence['current'],current or {})
        require_matching_entry(None,None)

    def test_packet_outcome_persists_failed_recalculation_and_modular_detail(self):
        candidate=dict(symbol='2330',state='RESEARCH_READY',selected_route_id='route',
                       review=dict(packet=dict(packet_id='a'*64)))
        economics=dict(failed_checks=['total_risk'],fresh=dict(modeled_loss_twd=50.53),
                       researched=dict(modeled_loss_twd=49.531))
        modular=dict(changed_fields=['action'],current=dict(action='WAIT',reason='QUOTE_STALE_OR_FUTURE'))
        blocks=[dict(symbol='2330',reason='FRESH_TRADE_ECONOMICS_FAILED',
                     validation_phase='AFTER_PRETRADE',economics_evidence=economics,account_id='private'),
                dict(symbol='2330',reason='MODULAR_ENTRY_CHANGED_OR_BLOCKED',
                     validation_phase='BEFORE_PRETRADE',modular_evidence=modular)]
        with tempfile.TemporaryDirectory() as tmp:
            outcome(tmp,[candidate],dict(reports=[],blocked=blocks))
            with closing(sqlite3.connect(Path(tmp)/'flow.sqlite3')) as db:
                rows={reason:json.loads(data) for reason,data in db.execute(
                    "SELECT reason,data FROM execution_paths WHERE stage='BLOCKED'")}
        self.assertEqual(rows['FRESH_TRADE_ECONOMICS_FAILED']['economics_evidence'],economics)
        self.assertEqual(rows['FRESH_TRADE_ECONOMICS_FAILED']['validation_phase'],'AFTER_PRETRADE')
        self.assertEqual(rows['MODULAR_ENTRY_CHANGED_OR_BLOCKED']['modular_evidence'],modular)
        self.assertNotIn('private',json.dumps(rows))


if __name__=='__main__':unittest.main()
