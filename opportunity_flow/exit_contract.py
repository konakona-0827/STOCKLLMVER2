"""Keep profit exits profitable after quote refresh, independently of trigger tags."""
from copy import deepcopy


def freeze(candidate, management_plan, *, minimum_net_profit_twd=1):
    action=management_plan['action']
    intent=management_plan.get('exit_intent')
    if intent is None:
        # Compatibility for stored pre-upgrade management plans. A profitable
        # proposal must not silently become a loss merely because tags are empty.
        net=((candidate.get('exit_context') or {}).get('economics') or {}).get('estimated_realized_pnl_twd')
        intent=('PROFIT' if action=='TAKE_PROFIT_ORDER' or action=='SELL' and net is not None and net>0
                else 'RISK' if action=='SELL' else 'NONE')
    if intent not in ('NONE','PROFIT','RISK'):
        raise ValueError('INVALID_EXIT_INTENT')
    if action=='TAKE_PROFIT_ORDER' and intent!='PROFIT':raise ValueError('RESTING_EXIT_MUST_BE_PROFIT')
    if action=='SELL' and intent=='NONE':raise ValueError('SELL_EXIT_INTENT_REQUIRED')
    if action not in ('SELL','TAKE_PROFIT_ORDER') and intent!='NONE':raise ValueError('NON_SELL_EXIT_INTENT')
    contract=dict(version='exit-intent-v1',intent=intent,action=action,
                  minimum_net_profit_twd=minimum_net_profit_twd)
    candidate['flow_exit_contract']=contract
    return contract


def validate(previous,current,decision,*,minimum_commission_twd=1):
    contract=previous.get('flow_exit_contract')
    if not contract or contract['intent']!='PROFIT':return
    from trade_economics import estimate_sell
    priced=deepcopy(current)
    if contract['action']=='TAKE_PROFIT_ORDER':
        draft=(previous.get('exit_context') or {}).get('resting_order')
        if not draft or draft['limit_price']!=decision['suggested_price']:
            raise ValueError('PROFIT_EXIT_DRAFT_CHANGED')
        priced['bid']=decision['suggested_price']
    estimate=estimate_sell(priced,decision['suggested_qty'],
                           minimum_commission_twd=minimum_commission_twd)
    pnl=estimate.get('estimated_realized_pnl_twd')
    if pnl is None or pnl<contract['minimum_net_profit_twd']:
        raise ValueError('PROFIT_EXIT_FINAL_PRICE_BELOW_NET_FLOOR')
