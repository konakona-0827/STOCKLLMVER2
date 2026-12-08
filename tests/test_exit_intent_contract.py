"""Regress Dec 4 profit-to-loss repricing and keep legitimate risk exits."""
from copy import deepcopy
import unittest

from opportunity_flow.exit_contract import freeze,validate


def holding(price=36.65,cost=36.25,qty=19):
    return dict(symbol='3481',asset_type='STOCK',bid=price,paper_position=dict(qty=qty),
        ai_cost_basis=dict(available=True,average_unit_cost_twd=str(cost)),
        buy_plans=dict(lots=[dict(quantity=qty,original_quantity=qty)]),
        exit_context=dict(triggers=[],economics=dict(estimated_realized_pnl_twd=2.6)))


class ExitIntentContractTests(unittest.TestCase):
    def test_dec4_profit_becoming_loss_is_blocked_even_without_trigger_tags(self):
        old=holding();freeze(old,dict(action='SELL',exit_intent='PROFIT'))
        fresh=deepcopy(old);fresh['bid']=36.35
        with self.assertRaisesRegex(ValueError,'PROFIT_EXIT_FINAL_PRICE_BELOW_NET_FLOOR'):
            validate(old,fresh,dict(suggested_qty=19,suggested_price=36.35))

    def test_legacy_profitable_plan_also_gets_protection(self):
        old=holding();self.assertEqual(freeze(old,dict(action='SELL'))['intent'],'PROFIT')
        fresh=deepcopy(old);fresh['bid']=36.3
        with self.assertRaises(ValueError):validate(old,fresh,dict(suggested_qty=19))

    def test_dec7_one_dollar_profit_is_legal_at_the_explicit_floor(self):
        old=holding(282,279.5,3);freeze(old,dict(action='SELL',exit_intent='PROFIT'))
        fresh=deepcopy(old);fresh['bid']=281.5
        validate(old,fresh,dict(suggested_qty=3,suggested_price=281.5))

    def test_risk_exit_is_not_blocked_because_it_loses_money(self):
        old=holding(91.1,102.5,3);freeze(old,dict(action='SELL',exit_intent='RISK'))
        fresh=deepcopy(old);fresh['bid']=90
        validate(old,fresh,dict(suggested_qty=3,suggested_price=90))

    def test_cached_explicit_profit_intent_does_not_turn_into_risk_at_a_lower_price(self):
        cached_plan=dict(action='SELL',exit_intent='PROFIT')
        current=holding(36.35);current['exit_context']['economics']['estimated_realized_pnl_twd']=-3.1
        freeze(current,cached_plan)
        with self.assertRaises(ValueError):
            validate(current,deepcopy(current),dict(suggested_qty=19))

    def test_resting_take_profit_uses_the_approved_limit_not_current_losing_bid(self):
        old=holding(34);old['exit_context']['resting_order']=dict(limit_price=40)
        freeze(old,dict(action='TAKE_PROFIT_ORDER',exit_intent='PROFIT'))
        validate(old,deepcopy(old),dict(suggested_qty=19,suggested_price=40))
        with self.assertRaisesRegex(ValueError,'PROFIT_EXIT_DRAFT_CHANGED'):
            validate(old,deepcopy(old),dict(suggested_qty=19,suggested_price=39.9))

    def test_holding_and_take_profit_cannot_claim_inconsistent_intent(self):
        for plan in [dict(action='HOLD',exit_intent='RISK'),
                     dict(action='TAKE_PROFIT_ORDER',exit_intent='RISK'),
                     dict(action='SELL',exit_intent='NONE')]:
            with self.assertRaises(ValueError):freeze(holding(),plan)


if __name__=='__main__':unittest.main()
