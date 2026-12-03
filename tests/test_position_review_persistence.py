"""A failed account refresh must not erase per-position failure evidence."""
import unittest
from unittest.mock import Mock
import test_flow_execution_bridge as fixtures


class PositionReviewPersistenceTests(unittest.TestCase):
    def test_account_failure_is_returned_with_position_diagnostic_and_no_order(self):
        case=fixtures.BridgeTests('test_sell_with_bid_only_quote_still_reaches_handoff')
        case.setUp();self.addCleanup(case.doCleanups)
        runtime=case.runtime;runtime.positions={'1111':10}
        runtime.refresh=Mock(side_effect=RuntimeError('BROKER_ACCOUNT_UNAVAILABLE'))
        runtime.review_exits=Mock();runtime.pretrade=Mock()
        report=case.bridge.step({'candidates':[]},case.ds,case.now)
        self.assertEqual(report['position_reviews']['1111']['status'],'ACCOUNT_BLOCKED')
        self.assertEqual(report['position_reviews']['1111']['reason'],'BROKER_ACCOUNT_UNAVAILABLE')
        self.assertTrue(any(b['reason']=='BROKER_ACCOUNT_UNAVAILABLE' for b in report['blocked']))
        runtime.review_exits.assert_not_called();runtime.pretrade.assert_not_called()
        self.assertFalse(runtime.sent)

    def test_later_account_timeout_keeps_prior_results_and_blocks_new_buy(self):
        case=fixtures.BridgeTests('test_approved_research_reaches_existing_interface_without_chasing')
        case.setUp();self.addCleanup(case.doCleanups)
        runtime=case.runtime
        def prior_review(dataset,at,reports,blocked,position_reviews):
            reports.append({'status':'ALREADY_RECORDED'})
            position_reviews['1111']={'status':'QUOTE_BLOCKED','reason':'QUOTE_STALE_OR_FUTURE'}
        case.bridge.review_positions=Mock(side_effect=prior_review)
        runtime.refresh=Mock(side_effect=TimeoutError('BROKER_ACCOUNT_TIMEOUT'))
        runtime.pretrade=Mock()
        report=case.bridge.step(case.result,case.ds,case.now)
        self.assertEqual(report['reports'],[{'status':'ALREADY_RECORDED'}])
        self.assertEqual(report['position_reviews']['1111']['status'],'QUOTE_BLOCKED')
        self.assertTrue(any(b['reason']=='BROKER_ACCOUNT_TIMEOUT' for b in report['blocked']))
        runtime.pretrade.assert_not_called();self.assertFalse(runtime.sent)


if __name__=='__main__':unittest.main()
