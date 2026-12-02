"""Bounded live read-only SDK probe. No order object, certificate or model."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time


def run(account_root, output, *, mode, iterations, timeout=3):
    account_root, output = Path(account_root).resolve(), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='quote-probe-', dir=output) as tmp:
        state = Path(tmp)
        for part in ('config', 'data/execution', 'data/analysis'):
            (state/part).mkdir(parents=True, exist_ok=True)
        (state/'.env').write_text('', encoding='utf-8')
        (state/'config/execution_live.json').write_text('{"enabled":false}', encoding='utf-8')
        for name in ('data/execution/live_execution.sqlite3', 'data/analysis/market_history.sqlite3'):
            sqlite3.connect(state/name).close()
        os.environ['TRADING_STATE_ROOT'] = str(state)
        from execution.capital_reply_session import load_env_file
        from state_lock import StateLease
        # Respect the original account's local owner; never start alongside it.
        with StateLease(account_root, 'broker-runtime'):
            load_env_file(account_root/'.env')
            from capital_multi_quote import MultiCapitalMarket
            from main import snapshot
            from config import now
            from operations.flow_resources import sample_memory
            from execution.com_lifetime import counters

            class Audit:
                def __init__(self): self.counts = Counter()
                def event(self, kind, detail): self.counts[kind] += 1

            audit = Audit()
            market = MultiCapitalMarket(audit)
            market.flow_keep_monitor = mode == 'persistent'
            samples = []
            start = time.monotonic()
            result = dict(mode=mode, started_at=datetime.now(timezone.utc).isoformat(),
                          scope='LIVE_READONLY_QUOTE_NO_ORDER_OBJECT_NO_MODEL',
                          iterations_requested=iterations, samples=samples)

            def sample(stage, **extra):
                memory = sample_memory(os.getpid()) or {}
                row = dict(stage=stage, elapsed_seconds=round(time.monotonic()-start, 3),
                           **memory, com=counters(), **extra)
                samples.append(row)
                result['event_counts'] = dict(audit.counts)
                (output/'samples.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
                print(json.dumps({k: row[k] for k in ('stage', 'elapsed_seconds', 'private_commit_bytes',
                      'quote_count', 'error_count') if k in row}), flush=True)
                return memory

            try:
                sample('before_connect')
                market.connect()
                # Match BrokerRuntime: retain the SAME logged-in Quote/Center
                # objects when re-entering, rather than testing repeated login
                # and COM recreation as a confounding factor. initialize() is
                # not called again on this already-created market.
                market.login_session = object()
                result['shared_logged_in_objects_preserved'] = True
                sample('connected')
                for i in range(iterations):
                    market.flow_market_override = 5 if i % 2 == 0 else 6
                    market.flow_require_complete_buy = i % 4 >= 2
                    symbols = ['2338', '3034'] if i % 2 == 0 else ['6199', '3227']
                    quotes, errors = market.fetch_batch(symbols, timeout=timeout)
                    memory = sample('history' if market.flow_require_complete_buy else 'snapshot',
                                    iteration=i+1, quote_count=len(quotes), error_count=len(errors),
                                    live_non_trial_count=sum(q.get('is_trial') is False and
                                        snapshot(s,q,at=now())['data_quality'] == 'LIVE'
                                        for s,q in quotes.items()))
                    if memory.get('private_commit_bytes', 0) > 1024**3:
                        result['stop_reason'] = 'PROBE_ONE_GIB_LIMIT'
                        break
                else:
                    result['stop_reason'] = 'COMPLETED'
            except Exception as exc:
                result['stop_reason'] = 'ERROR'
                result['error_type'] = type(exc).__name__
                raise
            finally:
                market.close()
                sample('closed')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account-root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--mode', choices=('reconnect', 'persistent'), required=True)
    parser.add_argument('--iterations', type=int, default=40)
    parser.add_argument('--live-readonly', action='store_true', required=True)
    args = parser.parse_args()
    if not 1 <= args.iterations <= 120:
        parser.error('iterations must be 1..120')
    run(args.account_root, args.output, mode=args.mode, iterations=args.iterations)
