"""Deterministic evaluations, per-symbol profiles and conflict resolution."""
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import re

from .features import build, history, observation, TAIPEI
from research.trading_skills.market import decimal, instant

ROOT = Path(__file__).resolve().parent
SKILLS = {
    "S01": "momentum_profit_taking", "S02": "first_ma20_pullback",
    "S03": "high_position_volume_exit", "S04": "volume_pullback_breakout",
    "S05": "ma5_ma10_golden_cross", "S06": "fakeout_filter",
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      default=lambda v: str(v)).encode("utf-8")


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else canonical(value)).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def signal(action="NONE", status="OK", **facts):
    return dict(action=action, status=status, facts=facts)


def missing(*fields):
    return signal(status="MISSING_DATA", fields=list(fields))


def parameters(values, rules):
    if set(values) != set(rules):
        raise ValueError("INVALID_PARAMETER_KEYS")
    for key, (lower, upper, integer) in rules.items():
        if isinstance(values[key], bool) or (integer and type(values[key]) is not int) or not lower <= decimal(values[key]) <= upper:
            raise ValueError("INVALID_PARAMETER:" + key)


def position(raw):
    if set(raw) != {"quantity", "sellable_quantity"} or any(type(v) is not int or v < 0 for v in raw.values()) or raw["sellable_quantity"] > raw["quantity"]:
        raise ValueError("INVALID_PAPER_POSITION")
    return raw


def resolve(signals, held, *, llm=None, risk=None):
    """LLM may veto entries; it cannot create signals, weaken exits or size orders."""
    position(held)
    risk = risk or {}
    if set(risk) - {"force_exit", "block_entry"} or any(type(v) is not bool for v in risk.values()):
        raise ValueError("INVALID_RISK_FACTS")
    if llm not in (None, "ALLOW", "VETO", "ERROR"):
        raise ValueError("INVALID_LLM_OPINION")
    exits = sorted((s for s in signals if s["action"] in ("FORCE_EXIT", "SELL")), key=lambda s: (-s["priority"], s["skill"]))
    if held["quantity"] and (risk.get("force_exit") or exits):
        selected = dict(skill="RISK", action="FORCE_EXIT", position_ratio="1") if risk.get("force_exit") else exits[0]
        return dict(action=selected["action"], selected_skill=selected["skill"],
                    position_ratio=selected["position_ratio"],
                    execution_status="ADVISORY_ONLY" if held["sellable_quantity"] else "WAIT_SELLABLE_QUANTITY")
    blockers = [s["skill"] for s in signals if s["action"] == "BLOCK_ENTRY" or
                (s["skill"] in ("S01", "S03", "S06") and s["status"] == "MISSING_DATA")]
    if risk.get("force_exit") or risk.get("block_entry"):
        blockers.append("RISK")
    if llm in ("VETO", "ERROR"):
        blockers.append("LLM_" + llm)
    if blockers:
        return dict(action="BLOCK_ENTRY", blockers=blockers, execution_status="ADVISORY_ONLY")
    entries = sorted((s for s in signals if s["action"] == "BUY"), key=lambda s: (-s["priority"], s["skill"]))
    if entries and not held["quantity"]:
        return dict(action="BUY", selected_skill=entries[0]["skill"], position_ratio=entries[0]["position_ratio"], execution_status="ADVISORY_ONLY")
    return dict(action="HOLD", execution_status="ADVISORY_ONLY")


