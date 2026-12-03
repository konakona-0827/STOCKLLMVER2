"""Reprice the same archived five-day READY plans without authorizing orders."""
from argparse import ArgumentParser
from collections import Counter
from decimal import Decimal, ROUND_FLOOR
import hashlib
import json
from pathlib import Path
import re
from statistics import median

from opportunity_flow.common import policy
from opportunity_flow.engine import economics


TARGET_CAPS = {'p75': Decimal('1'), 'p75_x1_25': Decimal('1.25')}
PERCENTILE = re.compile(r'(?:第\s*75\s*百分位|P75)[^0-9%]{0,16}([0-9.]+)\s*%', re.I)


def cited_percentile(review):
    # Prefer the adversarial review. Some archives phrase the percentage
    # before "P75", so fall back to the researcher's explicit citation.
    for role in ('challenger', 'researcher'):
        match = PERCENTILE.search(review[role]['counterevidence'])
        if match:
            return Decimal(match.group(1)) / 100, role
    return None, None


def floor_to_tick(value):
    for limit, tick in ((10, '.01'), (50, '.05'), (100, '.1'), (500, '.5'), (1000, '1')):
        if value < limit:
            break
    else:
        tick = '5'
    unit = Decimal(tick)
    return (value / unit).to_integral_value(rounding=ROUND_FLOOR) * unit


def evaluate(plan, target, p):
    original = plan['economics']
    if not plan['stop']['price'] < plan['entry'] < target:
        return dict(state='TARGET_AT_OR_BELOW_ENTRY', target=target)
    e = economics(plan['entry'], plan['stop']['price'], target, original['quantity'], original['spread_reserve'], p)
    blockers = []
    for field, threshold, reason in (
        ('net_profit_twd', 'minimum_net_profit_twd', 'NET_PROFIT_BELOW_FLOOR'),
        ('net_return', 'minimum_net_return', 'NET_RETURN_BELOW_FLOOR'),
        ('reward_risk', 'minimum_reward_risk', 'REWARD_RISK_BELOW_FLOOR'),
    ):
        if e[field] is None or e[field] < p[threshold]:
            blockers.append(reason)
    if e['modeled_loss_twd'] > p['capital_twd'] * p['maximum_position_risk_fraction']:
        blockers.append('CAPITAL_OR_RISK_CAP')
    return dict(state='PASS' if not blockers else 'ECONOMIC_BLOCKED', blockers=blockers, **e)


def compare(inputs):
    p = policy()
    rows = []
    seen = set()
    hashes = {}
    for path in sorted(Path(item) for item in inputs):
        raw = path.read_bytes()
        hashes[str(path)] = hashlib.sha256(raw).hexdigest()
        for review in json.loads(raw.decode('utf-8-sig'))['paired_reviews']:
            if review['state'] != 'RESEARCH_READY':
                continue
            packet = review['packet_id']
            if packet in seen:
                raise ValueError('DUPLICATE_REVIEWED_PACKET:'+packet)
            seen.add(packet)
            plan = next(r for r in review['economics'] if r['route_id'] == review['selected_route_id'])
            baseline = evaluate(plan, plan['target']['price'], p)
            if baseline['state'] != 'PASS' or any(
                abs(baseline[k]-plan['economics'][k]) > .0001
                for k in ('net_profit_twd','modeled_loss_twd','reward_risk','net_return')
            ):
                raise ValueError('FROZEN_ECONOMICS_DO_NOT_MATCH:'+packet)
            p75, source = cited_percentile(review)
            entry = Decimal(str(plan['entry']))
            target = Decimal(str(plan['target']['price']))
            arms = {'original': baseline}
            for name, multiplier in TARGET_CAPS.items():
                if p75 is None:
                    arms[name] = {'state': 'MISSING_HISTORICAL_CITATION'}
                    continue
                cap = min(target, floor_to_tick(entry * (1 + p75 * multiplier)))
                arms[name] = evaluate(plan, float(cap), p)
            rows.append(dict(symbol=review['symbol'], reviewed_at=review['at'], packet_id=packet,
                route_id=plan['route_id'], target_required_return=plan['target_required_return'],
                cited_historical_p75=float(p75) if p75 is not None else None, citation_role=source,
                scenarios=arms))
    if not rows:
        raise ValueError('NO_READY_PLANS')
    summaries = {}
    for name in ('original', *TARGET_CAPS):
        arms = [r['scenarios'][name] for r in rows]
        evaluated = [a for a in arms if 'net_profit_twd' in a]
        summaries[name] = dict(states=dict(Counter(a['state'] for a in arms)),
            blocking_conditions=dict(Counter(reason for a in arms for reason in a.get('blockers', []))),
            median_target_gain_fraction=median(a['target']/a['entry']-1 for a in evaluated) if evaluated else None,
            median_net_profit_scenario_twd=median(a['net_profit_twd'] for a in evaluated) if evaluated else None)
    return dict(mode='SHADOW_NUMERIC_ONLY', horizon_sessions=p['holding_sessions'], source_sha256=hashes,
        cohort_size=len(rows), unique_symbols=len({r['symbol'] for r in rows}), scenarios=summaries, packets=rows,
        limitations=['READY_ONLY_SELECTED_COHORT_REPEATED_SYMBOLS', 'P75_CITED_FROM_FROZEN_REVIEW_TEXT',
            'HISTORICAL_CLOSE_ANCHORED_P75_APPLIED_TO_ENTRY_AS_SCENARIO_NOT_PROBABILITY',
            'CAPPED_PRICE_MAY_NOT_BE_VERIFIED_RESISTANCE', 'FROZEN_COST_MODEL_NOT_BROKER_FEE_RECEIPT',
            'NO_FILL_OR_MATURE_RETURN_EVALUATION'])


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('inputs', nargs='+', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = compare(args.inputs)
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps({k:v for k,v in result.items() if k not in ('packets','source_sha256')}, indent=2))
