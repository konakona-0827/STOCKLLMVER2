"""Explicit S05 plan revision; original research, fees, capital and risk remain."""
from pathlib import Path

from .common import digest,read


V2 = 'rolling-plan-20261218-v2'


def revised(config):
    # One predeclared hypothesis. Never switch live accounts implicitly.
    c = dict(config, version=V2, stop_fraction=.03, target_fraction=.08,
             evidence_scope='S05_FORWARD_VALIDATION')
    c.pop('sha256', None)
    return dict(c, sha256=digest(c))


def load(account_root):
    path=Path(account_root)/'config/rolling_plan_live.json'
    if not path.exists():return None
    c=read(path)
    if c.get('enabled') is not True:return None
    if (c.get('version')!='rolling-plan-20261207-v1' or c.get('applies_skills')!=['S05']
            or not 0<c['stop_fraction']<=.04 or not c['stop_fraction']<c['target_fraction']<=.08
            or not 0<c['maximum_entry_extension']<=.04 or not -.03<=c['minimum_entry_extension']<=0
            or not 0<c['maximum_return_5d']<=.25 or c.get('require_prior_low') is not True):
        raise ValueError('INVALID_ROLLING_PLAN_LIVE_CONFIG')
    return {**c,'sha256':digest(c)}


def applies(config,modular):
    return bool(config and modular and modular.get('selected_skill') in config['applies_skills'])


def guard(config,bars,quote):
    if not quote:return ['ROLLING_FRESH_ODDLOT_QUOTE_REQUIRED']
    prior=bars[-1];entry=quote['ask'];ret5=prior['close']/bars[-6]['close']-1
    extension=entry/prior['close']-1;reasons=[]
    if ret5>config['maximum_return_5d']:reasons.append('ROLLING_FIVE_DAY_OVEREXTENSION')
    if not config['minimum_entry_extension']<=extension<=config['maximum_entry_extension']:
        reasons.append('ROLLING_ENTRY_EXTENSION_OUTSIDE_BAND')
    if entry<prior['low']:reasons.append('ROLLING_BELOW_PRIOR_COMPLETED_LOW')
    return reasons


def routes(config,bars,features,quote,policy,account):
    from .engine import economics,levels
    from research.rolling_trade.policy import legal_price
    entry=quote['ask'];stop=legal_price(entry*(1-config['stop_fraction']))
    target=legal_price(entry*(1+config['target_fraction']))
    reasons=guard(config,bars,quote)
    if entry-stop<max(policy['minimum_stop_atr']*features['atr14'],2*(quote['ask']-quote['bid'])):
        reasons.append('ROLLING_STOP_TOO_TIGHT_FOR_ATR_OR_SPREAD')
    if quote['bid']<=stop or quote.get('low') is not None and quote['low']<=stop:
        reasons.append('ROLLING_STOP_ALREADY_BREACHED_THIS_SESSION')
    funding=min(float(account.get('available_cash_twd',0)),policy['capital_twd']*policy['allocation_fraction'])
    replacement=account.get('order_replan') or {}
    held=int(account.get('held_qty',0))
    existing_risk=(float(account.get('risk_by_stop',{}).get(str(float(stop))))
                   if held and str(float(stop)) in account.get('risk_by_stop',{}) else 0 if not held else None)
    if existing_risk is None:reasons.append('EXISTING_POSITION_RISK_UNKNOWN')
    maximum=min(999,int(funding/entry),int(replacement.get('remaining_quantity',999)))
    qty=None;e=None
    for n in range(maximum,0,-1):
        candidate=economics(entry,stop,target,n,quote['ask']-quote['bid'],policy)
        reserve=max(float(account.get('minimum_fee_reserve_twd',0)),entry*n*float(account.get('buy_cash_buffer_rate',0)))
        if (max(candidate['invested_twd'],entry*n+reserve)<=funding
                and existing_risk is not None and candidate['modeled_loss_twd']+existing_risk<=policy['capital_twd']*policy['maximum_position_risk_fraction']):
            qty=n;e=candidate;break
    if e is None:
        qty=1;e=economics(entry,stop,target,qty,quote['ask']-quote['bid'],policy)
        reasons.append('CAPITAL_OR_RISK_CAP')
    if e['net_profit_twd']<policy['minimum_net_profit_twd']:reasons.append('NET_PROFIT_BELOW_FLOOR')
    if e['net_return']<policy['minimum_net_return']:reasons.append('NET_RETURN_BELOW_FLOOR')
    if e['reward_risk'] is None or e['reward_risk']<policy['minimum_reward_risk']:reasons.append('REWARD_RISK_BELOW_FLOOR')
    overhead=[r['price'] for r in levels(bars)[1] if entry<r['price']<target]
    v2 = config['version'] == V2
    route=dict(entry=entry,kind='ROLLING_S05_FIXED_REVIEWED_LIMIT',eligible=not reasons,
        stop=dict(price=stop,date=bars[-1]['date'],known_on=bars[-1]['date'],kind='MODELED_THREE_PERCENT_RISK_LIMIT' if v2 else 'MODELED_FOUR_PERCENT_RISK_LIMIT'),
        target=dict(price=target,date=bars[-1]['date'],known_on=bars[-1]['date'],kind='MODELED_EIGHT_PERCENT_NOT_OBSERVED_RESISTANCE'),
        economics=e,blockers=sorted(set(reasons)),existing_modeled_risk_twd=existing_risk,
        allocation_remaining_twd=funding,target_required_return=target/entry-1,
        target_distance_atr=(target-entry)/features['atr14'],waiting_for='RESEARCH_AND_EXECUTION_DATA',
        plan_revision=config['version'],plan_config_sha256=config['sha256'],
        intervening_observed_resistances=overhead,
        requires_resistance_and_horizon_review=True,
        limitation='MODELED_3PCT_STOP_8PCT_TARGET; REQUIRES_FORWARD_VALIDATION' if v2 else 'MODELED_4PCT_STOP_8PCT_TARGET; NOT_BACKTEST_PROOF_OF_ODDLOT_FILL_OR_PROFIT')
    route['route_id']=digest(route)[:16]
    return [route]


def shadow(config, bars, features, quote, policy, account):
    # No packet, route ID or executable order. Use the same gates and prices.
    candidate = revised(config)
    r = routes(candidate, bars, features, quote, policy, account)[0]
    return dict(version=V2, config_hash=candidate['sha256'], scope='SHADOW_ONLY',
                reviewable=r['eligible'], blockers=r['blockers'], economics=r['economics'],
                bid=quote['bid'], ask=quote['ask'], at=quote.get('quote_timestamp'))
