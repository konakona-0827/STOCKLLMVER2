"""Domain boundaries, causal data, isolated runs and per-symbol versioning."""
from copy import deepcopy
from datetime import timedelta
import csv
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from research.strategy_skills.demo import snapshot
from research.strategy_skills.engine import StrategyEngine, SKILLS, digest, resolve
from research.strategy_skills.features import build, history, observation
from research.strategy_skills.runner import CODE_ROOT, observe
from research.strategy_skills.flow_adapter import freeze_flow
from research.trading_skills.market import instant


def load_tests(loader, tests, pattern):
    for folder in SKILLS.values():
        tests.addTests(loader.loadTestsFromModule(importlib.import_module(
            f"research.strategy_skills.skills.{folder}.test_strategy")))
    return tests


class StrategyFrameworkTests(unittest.TestCase):
    def setUp(self):
        self.engine = StrategyEngine()
        self.input = snapshot()

    def row(self, data=None):
        return self.engine.evaluate(data or self.input)["results"][0]

    def test_forced_exit_wins_over_buy_and_llm(self):
        self.input["llm_opinions"] = {"2330": "ALLOW"}
        row = self.row()
        self.assertEqual(row["decision"]["action"], "FORCE_EXIT")
        self.assertEqual(row["decision"]["selected_skill"], "S03")
        self.assertEqual({s["skill"] for s in row["signals"]}, set(SKILLS))
        signals = [dict(skill="S03", action="FORCE_EXIT", priority=95, position_ratio="1", status="OK"),
                   dict(skill="S04", action="BUY", priority=999, position_ratio=".5", status="OK")]
        self.assertEqual(resolve(signals, self.input["positions"]["2330"], llm="ALLOW")["action"], "FORCE_EXIT")

    def test_unsellable_shares_keep_exit_intent_without_fabricated_fill(self):
        self.input["positions"]["2330"]["sellable_quantity"] = 0
        report = self.engine.evaluate(self.input)
        self.assertEqual(report["results"][0]["decision"]["execution_status"], "WAIT_SELLABLE_QUANTITY")
        self.assertEqual(report["orders_sent"], 0)
        self.assertEqual(report["fills"], [])

    def test_bad_history_does_not_hide_observable_profit_exit(self):
        self.input["bars"][-1]["volume_unit"] = "lots"
        row = self.row()
        self.assertEqual(row["decision"]["selected_skill"], "S01")
        self.assertEqual(row["history_problem"], "POSITIVE_VOLUME_IN_SHARES_REQUIRED")

    def test_llm_can_only_veto_entries(self):
        buy = [dict(skill="S05", action="BUY", priority=30, position_ratio=".2", status="OK")]
        empty = dict(quantity=0, sellable_quantity=0)
        self.assertEqual(resolve([], empty, llm="ALLOW")["action"], "HOLD")
        self.assertEqual(resolve(buy, empty, llm="VETO")["action"], "BLOCK_ENTRY")
        self.assertEqual(resolve(buy, empty, llm="ERROR")["action"], "BLOCK_ENTRY")
        self.assertEqual(resolve(buy, empty, risk=dict(block_entry=True))["action"], "BLOCK_ENTRY")

    def test_missing_exit_facts_block_buys(self):
        signals = [dict(skill="S03", action="NONE", priority=95, position_ratio="1", status="MISSING_DATA"),
                   dict(skill="S05", action="BUY", priority=30, position_ratio=".2", status="OK")]
        self.assertEqual(resolve(signals, dict(quantity=0, sellable_quantity=0))["action"], "BLOCK_ENTRY")

    def test_external_risk_authority_cannot_be_vetoed_by_llm(self):
        result = resolve([], self.input["positions"]["2330"], llm="VETO", risk=dict(force_exit=True))
        self.assertEqual(result["selected_skill"], "RISK")

    def test_partial_and_future_bars_do_not_change_signals(self):
        before = self.row()
        future = deepcopy(self.input["bars"][-1])
        future.update(date=self.input["at"][:10], close=1000000, available_at=self.input["at"], received_at=self.input["at"])
        self.input["bars"].append(future)
        self.assertEqual(before, self.row())
        self.input["bars"][-1]["date"] = "2099-01-01"
        self.assertEqual(before, self.row())

    def test_late_published_latest_bar_creates_explicit_gap(self):
        self.input["bars"][-1]["available_at"] = "2099-01-01T00:00:00+08:00"
        self.assertEqual(self.row()["history_problem"], "STALE_OR_GAPPED_HISTORY")

    def test_missing_calendar_session_and_duplicate_bars_reject(self):
        for mutation in (lambda data: data["bars"].pop(-2), lambda data: data["bars"].append(deepcopy(data["bars"][-1]))):
            data = deepcopy(self.input)
            mutation(data)
            self.assertIsNotNone(self.row(data)["history_problem"])

    def test_stale_future_or_wrong_unit_observations_cannot_trigger(self):
        for value in ("2000-01-01T10:00:00+08:00", "2099-01-01T10:00:00+08:00"):
            data = deepcopy(self.input)
            data["observations"][0]["observed_at"] = value
            self.assertEqual(self.row(data)["decision"]["action"], "DATA_ERROR")
        self.input["observations"][0]["volume_scope"] = "ODDLOT_ONLY"
        signals = {s["skill"]: s for s in self.row()["signals"]}
        self.assertEqual(signals["S03"]["status"], "MISSING_DATA")

    def test_future_share_capital_cannot_supply_turnover(self):
        self.input["observations"][0]["share_capital_source"]["effective_at"] = "2099-01-01T00:00:00+08:00"
        self.assertEqual(self.row()["decision"]["action"], "DATA_ERROR")

    def test_same_day_volume_does_not_dilute_historical_baseline(self):
        self.input["at"] = self.input["at"].replace("10:00:00", "15:00:00")
        obs = self.input["observations"][0]
        for key in ("observed_at", "available_at", "received_at"):
            obs[key] = self.input["at"]
        current = deepcopy(self.input["bars"][-1])
        current.update(date=self.input["at"][:10], volume=1000000,
                       available_at=self.input["at"], received_at=self.input["at"])
        bars = history(self.input["bars"] + [current], "2330", instant(self.input["at"]), self.input["sessions"])
        normalized = observation(obs, "2330", instant(self.input["at"]), 60)
        self.assertEqual(build(bars, normalized)["average_volume_20d"], 1000)

    def test_fixed_watchlist_never_replaces_missing_candidate(self):
        registry = deepcopy(self.engine.registry)
        registry["watchlist"].append("2317")
        rows = StrategyEngine(registry).evaluate(self.input)["results"]
        self.assertEqual([r["symbol"] for r in rows], ["2330", "2317"])
        self.assertEqual(rows[1]["decision"]["action"], "BLOCK_ENTRY")

    def test_symbol_override_changes_identity_and_no_other_parameters(self):
        registry = deepcopy(self.engine.registry)
        registry["profiles"] = {"2330": dict(version=1, hypothesis="研究假設", skills={"S01": dict(parameters={"gain_fraction": ".09"})})}
        modified = StrategyEngine(registry)
        self.assertNotEqual(self.engine.version, modified.version)
        self.assertEqual(modified.profile("2330")["S01"]["parameters"]["gain_fraction"], ".09")
        self.assertEqual(modified.profile("2330")["S03"], self.engine.profile("2330")["S03"])
        registry["profiles"]["2330"]["skills"]["S01"]["parameters"]["typo"] = 7
        with self.assertRaisesRegex(ValueError, "UNKNOWN_STRATEGY_PARAMETER"):
            StrategyEngine(registry)

    def test_invalid_parameters_and_registry_mutation_are_rejected(self):
        registry = deepcopy(self.engine.registry)
        registry["profiles"] = {"2330": dict(version=1, hypothesis="test", skills={"S01": dict(parameters={"gain_fraction": "NaN"})})}
        with self.assertRaises(ValueError):
            StrategyEngine(registry)
        self.engine.registry["watchlist"].append("2317")
        with self.assertRaisesRegex(ValueError, "RESTART_REQUIRED"):
            self.engine.evaluate(self.input)

    def test_changed_source_requires_restart_even_for_a_new_engine_instance(self):
        changed = dict(self.engine.sources, injected="changed")
        with patch("research.strategy_skills.engine.source_archive", return_value=changed):
            with self.assertRaisesRegex(ValueError, "RESTART_REQUIRED"):
                self.engine.evaluate(self.input)
            with self.assertRaisesRegex(ValueError, "RESTART_REQUIRED"):
                StrategyEngine()

    def test_malformed_numeric_data_is_audited_and_does_not_abort_other_symbols(self):
        registry = deepcopy(self.engine.registry)
        registry["watchlist"].append("2317")
        self.input["observations"][0]["last_price"] = "not-a-price"
        rows = StrategyEngine(registry).evaluate(self.input)["results"]
        self.assertEqual(rows[0]["decision"]["action"], "DATA_ERROR")
        self.assertEqual(rows[1]["decision"]["action"], "BLOCK_ENTRY")

    def test_non_paper_snapshot_and_bad_position_are_rejected(self):
        self.input["mode"] = "LIVE"
        with self.assertRaisesRegex(ValueError, "PAPER"):
            self.engine.evaluate(self.input)
        self.input["mode"] = "PAPER_ONLY"
        self.input["positions"]["2330"]["sellable_quantity"] = 11
        self.assertEqual(self.row()["decision"]["action"], "DATA_ERROR")

    def test_replay_archives_sources_inputs_and_never_overwrites(self):
        parent = CODE_ROOT / "research-runs"
        parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            output = Path(directory) / "run"
            second = deepcopy(self.input)
            second["at"] = (instant(second["at"]) + timedelta(seconds=1)).isoformat()
            summary = observe([self.input, second], output, ablations=True)
            self.assertEqual(summary["observations"], 2)
            self.assertEqual(summary["orders_sent"], 0)
            reports = json.loads((output / "reports.json").read_bytes())
            self.assertEqual(len(reports[0]["ablations"]), 6)
            for name, sha in json.loads((output / "source_manifest.json").read_bytes()).items():
                self.assertEqual(digest((output / "source" / name).read_bytes()), sha)
            with self.assertRaises(FileExistsError):
                observe([self.input], output)
            with self.assertRaisesRegex(ValueError, "ADVANCE_IN_TIME"):
                observe([second, self.input], Path(directory)/"out_of_order")
        with self.assertRaisesRegex(ValueError, "ISOLATED"):
            observe([self.input], CODE_ROOT/"data"/"forbidden-test")

    def test_cli_entrypoint_uses_no_broker_or_production_account_modules(self):
        parent = CODE_ROOT/"research-runs"
        parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            code = ("import sys; from research.strategy_skills.__main__ import main; "
                    "sys.argv=['strategy-skills','demo','--output',sys.argv[1]]; main(); "
                    "assert not any(m == 'config' or m.startswith(('comtypes','execution.','opportunity_flow.')) for m in sys.modules)")
            result = subprocess.run([sys.executable, "-c", code, str(Path(directory)/"demo")], cwd=CODE_ROOT,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_flow_cache_and_quote_freeze_without_invented_turnover(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bars = []
            for b in self.input["bars"]:
                bars.append(dict(symbol=b["symbol"], exchange="TWSE", date=b["date"],
                    **{k:b[k] for k in ("open", "high", "low", "close", "volume")}, turnover_twd=100000,
                    retrieved_at=b["received_at"], source="synthetic", source_sha256=b["source_sha256"]))
            with (root/"bars.csv").open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(bars[0]))
                writer.writeheader(); writer.writerows(bars)
            (root/"sessions.csv").write_text("date\n"+"\n".join(self.input["sessions"])+"\n", encoding="utf-8")
            for name in ("master.json", "rejected.json"):
                (root/name).write_text("[]", encoding="utf-8")
            manifest = dict(symbols=["2330"], files={name:digest((root/name).read_bytes()) for name in
                ("bars.csv", "sessions.csv", "master.json", "rejected.json")})
            (root/"manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            header = {k:deepcopy(v) for k, v in self.input.items() if k not in ("bars", "observations")}
            quote = dict(symbol="2330", source="CAPITAL_SKCOM", quote_status="LIVE", is_trial=False,
                quote_basis="capital_intraday_odd_lot", quote_timestamp=header["at"], received_at=header["at"],
                evidence_id="synthetic-q", last_price="108.2", high="109", limit_up="110", volume=3000,
                volume_unit="shares", raw_stock=dict(nRef=10000, sDecimal=2))
            frozen = freeze_flow(root, header, ["2330"], [quote])
            self.assertEqual(frozen["bars"][-1]["available_at"], bars[-1]["retrieved_at"])
            self.assertEqual(frozen["observations"][0]["reference_price"], "100")
            row = self.row(frozen)
            self.assertEqual(row["decision"]["selected_skill"], "S01")
            self.assertEqual(next(s for s in row["signals"] if s["skill"]=="S03")["status"], "MISSING_DATA")
            quote["is_trial"] = True
            with self.assertRaisesRegex(ValueError, "NONTRIAL"):
                freeze_flow(root, header, ["2330"], [quote])
            (root/"bars.csv").write_text("tampered", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
                freeze_flow(root, header, ["2330"])


if __name__ == "__main__":
    unittest.main()
