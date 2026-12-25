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
        # These tests exercise the S05 route contract itself, independent of whether
        # the live config currently enables S05 (paused since 2026-12-25).
        cfg['skills']['S05'] = {'enabled': True}
        config = case.root/'modular.json'
        config.write_text(json.dumps(cfg),encoding='utf-8')
        self.strategy = LiveStrategy(config)
        for row in case.ds['grouped']['1111']:
            row['retrieved_at']=row['date']+'T18:00:00+08:00'
        self.fixture_quote = dict(case.quote,high=case.quote['last_price'],low=case.quote['last_price']-.01,
                                  received_at=case.at,evidence_id='CAPITAL:fixture',previous_close=100,limit_up=110)

    def test_live_config_pauses_s05_new_entries(self):
        cfg = json.loads(CONFIG.read_text(encoding='utf-8'))
        self.assertFalse(cfg['skills']['S05']['enabled'])
        live = LiveStrategy(CONFIG)
        self.assertTrue(all(not p['S05']['enabled'] for p in live.enabled.values()))
        self.assertTrue(all(p['S01']['enabled'] for p in live.enabled.values()))  # S01 exits stay on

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

    def test_dynamic_discovery_finds_new_cross_without_live_quote_and_caches_dataset(self):
        dataset=deepcopy(self.case.ds)
        bars=deepcopy(dataset['grouped']['1111'])
        for bar in bars:
            bar.update(symbol='4444',open=100,high=101,low=99,close=100)
        bars[-1].update(close=110,high=111)
        dataset['grouped']['4444']=bars
        dataset['grouped']['0062']=deepcopy(bars)  # ETFs are outside this stock strategy.
        self.strategy.refresh_candidates(dataset,self.case.now)
        self.assertIn('4444',self.strategy.watchlist)
        self.assertNotIn('0062',self.strategy.watchlist)
        self.assertIn('4444',self.strategy.discovery['signal_symbols'])
        # Discovery is a daily shortlist, never substitute execution evidence.
        self.assertEqual(self.strategy.entry('4444',dataset,None,self.case.now,0)['action'],'BLOCK_ENTRY')
        with patch.object(self.strategy,'daily_features',side_effect=AssertionError('unnecessary full scan')):
            self.strategy.refresh_candidates(dataset,self.case.now)
        # A revised dataset is scanned again and no stale trigger is retained.
        revised=deepcopy(dataset)
        revised['grouped']['4444'][-1].update(close=100,high=101)
        self.strategy.refresh_candidates(revised,self.case.now)
        self.assertNotIn('4444',self.strategy.watchlist)

    def test_dynamic_discovery_excludes_gapped_history_and_ignores_future_bars(self):
        dataset=deepcopy(self.case.ds)
        bars=deepcopy(dataset['grouped']['1111'])
        for bar in bars:
            bar.update(symbol='4444',open=100,high=101,low=99,close=100)
        bars[-1].update(close=110,high=111)
        dataset['grouped']['4444']=bars
        self.strategy.refresh_candidates(dataset,self.case.now)
        self.assertIn('4444',self.strategy.watchlist)
        revised=deepcopy(dataset)
        revised['grouped']['4444'].append(dict(bars[-1],date=self.case.now.date().isoformat(),close=1,high=1000))
        self.strategy.refresh_candidates(revised,self.case.now)
        self.assertIn('4444',self.strategy.watchlist)
        revised=deepcopy(dataset)
        revised['grouped']['4444'].pop(-3)
        self.strategy.refresh_candidates(revised,self.case.now)
        self.assertNotIn('4444',self.strategy.watchlist)
        self.assertGreater(self.strategy.discovery['history_errors'].get('STALE_OR_GAPPED_HISTORY',0),0)

    def test_dynamic_discovery_applies_liquidity_floor_before_quote_rotation(self):
        from opportunity_flow.engine import build
        dataset=deepcopy(self.case.ds)
        bars=deepcopy(dataset['grouped']['1111'])
        for bar in bars:
            bar.update(symbol='4444',open=100,high=101,low=99,close=100)
        bars[-1].update(close=110,high=111)
        thin=deepcopy(bars)
        for bar in thin:
            bar.update(symbol='5555',volume=1000,turnover_twd=100000)
        dataset['grouped']['4444']=bars
        dataset['grouped']['5555']=thin
        p=deepcopy(self.case.p)
        self.strategy.refresh_candidates(dataset,self.case.now,p)
        discovery=self.strategy.discovery
        # Both raise the same daily signal; only the liquid one may use a quote slot.
        self.assertIn('5555',discovery['signal_symbols'])
        self.assertIn('4444',self.strategy.watchlist)
        self.assertNotIn('5555',self.strategy.watchlist)
        self.assertEqual(discovery['liquidity_screened']['5555'],'LIQUIDITY_UNKNOWN_OR_BELOW_FLOOR')
        self.assertEqual(discovery['liquidity_floor']['minimum_average_turnover_twd'],p['minimum_average_turnover_twd'])
        # The early filter is exactly the later build gate, not a stricter or looser copy.
        self.assertEqual(build('5555',dataset,self.case.now,p)['state'],'SCREENED_OUT')
        self.assertNotEqual(build('4444',dataset,self.case.now,p)['state'],'SCREENED_OUT')

    def test_screened_seed_leaves_rotation_but_keeps_exit_profile(self):
        dataset=deepcopy(self.case.ds)
        for bar in dataset['grouped']['1111']:
            bar.update(volume=1000,turnover_twd=100000)
        self.strategy.refresh_candidates(dataset,self.case.now,deepcopy(self.case.p))
        self.assertNotIn('1111',self.strategy.watchlist)
        self.assertIn('1111',self.strategy.discovery['liquidity_screened'])
        # Held seed positions still need S01 exits even when not quoted for entry.
        self.assertIn('1111',self.strategy.enabled)

    def test_rotation_visits_candidates_beyond_first_batch(self):
        from opportunity_flow.live import quote_rotation
        rows=[dict(symbol=str(4000+i),state='MODULAR_STRATEGY_WAIT') for i in range(27)]
        cursor=priority=0;seen=set()
        for _ in range(3):
            names,priority,cursor=quote_rotation(rows,priority,cursor,10)
            self.assertLessEqual(len(names),10)
            seen.update(names)
        self.assertEqual(seen,{r['symbol'] for r in rows})

    def test_quote_failure_is_not_classified_as_market_watch(self):
        from opportunity_flow.decision_quality import summarize
        row=dict(symbol='4444',state='MODULAR_STRATEGY_WAIT',
                 modular_strategy=dict(reason='QUOTE_STALE_OR_FUTURE'))
        self.assertEqual(summarize([row],[])['data_blocked'],1)
        row['modular_strategy']['reason']='MODULAR_HOLD'
        self.assertEqual(summarize([row],[])['data_blocked'],0)

    def test_restarted_coordinator_resumes_quote_rotation_instead_of_starting_over(self):
        from types import SimpleNamespace
        from opportunity_flow.live import LiveCoordinator
        from opportunity_flow.common import read
        runtime=self.case.runtime
        runtime.modular_strategy=SimpleNamespace(version='test-v1',watchlist=[str(4000+i) for i in range(27)],
            selection={'quote_batch_size':10},status={},refresh_candidates=Mock())
        state=self.case.root/'rotation'
        batches=[]
        with patch('opportunity_flow.company_events.current_events',return_value={}),\
             patch('opportunity_flow.company_events.for_symbols',return_value={}):
            for _ in range(3):
                coordinator=LiveCoordinator('unused',state,self.case.p,runtime=runtime)
                try:
                    coordinator.pulse(self.case.ds)
                    batches.append(set(read(state/'candidate_rotation.json')['selected']))
                finally:coordinator.close()
        self.assertEqual(len(batches[0]),10)
        self.assertFalse(batches[0]&batches[1])
        self.assertEqual(set.union(*batches),set(runtime.modular_strategy.watchlist))
        self.assertEqual(runtime.sent,[])
        # Discovery receives the live policy so its liquidity floor matches engine.build.
        args=runtime.modular_strategy.refresh_candidates.call_args.args
        self.assertEqual(args[2]['minimum_average_turnover_twd'],self.case.p['minimum_average_turnover_twd'])
