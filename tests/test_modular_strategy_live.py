"""Exercise the numeric pilot with the real FLOW review and broker handoff contracts."""
from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import Mock, patch
import unittest

from opportunity_flow.execution_bridge import validate_buy
from opportunity_flow.modular_strategy import CONFIG, LiveStrategy, entry_budget
from opportunity_flow.pipeline import run_cycle
from opportunity_flow.legacy_runtime import LegacyRuntime
import test_flow_execution_bridge as bridge_fixtures
from test_opportunity_flow import FakeRunner


class ModularLiveTests(unittest.TestCase):
    def setUp(self):
        case = bridge_fixtures.BridgeTests('test_approved_research_reaches_existing_interface_without_chasing')
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.case = case
        cfg = json.loads(CONFIG.read_text(encoding='utf-8'))
        cfg['watchlist'] = ['1111']
        config = case.root/'modular.json'
        config.write_text(json.dumps(cfg),encoding='utf-8')
        self.strategy = LiveStrategy(config)
        for row in case.ds['grouped']['1111']:
            row['retrieved_at']=row['date']+'T18:00:00+08:00'
        self.fixture_quote = dict(case.quote,high=case.quote['last_price'],low=case.quote['last_price']-.01,
                                  received_at=case.at,evidence_id='CAPITAL:fixture',previous_close=100,limit_up=110)

    def prepared_entry(self):
        case = self.case
        # The daily evaluator is separately covered by numeric fixtures. Inject
        # one exact trigger here to exercise route creation through handoff.
        q = self.fixture_quote
        with patch.object(self.strategy.engine.modules['S05'],'evaluate',
                          return_value=dict(action='BUY',status='OK',facts={'ma5':'101','ma10':'100'})):
            evidence = self.strategy.entry('1111',case.ds,q,case.now,0)
        self.assertEqual(evidence['action'],'BUY',evidence)
        case.context['modular_strategy'] = case.runtime.context['modular_strategy'] = evidence
        case.runtime.quote = deepcopy(q)
        case.p['minimum_net_profit_twd'] = 0
        case.runtime.p = deepcopy(case.p)
        return run_cycle(case.ds,case.at,case.p,case.root/'modular-research',
            quotes={('TWSE','1111'):q},events=case.runtime.disclosures,use_llm=True,
            runner=FakeRunner(),account_context={'1111':case.context})

    def test_entry_preserves_cap_both_approvals_and_original_executor(self):
        case = self.case
        result = self.prepared_entry()
        candidate = next(c for c in result['candidates'] if c['symbol']=='1111')
        self.assertEqual(candidate['state'],'RESEARCH_READY',candidate['reasons'])
        outcome = case.bridge.step(result,case.ds,case.now)
        self.assertFalse(outcome['blocked'],outcome)
        payload = case.runtime.sent[0]
        from execution.advice_adapter import build_advice_intents
        self.assertEqual(build_advice_intents(payload)[0].side.value,'BUY')
        order = payload['recommendations'][0]
        self.assertEqual(order['modular_strategy']['selected_skill'],'S05')
        self.assertLessEqual(order['suggested_price']*order['suggested_qty'],
                             entry_budget(case.p,order['modular_strategy']))

    def test_signal_revoked_during_pretrade_blocks_original_handoff(self):
        case = self.case
        result = self.prepared_entry()
        pretrade = case.runtime.pretrade
        def review(decisions,candidates):
            case.runtime.context['modular_strategy'] = dict(case.runtime.context['modular_strategy'],action='BLOCK_ENTRY')
            return pretrade(decisions,candidates)
        case.runtime.pretrade=review
        blocked=case.bridge.step(result,case.ds,case.now)['blocked']
        self.assertEqual(blocked[0]['reason'],'MODULAR_ENTRY_CHANGED_OR_BLOCKED')
        self.assertEqual(case.runtime.sent,[])

    def test_outside_watchlist_or_stale_quote_cannot_enter(self):
        self.assertEqual(self.strategy.entry('2330',{},None,self.case.now,0)['reason'],'OUTSIDE_MODULAR_WATCHLIST')
        quote = dict(self.fixture_quote,quote_timestamp=(self.case.now-timedelta(seconds=61)).isoformat())
        self.assertEqual(self.strategy.entry('1111',self.case.ds,quote,self.case.now,0)['reason'],'QUOTE_STALE_OR_FUTURE')

    def test_s01_accepts_actual_limit_and_verified_sellable_quantity(self):
        quote=dict(self.fixture_quote,last_price=108,high=109,bid=107.9,ask=None,
                   paper_position={'qty':10},max_sell_qty=7)
        self.assertEqual(self.strategy.exit(quote,self.case.now)['quantity'],7)
        self.assertIsNone(self.strategy.exit(dict(quote,limit_up=None),self.case.now))
        self.assertIsNone(self.strategy.exit(dict(quote,pending_execution=True),self.case.now))
        self.assertIsNone(self.strategy.exit(dict(quote,last_price=110,high=110),self.case.now))

    def test_s01_is_rechecked_after_original_pretrade_and_stops_on_price_change(self):
        case=self.case
        runtime=case.runtime
        runtime.modular_strategy=self.strategy
        runtime.positions={'1111':5}
        runtime.quote=dict(self.fixture_quote,last_price=108,high=109,bid=107.9,ask=108)
        original=runtime.pretrade
        def change_price(decisions,candidates):
            self.assertEqual(candidates[0]['modular_exit']['skill'],'S01')
            runtime.quote.update(last_price=106,bid=105.9,ask=106)
            return original(decisions,candidates)
        runtime.pretrade=change_price
        report=case.bridge.step(dict(candidates=[]),case.ds,case.now)
        self.assertEqual(report['blocked'][0]['reason'],'MODULAR_EXIT_NO_LONGER_CONFIRMED')
        self.assertEqual(runtime.sent,[])

    def test_executor_requires_modular_metadata_for_buy(self):
        runtime=LegacyRuntime.__new__(LegacyRuntime)
        runtime.stopped=lambda:False
        runtime.read_only=False
        runtime.modular_strategy=self.strategy
        runtime.broker=Mock()
        from opportunity_flow.skill_profile import load_profile
        payload=dict(trading_skill=load_profile().metadata,recommendations=[dict(decision='BUY',symbol='1111')])
        with self.assertRaisesRegex(ValueError,'MODULAR_BUY_HANDOFF_REQUIRED'):
            runtime.execute(payload,self.case.root/'advice.json')
        runtime.broker.execute_if_active.assert_not_called()
