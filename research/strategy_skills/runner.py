"""Immutable research artifacts; same input supports baseline and ablation review."""
from collections import Counter
from pathlib import Path

from .engine import StrategyEngine, canonical, digest
from research.trading_skills.market import instant

CODE_ROOT = Path(__file__).resolve().parents[2]


def observe(snapshots, output, registry=None, ablations=False):
    output = Path(output).resolve()
    if not output.is_relative_to(CODE_ROOT / "research-runs"):
        raise ValueError("ISOLATED_RESEARCH_OUTPUT_REQUIRED")
    if not snapshots or any(instant(b["at"]) <= instant(a["at"]) for a, b in zip(snapshots, snapshots[1:])):
        raise ValueError("SNAPSHOTS_MUST_ADVANCE_IN_TIME")
    engine = StrategyEngine(registry)
    reports, counts = [], Counter()
    variants = {}
    if ablations:
        from copy import deepcopy
        for key in engine.configs:
            r = deepcopy(engine.registry)
            r["skills"][key]["enabled"] = False
            for profile in r["profiles"].values():
                if key in profile.get("skills", {}):
                    profile["skills"][key]["enabled"] = False
            variants["without_" + key] = StrategyEngine(r)
    for snapshot in snapshots:
        report = engine.evaluate(snapshot)
        report["ablations"] = {name: variant.evaluate(snapshot) for name, variant in variants.items()}
        # Baseline opinions are supplied evidence, never synthesized from new skills.
        report["baseline"] = snapshot.get("baseline_decisions")
        for row in report["results"]:
            counts[row["decision"]["action"]] += 1
        reports.append(report)
    summary = dict(mode="PAPER_ONLY", scope="SHADOW_DECISIONS_NO_FILLS", version=engine.version,
                   watchlist=engine.registry["watchlist"], observations=len(reports), decisions=dict(counts),
                   orders_sent=0, fills=0, profitability="NOT_EVALUATED_NO_FILL_MODEL_OR_MATURE_FORWARD_RESULTS",
                   inputs_sha256=digest(snapshots))
    # Validate everything before creating an exclusive run. Never overwrite a result.
    output.mkdir(parents=True, exist_ok=False)
    for name, value in (("registry.json", engine.registry), ("inputs.json", snapshots),
                        ("reports.json", reports)):
        (output / name).write_bytes(canonical(value))
    for name, content in engine.sources.items():
        target = output / "source" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    (output / "source_manifest.json").write_bytes(canonical({k: digest(v.encode()) for k, v in engine.sources.items()}))
    (output / "summary.json").write_bytes(canonical(summary))  # Completion artifact written last.
    return summary
