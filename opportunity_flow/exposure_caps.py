"""Portfolio exposure caps for NEW AI entries: open-position count, business group and industry.

They apply only to symbols the AI does not already hold. Adding to an existing
position, and every sell or exit, is unaffected. Manual (user) holdings are
never counted. The check fails closed if the broker snapshot does not list the
AI positions; a symbol without an industry code skips only the industry cap.
"""
from pathlib import Path

from .common import digest,read

ROOT=Path(__file__).resolve().parents[1]
CONFIG=ROOT/'config/exposure_caps_live.json'
VERSION='exposure-caps-20261222-v1'


def load(path=CONFIG):
    path=Path(path)
    if not path.exists():return None
    c=read(path)
    if c.get('enabled') is not True:return None
    groups=c.get('business_groups')
    if (c.get('version')!=VERSION
            or type(c.get('max_open_positions')) is not int or not 1<=c['max_open_positions']<=20
            or type(c.get('max_per_business_group')) is not int or not 1<=c['max_per_business_group']<=10
            or type(c.get('max_per_industry')) is not int or not 1<=c['max_per_industry']<=10
            or not isinstance(groups,dict)
            or any(not isinstance(v,list) or not all(isinstance(s,str) and s.isdigit() for s in v) for v in groups.values())):
        raise ValueError('INVALID_EXPOSURE_CAPS_CONFIG')
    seen={}
    for name,symbols in groups.items():
        for s in symbols:
            if s in seen:raise ValueError('INVALID_EXPOSURE_CAPS_CONFIG')
            seen[s]=name
    return {**c,'symbol_group':seen,'sha256':digest(c)}


def open_symbols(snapshot):
    """AI-held symbols plus BUY orders whose quantity is still unconfirmed at the broker."""
    rows=(snapshot or {}).get('ai_committed_positions')
    if not isinstance(rows,list):raise ValueError('EXPOSURE_POSITIONS_UNVERIFIED')
    held={str(r['symbol']) for r in rows if float(r.get('qty') or 0)>0}
    for r in (snapshot or {}).get('broker_order_reconciliation') or []:
        if r.get('side')=='BUY' and float(r.get('unconfirmed_qty') or 0)>0:held.add(str(r['symbol']))
    # The separately budgeted 0050 trend sleeve is not a single-stock AI entry.
    from .etf_trend_sleeve import SYMBOL as SLEEVE_SYMBOL
    held.discard(SLEEVE_SYMBOL)
    return held


def check(config,symbol,snapshot,master):
    """Return None when a new entry is allowed, else raise ValueError(reason)."""
    if not config:return None
    held=open_symbols(snapshot)
    if symbol in held:return None
    if len(held)>=config['max_open_positions']:raise ValueError('EXPOSURE_MAX_OPEN_POSITIONS')
    group=config['symbol_group'].get(symbol)
    if group and sum(config['symbol_group'].get(s)==group for s in held)>=config['max_per_business_group']:
        raise ValueError('EXPOSURE_SAME_BUSINESS_GROUP')
    industry=((master or {}).get(symbol) or {}).get('industry')
    # The live master covers the whole universe; a symbol without an industry
    # code is still held to the position-count and business-group caps.
    if industry is not None and sum(((master or {}).get(s) or {}).get('industry')==industry for s in held)>=config['max_per_industry']:
        raise ValueError('EXPOSURE_SAME_INDUSTRY')
    return None
