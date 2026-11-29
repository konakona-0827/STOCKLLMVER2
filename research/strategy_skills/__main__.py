import argparse
import json

from .engine import read
from .runner import observe


def main():
    parser = argparse.ArgumentParser(description="固定觀察名單的 Paper 策略影子決策；不連券商、不送單。")
    parser.add_argument("command", choices=("observe", "replay", "demo"))
    parser.add_argument("--snapshot", help="observe 為單一 JSON；replay 為按時間排序的 JSON 陣列")
    parser.add_argument("--registry")
    parser.add_argument("--flow-dataset", help="選用：唯讀沿用現有 FLOW 日線快取；需提供已核實日曆")
    parser.add_argument("--quotes", help="選用：現有群益 quotes JSON；僅配合 observe --flow-dataset")
    parser.add_argument("--output", required=True, help="research-runs 下全新資料夾")
    parser.add_argument("--ablations", action="store_true")
    args = parser.parse_args()
    if (args.flow_dataset or args.quotes) and (args.command != "observe" or not args.flow_dataset):
        parser.error("FLOW 快取／quotes 僅供 observe --flow-dataset 使用")
    if args.command == "demo":
        from .demo import snapshot
        snapshots = [snapshot()]
    else:
        if not args.snapshot:
            parser.error("observe/replay 需要 --snapshot")
        raw = read(args.snapshot)
        snapshots = raw if args.command == "replay" else [raw]
    registry = read(args.registry) if args.registry else None
    if args.flow_dataset:
        from .engine import StrategyEngine
        from .flow_adapter import freeze_flow
        quotes = read(args.quotes) if args.quotes else []
        if isinstance(quotes, dict):
            quotes = quotes["quotes"]
        snapshots = [freeze_flow(args.flow_dataset, snapshots[0], StrategyEngine(registry).registry["watchlist"], quotes)]
    summary = observe(snapshots, args.output, registry, args.ablations)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
