"""Wrap the existing offline test runner in an empty, temporary state root."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--pattern',default='test*.py');args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix='rolling-regression-') as tmp:
        state=Path(tmp)
        # Copy only code-owned test defaults, never the shared account state.
        for folder in ('config','strategies'):
            shutil.copytree(root/folder,state/folder)
        for name in ('.env','config/execution_live.json','data/execution/live_execution.sqlite3',
                     'data/analysis/market_history.sqlite3'):
            p=state/name;p.parent.mkdir(parents=True,exist_ok=True)
            if not p.exists():p.write_text('{}' if name.endswith('.json') else '',encoding='utf8')
        config=state/'config/execution_live.json'
        settings=json.loads(config.read_text(encoding='utf8'));settings['enabled']=False
        config.write_text(json.dumps(settings),encoding='utf8')
        rolling=state/'config/rolling_plan_live.json'
        if rolling.exists():
            cfg=json.loads(rolling.read_text(encoding='utf8'));cfg['enabled']=False
            rolling.write_text(json.dumps(cfg),encoding='utf8')
        orders=state/'config/order_management_live.json'
        if orders.exists():
            cfg=json.loads(orders.read_text(encoding='utf8'));cfg['enabled']=False
            orders.write_text(json.dumps(cfg),encoding='utf8')
        env=dict(os.environ,TRADING_STATE_ROOT=str(state),OPENAI_API_KEY='OFFLINE_TEST_ONLY')
        command=[sys.executable,'-X','utf8',str(root/'operations/run_offline_regression.py'),
                 '--output',str(args.output.resolve()),'--pattern',args.pattern]
        raise SystemExit(subprocess.run(command,cwd=root,env=env).returncode)


if __name__=='__main__':main()
