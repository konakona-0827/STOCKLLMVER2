"""Exercise the same final validation used before the live executor handoff."""
from copy import deepcopy
from datetime import datetime,timezone,timedelta
import unittest

from opportunity_flow.execution_bridge import validate_sell
from opportunity_flow.exit_contract import freeze


AT=datetime(2026,12,7,9,45,tzinfo=timezone(timedelta(hours=8)))


def candidate(bid,cost,qty):
    return dict(symbol='3481',exchange='TWSE',source='CAPITAL_SKCOM',source_market_number=5,
        asset_type='STOCK',quote_status='LIVE',is_trial=False,quote_basis='capital_intraday_odd_lot',
        quote_timestamp=AT.isoformat(),bid=bid,ask=bid+.05,last_price=bid,
        paper_position=dict(qty=qty),max_sell_qty=qty,pending_execution=False,
        ai_cost_basis=dict(available=True,average_unit_cost_twd=str(cost)),
        buy_plans=dict(lots=[dict(quantity=qty,original_quantity=qty)]),
        exit_context=dict(triggers=[],economics=dict(estimated_realized_pnl_twd=2.6)))


class FinalQuoteContractTests(unittest.TestCase):
    def test_final_repriced_loss_is_blocked_by_actual_bridge(self):
        previous=candidate(36.65,36.25,19);freeze(previous,dict(action='SELL',exit_intent='PROFIT'))
        current=candidate(36.35,36.25,19)
        with self.assertRaisesRegex(ValueError,'PROFIT_EXIT_FINAL_PRICE_BELOW_NET_FLOOR'):
            validate_sell(current,previous,dict(suggested_qty=19,suggested_price=36.35),
                          dict(quote_max_age_seconds=120,minimum_commission_twd=1),AT)

    def test_profitable_price_and_legitimate_loss_exit_still_reach_existing_checks(self):
        for bid,cost,qty,intent in [(281.5,279.5,3,'PROFIT'),(90,102.5,3,'RISK')]:
            previous=candidate(bid,cost,qty);freeze(previous,dict(action='SELL',exit_intent=intent))
            validate_sell(deepcopy(previous),previous,dict(suggested_qty=qty,suggested_price=bid),
                          dict(quote_max_age_seconds=120,minimum_commission_twd=1),AT)


if __name__=='__main__':unittest.main()
