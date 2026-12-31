"""Connect versioned numeric Skills to the original live review and risk gates."""
from decimal import Decimal
from datetime import timedelta
from pathlib import Path
import re
from collections import Counter

from research.strategy_skills.engine import StrategyEngine, resolve
from research.strategy_skills.features import build as build_features, history, observation

from .common import ROOT, digest, read, stamp
from hashlib import sha256
from .data import validate_quote

CONFIG = ROOT / 'config/modular_strategy_live.json'
ENTRY_FAMILIES = {'CYCLE20':'TREND_ROTATION_CYCLE20', 'S02': 'TREND_SKILL_S02_MA20_PULLBACK', 'S04': 'BREAKOUT_SKILL_S04_VOLUME_PULLBACK',
                  'S05': 'TREND_SKILL_S05_MA_CROSS'}


class LiveStrategy:
    def __init__(self, path=CONFIG, *, research=False, cycle_live=False):
        self.cycle = None
        self.cycle_rows = {}
        if cycle_live:
            from .cycle_live import Screen
            self.cycle = Screen()
        self.path = Path(path)
        config = read(self.path)
        self.config_sha256 = digest(config)
        expected_mode = 'PAPER_ONLY' if research else 'LIVE'
        if set(config)-{'candidate_selection'} != {'mode','version','watchlist','watchlist_provenance','daily_history_sessions','skills','profiles'} or config['mode'] != expected_mode:
            raise ValueError('INVALID_MODULAR_LIVE_CONFIG')
        days = config['daily_history_sessions']
        if type(days) is not int or not 69 <= days <= 120 or len(config['watchlist']) > 20:
            raise ValueError('INVALID_MODULAR_LIVE_HISTORY_OR_WATCHLIST')
        self.days = days
        self.selection = config.get('candidate_selection', {'mode':'FIXED','quote_batch_size':10})
        if (set(self.selection) != {'mode','quote_batch_size'} or self.selection['mode'] not in ('FIXED','COMPLETED_DAILY_UNIVERSE')
                or type(self.selection['quote_batch_size']) is not int or not 1 <= self.selection['quote_batch_size'] <= 20):
            raise ValueError('INVALID_MODULAR_CANDIDATE_SELECTION')
        # Reuse the numeric registry and validators. It has no execution methods.
        self.engine = StrategyEngine({k: v for k, v in config.items() if k not in ('mode','daily_history_sessions','candidate_selection')}
                                     | dict(mode='PAPER_ONLY',max_observation_age_seconds=60))
        self.watchlist = tuple(self.engine.registry['watchlist'])
        self.seed_watchlist = self.watchlist
        self.discovery = dict(mode=self.selection['mode'],scanned=0,entry_signals=0,history_errors={})
        self._dataset = None
        self._selection_day = None
        self.adapter_sha256 = sha256(Path(__file__).read_bytes().replace(b'\r\n',b'\n')).hexdigest()
        self.version = digest([self.config_sha256,self.engine.version,self.adapter_sha256])
        if self.cycle:
            self.version = digest([self.version, 'CYCLE20', self._cycle_hash()])
        self.enabled = {s: self.engine.profile(s) for s in self.watchlist}
        if any(profile['S03']['enabled'] for profile in self.enabled.values()):
            raise ValueError('S03_REQUIRES_VERIFIED_LIVE_ALL_MARKET_VOLUME_AND_SHARE_CAPITAL_ADAPTER')

    @staticmethod
    def _cycle_hash():
        return digest([sha256(Path(__file__).with_name(n).read_bytes().replace(b'\r\n', b'\n')).hexdigest()
                       for n in ('cycle.py','cycle_live.py')])

    def verify(self):
        if self.cycle and self.version != digest([digest([self.config_sha256,self.engine.version,self.adapter_sha256]),
                                                  'CYCLE20',self._cycle_hash()]):
            raise ValueError('CYCLE_CHANGED_RESTART_REQUIRED')
        from research.strategy_skills.engine import source_archive
        if (digest(read(self.path)) != self.config_sha256 or source_archive() != self.engine.sources
                or sha256(Path(__file__).read_bytes().replace(b'\r\n',b'\n')).hexdigest() != self.adapter_sha256):
            raise ValueError('MODULAR_STRATEGY_CHANGED_RESTART_REQUIRED')

    @property
    def status(self):
        return dict(version=self.version, watchlist=list(self.watchlist), daily_history_sessions=self.days,
                    seed_watchlist=list(self.seed_watchlist),candidate_selection=self.discovery,
                    active_skills={s:[k for k,v in p.items() if v['enabled']] for s,p in self.enabled.items()},
                    unavailable_skills={'S03':'FULL_MARKET_VOLUME_AND_EFFECTIVE_SHARE_CAPITAL_UNVERIFIED'})

    def refresh_candidates(self, dataset, at, policy=None):
        """Find daily entry signals before requesting scarce live quotes; never approve orders.

        Candidates must also pass the same history and liquidity floor that
        engine.build applies, so symbols that would be screened out later never
        occupy a scarce live-quote slot.
        """
        self.verify()
        at = stamp(at)
        if self.cycle:
            from .common import policy as default_policy
            info, rows = self.cycle.poll(dataset, at, policy or default_policy())
            self.cycle_rows = rows
            self._dataset, self._selection_day = dataset, at.date()
            self.watchlist = tuple(dict.fromkeys([*rows, *self.seed_watchlist]))
            self.enabled = {s:self.engine.profile(s) for s in self.watchlist}
            self.discovery = dict(mode='CYCLE20', evaluated_at=at.isoformat(), evidence=info,
                                  signal_symbols=list(rows), entry_signals=len(rows),
                                  quote_batch_size=self.selection['quote_batch_size'], order_permission=False)
            return
        if self.selection['mode'] == 'FIXED' or (self._dataset is dataset and self._selection_day == at.date()):
            return
        if policy is None:
            from .common import policy as load_policy
            policy = load_policy()
        hits, errors, scanned = [], Counter(), 0
        held = dict(quantity=0,sellable_quantity=0)
        for symbol in sorted(dataset['grouped']):
            if not re.fullmatch(r'[1-9][0-9]{3}',symbol):
                continue
            scanned += 1
            try:
                features = self.daily_features(symbol,dataset,at)
                profile = self.engine.profile(symbol)
                if profile['S03']['enabled']:
                    raise ValueError('S03_LIVE_DATA_UNVERIFIED')
                signals = [dict(self.engine.modules[k].evaluate(features,held,c['parameters']),skill=k,
                                priority=c['priority'],position_ratio=c['position_ratio'])
                           for k,c in profile.items() if c['enabled'] and k not in ('S01','S03')]
                intent = resolve(signals,held)
                if intent['action'] == 'BUY':
                    hits.append(symbol)
            except (ValueError,KeyError,TypeError,ArithmeticError) as exc:
                errors[str(exc)] += 1
        screened = {}
        for symbol in dict.fromkeys([*hits,*self.seed_watchlist]):
            reason = self.liquidity_reason(symbol,dataset,at,policy)
            if reason:
                screened[symbol] = reason
        # Stable order and a rotating quote queue prevent one unavailable symbol
        # from excluding later signals. Seeds remain visible for comparison
        # when they pass the same liquidity floor.
        watchlist = tuple(s for s in dict.fromkeys([*hits,*self.seed_watchlist]) if s not in screened)
        # Seed profiles stay loaded so S01 exits for held seed symbols keep working.
        enabled = {s:self.engine.profile(s) for s in dict.fromkeys([*watchlist,*self.seed_watchlist])}
        self.watchlist,self.enabled = watchlist,enabled
        self.discovery = dict(mode=self.selection['mode'],scanned=scanned,entry_signals=len(hits),
            signal_symbols=hits,history_errors=dict(errors),evaluated_at=at.isoformat(),
            liquidity_screened=screened,liquidity_floor=dict(
                minimum_average_turnover_twd=policy['minimum_average_turnover_twd'],
                minimum_average_volume_shares=policy['minimum_average_volume_shares']),
            quote_batch_size=self.selection['quote_batch_size'],scope='VERIFIED_DATASET_COMMON_STOCKS',
            order_permission=False)
        self._dataset,self._selection_day = dataset,at.date()

    @staticmethod
    def liquidity_reason(symbol, dataset, at, policy):
        from .engine import completed_history, features, liquidity_ok
        try:
            bars, reason, _ = completed_history(symbol,dataset,at,policy)
            if reason:
                return reason
            if not liquidity_ok(features(bars,policy['holding_sessions']),policy):
                return 'LIQUIDITY_UNKNOWN_OR_BELOW_FLOOR'
        except (ValueError,KeyError,TypeError,ArithmeticError,IndexError,ZeroDivisionError) as exc:
            return 'LIQUIDITY_CHECK_FAILED:'+type(exc).__name__
        return None

    def daily_features(self, symbol, dataset, at):
        at = stamp(at)
        day = at.date().isoformat()
        required_through = (at.date()-timedelta(days=1)).isoformat()
        manifest = dataset['manifest']
        if manifest.get('calendar_verified_through',manifest.get('end','')) < required_through:
            raise ValueError('MODULAR_CALENDAR_NOT_CURRENT')
        sessions = [d for d in dataset['sessions'] if d < day][-self.days:]
        original = dataset['grouped'].get(symbol, [])
        bars = [dict(b, volume_unit='shares', available_at=b['retrieved_at'], received_at=b['retrieved_at'])
                for b in original if b['date'] in sessions]
        completed = history(bars,symbol,at,sessions)
        return build_features(completed,{})

    def features(self, symbol, dataset, quote, at):
        self.verify()
        at = stamp(at)
        daily = self.daily_features(symbol,dataset,at)
        return build_features(daily['bars'],self.market_observation(symbol,quote,at))

    @staticmethod
    def market_observation(symbol, quote, at, for_sell=False):
        q = quote or {}
        exchange = q.get('exchange')
        if q.get('source') != 'CAPITAL_SKCOM' or q.get('source_market_number') not in (5,6) or q.get('source_market_number') != {'TWSE':5,'TPEX':6}.get(exchange):
            raise ValueError('MODULAR_VERIFIED_CAPITAL_ODDLOT_REQUIRED')
        checked = q if not for_sell or q.get('ask') is not None else {**q,'ask':q.get('bid')}
        _, problem = validate_quote(checked,symbol,exchange,at,60)
        if problem:
            raise ValueError(problem)
        received = q.get('received_at') or q.get('fetched_at')
        return observation(dict(symbol=symbol,last_price=q['last_price'],reference_price=q.get('previous_close'),
            limit_up=q.get('limit_up'),session_high=q.get('high'),observed_at=q['quote_timestamp'],
            available_at=received,received_at=received,source_sha256=digest([symbol,q['quote_timestamp'],received,
                q['last_price'],q.get('high'),q.get('previous_close'),q.get('limit_up')]),evidence_id=q['evidence_id']),
            symbol,stamp(at),60)

    def entry(self, symbol, dataset, quote, at, quantity):
        result = dict(version=self.version, action='BLOCK_ENTRY')
        if self.cycle and (symbol not in self.cycle_rows or self._dataset is not dataset
                           or self._selection_day != stamp(at).date()):
            return dict(result, reason='CYCLE_NO_CURRENT_SIGNAL')
        if symbol not in self.enabled:
            return dict(result,reason='OUTSIDE_MODULAR_WATCHLIST')
        if quantity:
            return dict(result,reason='MODULAR_NEW_ENTRIES_ONLY')
        if not quote:
            return dict(result,reason='MODULAR_QUOTE_NOT_IN_CURRENT_BATCH')
        try:
            features = self.features(symbol,dataset,quote,at)
            if features['observation'].get('session_high') is None:
                raise ValueError('MODULAR_SESSION_HIGH_REQUIRED')
        except (ValueError,KeyError,TypeError,ArithmeticError) as exc:
            return dict(result,reason=str(exc))
        held = dict(quantity=0,sellable_quantity=0)
        signals = []
        for key, config in self.enabled[symbol].items():
            if not config['enabled'] or key == 'S01':
                continue
            signal = self.engine.modules[key].evaluate(features,held,config['parameters'])
            signals.append(dict(signal,skill=key,version=config['version'],priority=config['priority'],
                                position_ratio=config['position_ratio']))
        intent = resolve(signals,held)
        if self.cycle:
            row = self.cycle_rows[symbol]
            if intent['action'] == 'BLOCK_ENTRY' or row['asof'] != features['bars'][-1]['date']:
                return dict(result, reason='CYCLE_BLOCKED_OR_STALE')
            return dict(result, action='BUY', selected_skill='CYCLE20', position_ratio='0.20',
                        reason='CYCLE20_SIGNAL', cycle=row, cycle_hash=digest(row),
                        signals=signals, latest_completed_bar=row['asof'])
        return dict(result,**{k:v for k,v in intent.items() if k!='execution_status'},
                    reason='MODULAR_'+intent['action'], signals=signals,
                    latest_completed_bar=features['bars'][-1]['date'] if features['bars'] else None)

    def exit(self, candidate, at):
        symbol = candidate['symbol']
        profile = self.enabled.get(symbol,{})
        if self.cycle and not profile:
            profile = self.engine.profile(symbol)
        config = profile.get('S01')
        if not config or not config['enabled'] or candidate.get('pending_execution'):
            return None
        held = int(candidate['paper_position']['qty'])
        qty = min(999,held,int(candidate.get('max_sell_qty',0)))
        if qty <= 0:
            return None
        self.verify()
        try:
            obs = self.market_observation(symbol,candidate,at,for_sell=True)
        except (ValueError,KeyError,TypeError,ArithmeticError):
            return None
        result = self.engine.modules['S01'].evaluate(dict(observation=obs),dict(quantity=held),config['parameters'])
        if result['action'] != 'SELL':
            return None
        return dict(skill='S01',version=self.version,quantity=qty,**result['facts'])


def entry_budget(p, evidence):
    return float(Decimal(str(p['capital_twd'])) * Decimal(str(p['allocation_fraction'])) *
                 Decimal(evidence['position_ratio']))


class EntryChangedError(ValueError):
    def __init__(self, frozen, current, keys):
        super().__init__('MODULAR_ENTRY_CHANGED_OR_BLOCKED')
        allowed = (*keys, 'reason', 'symbol')
        self.evidence = dict(
            frozen={k:frozen.get(k) for k in allowed if k in (frozen or {})},
            current={k:current.get(k) for k in allowed if k in (current or {})},
            changed_fields=[k for k in keys if (frozen or {}).get(k)!=(current or {}).get(k)],
            current_entry_allowed=bool(current and current.get('action')=='BUY'))


def require_matching_entry(frozen, current):
    if frozen is None and current is None:  # Legacy entry in a checkout without the pilot.
        return
    keys = ('version','action','selected_skill','position_ratio','latest_completed_bar','cycle_hash')
    if not frozen or not current or current.get('action') != 'BUY' or any(frozen.get(k)!=current.get(k) for k in keys):
        raise EntryChangedError(frozen, current, keys)