class StrategyEngine:
    def __init__(self, registry=None):
        if source_archive() != LOADED_SOURCES:
            raise ValueError("SOURCE_CHANGED_RESTART_REQUIRED")
        self.registry = deepcopy(registry if registry is not None else read(ROOT / "registry.json"))
        r = self.registry
        if set(r) != {"mode", "version", "watchlist", "watchlist_provenance", "max_observation_age_seconds", "skills", "profiles"} or r["mode"] != "PAPER_ONLY":
            raise ValueError("INVALID_PAPER_REGISTRY")
        if type(r["version"]) is not int or r["version"] <= 0 or type(r["max_observation_age_seconds"]) is not int or not 0 < r["max_observation_age_seconds"] <= 300:
            raise ValueError("INVALID_REGISTRY_VERSION_OR_AGE")
        if not r["watchlist"] or len(r["watchlist"]) > 50 or len(set(r["watchlist"])) != len(r["watchlist"]) or any(not re.fullmatch(r"[1-9][0-9]{3}", s) for s in r["watchlist"]):
            raise ValueError("FIXED_COMMON_STOCK_WATCHLIST_REQUIRED")
        if set(r["skills"]) != set(SKILLS) or set(r["profiles"]) - set(r["watchlist"]):
            raise ValueError("UNKNOWN_SKILL_OR_SYMBOL")
        self.configs, self.modules = {}, {}
        for key, folder in SKILLS.items():
            c = read(ROOT / "skills" / folder / "config.yaml")  # JSON is YAML 1.2.
            if set(c) != {"version", "priority", "position_ratio", "research_hypothesis", "parameters"} or type(c["version"]) is not int or c["version"] < 1 or not c["research_hypothesis"]:
                raise ValueError("INVALID_STRATEGY_CONFIG")
            if c["priority"] != {"S01": 80, "S02": 50, "S03": 95, "S04": 60, "S05": 30, "S06": 70}[key] or not 0 < decimal(c["position_ratio"]) <= 1:
                raise ValueError("INVALID_STRATEGY_AUTHORITY")
            module = importlib.import_module(f"research.strategy_skills.skills.{folder}.evaluator")
            self.configs[key], self.modules[key] = c, module
        for s in r["watchlist"]:
            self.profile(s)  # Validate all overrides at startup.
        self.sources = source_archive()
        self.registry_hash = digest(self.registry)
        self.version = digest(dict(registry=r, sources={k: digest(v.encode()) for k, v in self.sources.items()}))

    def profile(self, symbol):
        profile = self.registry["profiles"].get(symbol, {})
        if set(profile) - {"version", "hypothesis", "skills"} or set(profile.get("skills", {})) - set(SKILLS):
            raise ValueError("INVALID_SYMBOL_PROFILE")
        if profile and (type(profile.get("version")) is not int or profile["version"] < 1 or not profile.get("hypothesis")):
            raise ValueError("VERSIONED_SYMBOL_HYPOTHESIS_REQUIRED")
        result = {}
        for key, base in self.configs.items():
            setting = self.registry["skills"][key]
            if set(setting) != {"enabled"} or type(setting["enabled"]) is not bool:
                raise ValueError("INVALID_SKILL_ENABLE")
            override = profile.get("skills", {}).get(key, {})
            if set(override) - {"enabled", "parameters"} or ("enabled" in override and type(override["enabled"]) is not bool):
                raise ValueError("INVALID_SKILL_OVERRIDE")
            c = deepcopy(base)
            params = override.get("parameters", {})
            if set(params) - set(c["parameters"]):
                raise ValueError("UNKNOWN_STRATEGY_PARAMETER")
            c["parameters"].update(params)
            self.modules[key].validate(c["parameters"])
            c["enabled"] = override.get("enabled", setting["enabled"])
            result[key] = c
        return result

    def evaluate(self, snapshot):
        if source_archive() != self.sources or digest(self.registry) != self.registry_hash:
            raise ValueError("SOURCE_CHANGED_RESTART_REQUIRED")
        if snapshot.get("mode") != "PAPER_ONLY" or snapshot.get("calendar_verified") is not True:
            raise ValueError("PAPER_AND_VERIFIED_CALENDAR_REQUIRED")
        at, sessions = instant(snapshot["at"]), snapshot["sessions"]
        if sessions != sorted(set(sessions)) or at.astimezone(TAIPEI).date().isoformat() not in sessions:
            raise ValueError("INVALID_SESSION_CALENDAR")
        observations = {}
        for row in snapshot.get("observations", []):
            if row["symbol"] in observations:
                raise ValueError("DUPLICATE_OBSERVATION")
            observations[row["symbol"]] = row
        results = []
        for symbol in self.registry["watchlist"]:
            configs = self.profile(symbol)
            try:
                held = position(snapshot.get("positions", {}).get(symbol, dict(quantity=0, sellable_quantity=0)))
                obs = observation(observations.get(symbol), symbol, at, self.registry["max_observation_age_seconds"])
                # A history failure must not suppress an observable intraday exit.
                problem = None
                try:
                    bars = history(snapshot.get("bars", []), symbol, at, sessions)
                except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                    bars, problem = [], str(exc)
                f = build(bars, obs)
                signals = []
                for key, config in configs.items():
                    if not config["enabled"]:
                        continue
                    outcome = self.modules[key].evaluate(f, held, config["parameters"])
                    outcome.update(skill=key, version=config["version"], priority=config["priority"],
                                   position_ratio=config["position_ratio"])
                    signals.append(outcome)
                decision = resolve(signals, held, llm=snapshot.get("llm_opinions", {}).get(symbol),
                                   risk=snapshot.get("risk", {}).get(symbol))
                results.append(dict(symbol=symbol, profile=self.registry["profiles"].get(symbol),
                                    signals=signals, decision=decision, history_problem=problem,
                                    latest_completed_bar=bars[-1]["date"] if bars else None,
                                    observation_evidence_id=obs.get("evidence_id")))
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                results.append(dict(symbol=symbol, decision=dict(action="DATA_ERROR"), error=str(exc)))
        return dict(mode="PAPER_ONLY", scope="SHADOW_DECISIONS_NO_FILLS", at=snapshot["at"],
                    version=self.version, input_sha256=digest(snapshot), watchlist=self.registry["watchlist"],
                    orders_sent=0, fills=[], results=results)


def source_archive():
    # Preserve bytes/line endings for reproducibility; no credentials or account data.
    paths = list(ROOT.rglob("*.py")) + list(ROOT.rglob("*.yaml")) + list(ROOT.rglob("*.md"))
    result = {p.relative_to(ROOT).as_posix(): p.read_bytes().decode("utf-8") for p in sorted(paths)}
    for name in ("research/trading_skills/market.py", "opportunity_flow/data.py", "opportunity_flow/common.py", "opportunity_flow/dataset_lock.py"):
        shared = ROOT.parents[1] / name
        result["_shared/" + name] = shared.read_bytes().decode("utf-8")
    return result


LOADED_SOURCES = source_archive()
