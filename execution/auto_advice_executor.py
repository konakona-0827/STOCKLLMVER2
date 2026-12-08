from __future__ import annotations

from dataclasses import dataclass,replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import json
import os
import tempfile
import time
from threading import Lock
from typing import Any

_funding_settings_lock = Lock()

from .account_guard import (
    AccountCheckError,
    ai_sellable_qty,
    cash_sellable_qty,
    query_buying_power,
    realtime_cash_qty,
)
from .account_snapshot import (
    ExecutionAccountSnapshot,
    capture_account_snapshot,
)
from .advice_adapter import load_advice_file
from .capital_executor import CapitalOddLotExecutor, SendResult
from .timing import instrument_execution,current_trace,begin_intent,mark,span,observe_fill
from .capital_reply_session import CapitalReplySession, build_live_readonly_session_from_project
from .execution_store import ExecutionStore
from .models import AdviceIntent, Side
from .risk_guard import (
    MarketQuote,
    PositionState,
    RiskConfig,
    RiskRejected,
    build_order_plan,
    quote_map_from_advice_payload,
)


def check_refreshed_buy(quote, order_plan, recommendation, capital_twd,
                        minimum_commission_twd, existing_modeled_risk_twd=0):
    """Re-evaluate an approved BUY at the executable quote immediately before send."""
    from pretrade_policy import minimum_net_return, MIN_REWARD_RISK, MAX_POSITION_RISK
    from trade_economics import evaluate_buy

    buy_plan = recommendation.get('buy_plan')
    if not isinstance(buy_plan, dict):
        raise RiskRejected(f'{order_plan.symbol}: reviewed BUY plan missing')
    setup = recommendation.get('entry_setup') or {}
    try:
        if setup.get('setup_family') == 'COMPLETED_REBOUND_RETEST':
            reclaimed = Decimal(str(setup['recovery_retest']['reclaimed_high']))
            target = Decimal(str(buy_plan['target_price']))
            if (not reclaimed.is_finite() or not target.is_finite()
                    or quote.bid is None or quote.bid < reclaimed or quote.last_price is None
                    or not reclaimed <= quote.last_price < target):
                raise ValueError('BUY_RECOVERY_RETEST_NO_LONGER_VALID')
        economics = evaluate_buy(
            dict(ask=float(quote.ask), bid=float(quote.bid),
                 asset_type=recommendation.get('asset_type'), pricing_policy=recommendation.get('pricing_policy')),
            qty=order_plan.quantity, limit_price=order_plan.limit_price,
            target_price=buy_plan['target_price'],
            invalidation_price=buy_plan['invalidation_price'],
            minimum_commission_twd=minimum_commission_twd)
        net_return = (Decimal(str(economics['estimated_net_upside_twd'])) /
                      Decimal(str(economics['estimated_buy_cost_twd'])))
        reward_risk = Decimal(str(economics['reward_risk_ratio']))
        capital = Decimal(str(capital_twd))
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise RiskRejected(f'{order_plan.symbol}: cannot recheck BUY economics: {exc}') from exc
    from daily_participation import MARKER, probe_allowed
    probe = (MARKER in recommendation.get('warnings', []) and
             probe_allowed('BUY', order_plan.quantity, max(quote.ask, order_plan.limit_price)))
    from opportunity_engine import policy as opportunity_policy
    return_candidate = dict(opportunity_policy=opportunity_policy()) if recommendation.get('entry_setup') else {}
    if ((not probe and (net_return < minimum_net_return(return_candidate) or reward_risk < MIN_REWARD_RISK)) or
            Decimal(str(economics['estimated_net_downside_twd']))+Decimal(str(existing_modeled_risk_twd)) > capital * MAX_POSITION_RISK):
        raise RiskRejected(f'{order_plan.symbol}: refreshed BUY price fails net return, reward/risk or risk budget')
    if recommendation.get('entry_setup'):
        from opportunity_engine import policy
        p=policy()
        hurdle=max(p['minimum_target_net_profit_twd'],p['analysis_cost_budget_twd']*p['minimum_target_profit_to_analysis_cost'])
        if economics['estimated_net_upside_twd']<hurdle:
            raise RiskRejected('BUY_TARGET_PROFIT_BELOW_RESEARCH_BUDGET_HURDLE')
    return economics


def check_setup_allocation(quote, plan, recommendation, capital_twd, ai_qty, config):
    setup=recommendation.get('entry_setup')
    if not setup:
        return Decimal(0)
    from opportunity_engine import policy,existing_position_risk
    fractions=policy()['allocation_capital_fractions']
    if setup.get('tier') not in fractions:
        raise RiskRejected('UNKNOWN_ENTRY_SETUP_TIER')
    capital=Decimal(str(capital_twd))
    basis=recommendation.get('existing_cost_basis') or {}
    unit=max(quote.ask,Decimal(str(basis['average_unit_cost_twd'])) if basis.get('available') else quote.ask)
    allocation=min(Decimal(str(setup['allocation_limit_twd'])),
                   capital*Decimal(str(fractions[setup['tier']]))-unit*ai_qty)
    funding=plan.estimated_value_twd+max(config.min_buy_fee_reserve_twd,
                                       plan.estimated_value_twd*config.buy_cash_buffer_rate)
    if funding>allocation:
        raise RiskRejected('BUY_SETUP_ALLOCATION_EXCEEDED_AFTER_REFRESH')
    return existing_position_risk(dict(paper_position=dict(qty=ai_qty),ai_cost_basis=basis,
        buy_plans=recommendation.get('existing_buy_plans'),asset_type=recommendation.get('asset_type'),
        ask=float(quote.ask),bid=float(quote.bid)),recommendation['buy_plan']['invalidation_price'],config)


@dataclass(frozen=True)
class LiveExecutionConfig:
    enabled: bool = False
    planned_limits_enabled: bool = False
    max_quote_age_seconds: Decimal = Decimal("120")
    min_confidence_pct: Decimal = Decimal("0")
    max_order_twd: Decimal | None = None
    max_buy_qty: int | None = 999
    buy_cash_buffer_rate: Decimal = Decimal("0.01")
    min_available_to_buy_twd: Decimal = Decimal("10000")
    min_buy_fee_reserve_twd: Decimal = Decimal("20")
    minimum_commission_twd: Decimal | None = None
    max_daily_buy_twd: Decimal = Decimal("20000")
    observe_seconds: float = 20.0

    @property
    def economic_minimum_commission_twd(self):
        # Legacy configurations keep their conservative assumption until an
        # explicit commission schedule is supplied. Funding reserve is separate.
        return self.min_buy_fee_reserve_twd if self.minimum_commission_twd is None else self.minimum_commission_twd

    @staticmethod
    def set_daily_buy_limit(path: str | Path, amount_twd: int) -> None:
        """Persist the user-selected daily BUY cap without exposing a partial JSON file."""
        if isinstance(amount_twd, bool) or not isinstance(amount_twd, int) or amount_twd <= 0:
            raise ValueError('單日買進上限須為正整數')
        LiveExecutionConfig._set_funding_amount(path, 'max_daily_buy_twd', amount_twd)

    @staticmethod
    def set_minimum_balance(path: str | Path, amount_twd: int) -> None:
        """Change only the cash reserve, independently of AI capital and daily limits."""
        if isinstance(amount_twd, bool) or not isinstance(amount_twd, int) or amount_twd < 0:
            raise ValueError('最低保留額須為非負整數')
        LiveExecutionConfig._set_funding_amount(path, 'min_available_to_buy_twd', amount_twd)

    @staticmethod
    def _set_funding_amount(path: str | Path, field: str, amount_twd: int) -> None:
        target = Path(path)
        with _funding_settings_lock:
            data = json.loads(target.read_text(encoding='utf-8-sig'))
            data[field] = amount_twd
            temporary = None
            try:
                with tempfile.NamedTemporaryFile('w', encoding='utf-8', newline='\n',
                                                 dir=target.parent, prefix=target.name + '.',
                                                 suffix='.tmp', delete=False) as handle:
                    temporary = Path(handle.name)
                    json.dump(data, handle, ensure_ascii=False, indent=2)
                    handle.write('\n')
                os.replace(temporary, target)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: str | Path) -> "LiveExecutionConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))

        def dec(name, default=None):
            value = data.get(name, default)
            return None if value is None else Decimal(str(value))

        return cls(
            enabled=bool(data.get("enabled", False)),
            planned_limits_enabled=data.get('planned_limits_enabled') is True,
            max_quote_age_seconds=dec("max_quote_age_seconds", 120),
            min_confidence_pct=dec("min_confidence_pct", 0),
            max_order_twd=dec("max_order_twd"),
            max_buy_qty=data.get("max_buy_qty", 999),
            buy_cash_buffer_rate=dec("buy_cash_buffer_rate", "0.01"),
            min_available_to_buy_twd=dec("min_available_to_buy_twd", 10000),
            min_buy_fee_reserve_twd=dec("min_buy_fee_reserve_twd", 20),
            minimum_commission_twd=dec("minimum_commission_twd"),
            max_daily_buy_twd=dec("max_daily_buy_twd", 20000),
            observe_seconds=float(data.get("observe_seconds", 20)),
        )

    def risk_config(self) -> RiskConfig:
        return RiskConfig(
            require_quote_status="LIVE",
            max_quote_age_seconds=self.max_quote_age_seconds,
            min_confidence_pct=self.min_confidence_pct,
            max_order_twd=self.max_order_twd,
            max_buy_qty=self.max_buy_qty,
            require_executable_side_price=True,
            allow_planned_limits=self.planned_limits_enabled,
        )


def _runtime_age(timestamp: str | None) -> Decimal | None:
    if not timestamp:
        return None
    try:
        ts = datetime.fromisoformat(timestamp)
        if ts.tzinfo is None:
            return None
        return Decimal(
            str(max(0.0, (datetime.now(ts.tzinfo) - ts).total_seconds()))
        )
    except Exception:
        return None


def _refresh_quote(intent: AdviceIntent, quote: MarketQuote) -> MarketQuote:
    age = _runtime_age(intent.quote_timestamp)
    return MarketQuote(
        symbol=quote.symbol,
        quote_status=quote.quote_status,
        # A copied age in advice JSON cannot prove freshness at send time.
        # Missing/invalid timestamps must fail the risk guard.
        age_seconds=age,
        last_price=quote.last_price,
        bid=quote.bid,
        ask=quote.ask,
    )


@instrument_execution
def execute_advice_file(
    advice_path: str | Path,
    *,
    project_root: str | Path,
    config_path: str | Path,
    env_path: str | Path | None = None,
    session: CapitalReplySession | None = None,
    account_snapshot: ExecutionAccountSnapshot | None = None,
    execution_db_path: str | Path | None = None,
    stopped=None,
    health_order_test=False,
) -> dict[str, Any]:
    """Execute every BUY/SELL intent in one final advice JSON sequentially.

    One failed action does not stop the others.
    Every broker send gets an immediate SUBMITTED event and then its own cross-check.
    """
    root = Path(project_root)
    config = LiveExecutionConfig.load(config_path)
    if (config.min_available_to_buy_twd < 0 or config.min_buy_fee_reserve_twd < 0
            or config.economic_minimum_commission_twd < 0 or not config.economic_minimum_commission_twd.is_finite()
            or config.max_daily_buy_twd <= 0
            or config.buy_cash_buffer_rate < 0):
        raise ValueError("BUY cash guards must be nonnegative")

    report: dict[str, Any] = {
        "enabled": config.enabled,
        "advice_path": str(advice_path),
        "results": [],
    }
    if stopped is not None and stopped():
        report['status']='USER_STOPPED';return report
    if not config.enabled:
        report["status"] = "DISABLED"
        return report

    payload, intents = load_advice_file(advice_path)
    order_metadata={}
    if health_order_test:
        from .health_order_test import validate
        validate(payload,intents,datetime.now().astimezone())
        order_metadata={k:payload[k] for k in ('requested_outside_session','valid_trading_date')}
        from .ownership import MANUAL_DIAGNOSTIC,RECORD_ONLY
        order_metadata.update(ownership=MANUAL_DIAGNOSTIC,management_policy=RECORD_ONLY)
    agent_mode = payload.get('trading_mode') == 'agent'
    report['trading_mode'] = payload.get('trading_mode', 'llm')
    if intents and payload.get('pretrade_review_status') not in (None, 'VALID'):
        raise ValueError('pretrade review did not approve all trade intents')
    report["trade_intent_count"] = len(intents)

    if not intents:
        report["status"] = "NO_TRADE_ACTION"
        return report

    # A checked, exhausted trading allowance pauses both sides. In particular,
    # BUY allowance does not prevent an otherwise verified risk/profit SELL.
    allowance = payload.get('execution_budget') or {}
    checked_cash = allowance.get('available_cash_twd')
    if (any(x.side == Side.BUY for x in intents) and
            (allowance.get('budget_status') in ('BLOCKED', 'UNVERIFIED')
            or (checked_cash is not None and Decimal(str(checked_cash)) <= 0))):
        reason = 'Checked trading allowance is exhausted or unverified; all trades are paused'
        report.update(status='BLOCKED_BUDGET', block_reason=reason,
                      broker_order_sent=False, execution_attempted=False)
        report['results'] = [dict(decision_id=x.decision_id, run_id=x.run_id, symbol=x.symbol,
            side=x.side.value, status='SKIPPED_CHECK_FAILED', reason=reason,
            broker_order_sent=False, crosscheck_performed=False) for x in intents]
        return report

    quotes = quote_map_from_advice_payload(payload)
    store = ExecutionStore(Path(execution_db_path) if execution_db_path else
                           root / "data" / "execution" / "live_execution.sqlite3",
                           must_exist=True)

    if session is None:
        session = build_live_readonly_session_from_project(root, env_path=env_path)
        session.connect()
    elif not session.connected:
        session.connect()

    broker = CapitalOddLotExecutor(session)
    risk_cfg = config.risk_config()
    if health_order_test:risk_cfg=replace(risk_cfg,allow_health_order_test=True)

    # One broker account snapshot for this final advice batch.
    # If a caller (e.g. synthetic test) already performed the precheck,
    # reuse that exact snapshot instead of immediately querying the broker again.
    need_buying_power = any(x.side == Side.BUY for x in intents)
    need_inventory = any(x.side == Side.SELL for x in intents)

    if account_snapshot is None:
        account_snapshot = capture_account_snapshot(
            session,
            need_buying_power=need_buying_power,
            need_inventory=need_inventory,
        )

    report["account_snapshot"] = {
        "captured_at": account_snapshot.captured_at,
        "buying_power_available": account_snapshot.has_buying_power,
        "inventory_available": account_snapshot.has_inventory,
        "buying_power_error": account_snapshot.buying_power_error,
        "inventory_error": account_snapshot.inventory_error,
    }

    initial_buying_power = (
        account_snapshot.buying_power.available_to_buy_twd
        if account_snapshot.buying_power is not None
        else None
    )

    buy_intents = [intent for intent in intents if intent.side == Side.BUY
                   and store.ai_trading_enabled(intent.symbol)]
    effective_cycle_budget = Decimal('0')
    formal_db = root / 'data' / 'execution' / 'live_execution.sqlite3'
    if buy_intents and store.path.resolve() == formal_db.resolve():
        # Recheck the exact broker events on the COM-owning execution thread.
        # The analysis budget may have aged while the AI was responding.
        from .health_monitor import (
            persist_refresh_snapshot,
            reconcile_confirmed_broker_events, run_health_check,
        )
        health = run_health_check(root, session=session)
        updates = reconcile_confirmed_broker_events(root, health)
        if updates['updated']:
            time.sleep(2)
            health = run_health_check(root, session=session)
        if updates['errors']:
            health['errors'].extend('broker reconciliation: ' + x['reason']
                                    for x in updates['errors'])
            health['status'] = 'ERROR'
        live_snapshot = persist_refresh_snapshot(root, health)
        current_limit = Decimal(str(live_snapshot.get('current_buy_budget_twd') or 0))
        if health_order_test:
            # This explicit manual order uses account cash, never AI allocation or daily allowance.
            cash=Decimal(str(live_snapshot.get('broker_balance_twd') or 0))
            pending=Decimal(str(live_snapshot.get('account_pending_buy_reserve_twd',live_snapshot.get('pending_buy_reserve_twd')) or 0))
            current_limit=(max(Decimal(0),cash-config.min_available_to_buy_twd-pending)
                if live_snapshot.get('broker_inventory_verified') is True and not live_snapshot.get('errors') else Decimal(0))
        budget_payload = payload.get('execution_budget') or {}
        old_limit = Decimal(str(budget_payload.get('available_cash_twd') or 0))
        budget_payload['available_cash_twd'] = str(min(old_limit, current_limit))
        payload['execution_budget'] = budget_payload
        report['live_budget_recheck'] = dict(
            checked_at=live_snapshot.get('checked_at'),
            status=live_snapshot.get('budget_status'),
            buy_block_reasons=live_snapshot.get('buy_block_reasons'),
            original_budget_twd=str(old_limit),
            current_budget_twd=str(current_limit),
            effective_budget_twd=budget_payload['available_cash_twd'])
    if buy_intents:
        budget_payload = payload.get('execution_budget') or payload.get('paper_simulation') or {}
        cycle_budget_raw = budget_payload.get('available_cash_twd')
        daily_reserved_before = store.daily_reserved_buy_twd()
        daily_remaining = Decimal(100) if health_order_test else max(Decimal('0'), config.max_daily_buy_twd-daily_reserved_before)
        broker_remaining = (max(Decimal('0'), initial_buying_power-config.min_available_to_buy_twd)
                            if initial_buying_power is not None else Decimal('0'))
        planned_buy_twd = Decimal('0')
        if cycle_budget_raw is not None:
            cycle_budget = Decimal(str(cycle_budget_raw))
            for intent in buy_intents:
                quote = quotes.get(intent.symbol)
                if quote is None:
                    continue
                try:
                    plan = build_order_plan(intent, quote=_refresh_quote(intent, quote), config=risk_cfg)
                except Exception:
                    # A rejected/stale quote cannot produce an order and is
                    # still reported by the normal per-intent guard below.
                    continue
                fee_reserve = max(plan.estimated_value_twd*config.buy_cash_buffer_rate,
                                  config.min_buy_fee_reserve_twd)
                planned_buy_twd += plan.estimated_value_twd+fee_reserve
            effective_cycle_budget = min(cycle_budget, broker_remaining, daily_remaining)
        else:
            cycle_budget = Decimal('0')
        report['budget_preflight'] = {
            'cycle_budget_twd':str(cycle_budget),
            'broker_remaining_after_minimum_twd':str(broker_remaining),
            'daily_reserved_before_twd':str(daily_reserved_before),
            'daily_remaining_twd':str(daily_remaining),
            'effective_cycle_budget_twd':str(effective_cycle_budget),
            'planned_buy_twd_with_reserve':str(planned_buy_twd),
        }
        if cycle_budget_raw is None or planned_buy_twd > effective_cycle_budget:
            reason = ('missing checked per-round BUY budget' if cycle_budget_raw is None else
                      f'planned BUY total {planned_buy_twd} exceeds current round limit '
                      f'{effective_cycle_budget}; no orders in this round were sent')
            report.update(status='BLOCKED_BUDGET', block_reason=reason)
            report['results'] = [dict(
                decision_id=x.decision_id, run_id=x.run_id, symbol=x.symbol,
                side=x.side.value, status='SKIPPED_CHECK_FAILED', reason=reason,
                broker_order_sent=False, crosscheck_performed=False,
            ) for x in intents]
            return report

    buy_intents = [intent for intent in intents if intent.side == Side.BUY
                   and store.ai_trading_enabled(intent.symbol)]
    if buy_intents:
        budget_payload = payload.get("execution_budget") or payload.get("paper_simulation") or {}
        cycle_budget_raw = budget_payload.get("available_cash_twd")
        daily_reserved_before = store.daily_reserved_buy_twd()
        daily_remaining = Decimal(100) if health_order_test else max(Decimal("0"), config.max_daily_buy_twd-daily_reserved_before)
        broker_remaining = (max(Decimal("0"), initial_buying_power-config.min_available_to_buy_twd)
                            if initial_buying_power is not None else Decimal("0"))
        if cycle_budget_raw is None:
            cycle_budget = Decimal("0")
            budget_failure = "analysis did not provide a checked per-round BUY budget"
        else:
            cycle_budget = Decimal(str(cycle_budget_raw))
            budget_failure = None
        effective_cycle_budget = min(cycle_budget, broker_remaining, daily_remaining)
        planned_buy_twd = Decimal("0")
        unplannable_buys = []
        for intent in buy_intents:
            quote = quotes.get(intent.symbol)
            if quote is None:
                unplannable_buys.append(intent.symbol)
                continue
            try:
                plan = build_order_plan(intent, quote=_refresh_quote(intent, quote), config=risk_cfg)
            except Exception:
                # Per-order quote/risk failures remain safely blocked by the
                # normal execution loop; they cannot increase planned spend.
                continue
            fee_reserve = max(plan.estimated_value_twd*config.buy_cash_buffer_rate,
                              config.min_buy_fee_reserve_twd)
            planned_buy_twd += plan.estimated_value_twd+fee_reserve
        report["budget_preflight"] = {
            "cycle_budget_twd": str(cycle_budget),
            "broker_remaining_after_minimum_twd": str(broker_remaining),
            "daily_reserved_before_twd": str(daily_reserved_before),
            "daily_remaining_twd": str(daily_remaining),
            "effective_cycle_budget_twd": str(effective_cycle_budget),
            "planned_buy_twd_with_reserve": str(planned_buy_twd),
            "unplannable_buy_symbols": unplannable_buys,
        }
        if agent_mode:
            # Both amounts were calculated by existing Python account/order code.
            if planned_buy_twd > effective_cycle_budget:
                budget_failure = 'AGENT_BUY_TOTAL_EXCEEDS_REMAINING_BUDGET'
            report['agent_budget_check'] = dict(status='BLOCKED' if budget_failure else 'PASS',
                required_twd=str(planned_buy_twd),available_twd=str(effective_cycle_budget))
        if budget_failure or planned_buy_twd > effective_cycle_budget:
            reason = budget_failure or (
                f"planned BUY total {planned_buy_twd} exceeds current round limit "
                f"{effective_cycle_budget}; no orders in this round were sent"
            )
            report.update(status="BLOCKED_BUDGET", block_reason=reason)
            report["results"] = [dict(
                decision_id=x.decision_id, run_id=x.run_id, symbol=x.symbol,
                side=x.side.value, status="SKIPPED_CHECK_FAILED",
                reason=reason, broker_order_sent=False, crosscheck_performed=False,
            ) for x in intents]
            return report

    initial_sellable: dict[str, int] = {}
    inventory = account_snapshot.inventory or ()
    for intent in intents:
        if intent.side == Side.SELL:
            initial_sellable[intent.symbol] = cash_sellable_qty(
                inventory,
                intent.symbol,
            )

    reserved_buy_twd = Decimal("0")
    reserved_sell_qty: dict[str, int] = {}
    recommendation_map = {row['symbol']: row for row in payload.get('recommendations', [])}

    for intent in intents:
        item: dict[str, Any] = {
            "trading_mode": payload.get('trading_mode', 'llm'),
            "decision_id": intent.decision_id,
            "run_id": intent.run_id,
            "symbol": intent.symbol,
            "side": intent.side.value,
            "broker_order_sent": False,
            "crosscheck_performed": False,
        }
        begin_intent(intent.decision_id,intent.symbol,intent.side.value)
        item.update(order_metadata)
        trace=current_trace()
        item['timing_ref']=dict(trace_id=trace.id,record_path=str(trace.path)) if trace is not None else None
        mark('intent_started')
        item['analysis_reason']=recommendation_map[intent.symbol].get('reason')
        item['analysis_source']=recommendation_map[intent.symbol].get('analysis_source')
        item['order_management']=recommendation_map[intent.symbol].get('order_management')
        item['flow_exit_contract']=recommendation_map[intent.symbol].get('flow_exit_contract')
        if intent.side == Side.BUY:
            item['buy_plan'] = recommendation_map.get(intent.symbol, {}).get('buy_plan')

        if not store.claim(
            intent.decision_id,
            intent.run_id,
            intent.symbol,
            intent.side.value,
            **({'detail':dict(order_metadata,quantity=1,limit_price='80',send_attempted=False,
                required_twd_with_buffer=str(Decimal(80)+max(config.min_buy_fee_reserve_twd,Decimal(80)*config.buy_cash_buffer_rate)))} if health_order_test else {}),
        ):
            item.update(
                status="SKIPPED_DUPLICATE",
                reason="decision_id already attempted",
            )
            report["results"].append(item)
            continue

        try:
            if not store.ai_trading_enabled(intent.symbol):
                raise RiskRejected(f"{intent.symbol}: AI trading disabled by Dashboard (configured shares = 0)")
            with span('intent_session_ready'):health = session.ensure_ready()
            item["session_health"] = {
                "ready": health.ready,
                "reply_state": health.reply_state,
                "reply_connected": health.reply_connected,
                "action": health.action,
            }

            quote = quotes.get(intent.symbol)
            if quote is None:
                raise RiskRejected(f"{intent.symbol}: no market quote")
            quote = _refresh_quote(intent, quote)

            if (intent.symbol in store.pending_reconciliation_symbols(
                        exclude_decision_id=intent.decision_id)):
                raise AccountCheckError(
                    f"{intent.symbol}: earlier order may have late fills; "
                    "reconcile confirmed fills before another AI SELL"
                )

            existing = store.get_ai_qty(intent.symbol)
            flow_expected=recommendation_map[intent.symbol].get('flow_expected_ai_qty')
            if flow_expected is not None and (existing or 0)!=flow_expected:
                raise RiskRejected('FLOW_POSITION_CHANGED_AFTER_REVIEW')
            if existing is None:
                # Advice may contain a user-entered, stale AI quantity. Only
                # bootstrap a pre-existing SELL holding when the independent
                # broker snapshot has at least that many cash shares. A BUY
                # starts from zero and adds only confirmed fills.
                seed_qty = 0
                if intent.side == Side.SELL:
                    if account_snapshot.inventory is None:
                        raise AccountCheckError("inventory unavailable for AI position bootstrap")
                    seed_qty = int(intent.ai_managed_qty or 0)
                    broker_qty = realtime_cash_qty(account_snapshot.inventory,
                                                   intent.symbol)
                    if seed_qty > broker_qty:
                        raise AccountCheckError(
                            f"{intent.symbol}: unverified AI seed {seed_qty} "
                            f"exceeds broker cash inventory {broker_qty}"
                        )
                ai_qty = store.bootstrap_ai_qty(
                    intent.symbol,
                    seed_qty,
                )
            else:
                ai_qty = existing
            if intent.side == Side.SELL and account_snapshot.inventory is not None:
                broker_qty = realtime_cash_qty(account_snapshot.inventory,
                                               intent.symbol)
                if ai_qty > broker_qty:
                    raise AccountCheckError(
                        f"{intent.symbol}: AI ledger {ai_qty} exceeds "
                        f"broker cash inventory {broker_qty}; reconcile first"
                    )

            position = PositionState(
                symbol=intent.symbol,
                user_qty=0,
                ai_managed_qty=ai_qty,
            )

            plan = build_order_plan(
                intent,
                quote=quote,
                position=position if intent.side == Side.SELL else None,
                config=risk_cfg,
            )
            flow_plan=recommendation_map[intent.symbol].get('flow_plan')
            if intent.side==Side.BUY and flow_plan:
                if plan.limit_price>Decimal(str(flow_plan['limit_cap'])) or plan.quantity!=flow_plan['quantity']:
                    raise RiskRejected('FLOW_REVIEWED_PRICE_OR_QUANTITY_CHANGED')

            if intent.side == Side.BUY and payload.get('pretrade_review_status') == 'VALID':
                existing_risk=check_setup_allocation(quote,plan,recommendation_map[intent.symbol],
                                       budget_payload.get('strategy_cap_twd'),ai_qty,config)
                check_refreshed_buy(quote, plan, recommendation_map[intent.symbol],
                                    budget_payload.get('strategy_cap_twd'),
                                    config.economic_minimum_commission_twd,existing_risk)

            if intent.pricing_policy == 'PLANNED_LIMIT':
                if payload.get('pretrade_review_status') != 'VALID':
                    raise RiskRejected('PLANNED_ENTRY_REQUIRES_VALID_REVIEW')
                if intent.side == Side.BUY:
                    from .planned_entry import verify
                    verify(intent, recommendation_map[intent.symbol], quote, datetime.now().astimezone())
                    item.update(pricing_policy='PLANNED_LIMIT', entry_plan=recommendation_map[intent.symbol]['entry_plan'])
                else:
                    from .planned_exit import verify
                    verify(intent,recommendation_map[intent.symbol],quote,datetime.now().astimezone(),
                           config.economic_minimum_commission_twd)
                    item.update(pricing_policy='PLANNED_LIMIT',exit_plan=recommendation_map[intent.symbol]['exit_plan'])

            reserved_this_order_twd = Decimal("0")

            if intent.side == Side.BUY:
                fee_reserve = max(
                    plan.estimated_value_twd * config.buy_cash_buffer_rate,
                    config.min_buy_fee_reserve_twd,
                )
                required = plan.estimated_value_twd + fee_reserve
                if initial_buying_power is None:
                    raise AccountCheckError(
                        "buying power unavailable: "
                        + (account_snapshot.buying_power_error or "unknown query failure")
                    )

                # Re-read broker buying power for every BUY. The local
                # reservation remains authoritative if broker balance updates
                # lag behind accepted orders; the smaller value wins.
                with span('fresh_buy_balance_check'):fresh_buying_power = query_buying_power(session)
                fresh_available = fresh_buying_power.available_to_buy_twd
                if fresh_available is None:
                    raise AccountCheckError("fresh broker buying power is unavailable")
                if (not health_order_test and budget_payload.get('strategy_cap_twd') is not None
                        and fresh_buying_power.balance_twd is None):
                    raise AccountCheckError('fresh broker account balance is unavailable')
                # A reserve edited while research/review was running also
                # applies to this BUY, without waiting for another scan cycle.
                current_buy_config = LiveExecutionConfig.load(config_path)
                effective_available = min(
                    initial_buying_power - reserved_buy_twd,
                    fresh_available,
                )

                item["verified_buying_power_twd"] = str(initial_buying_power)
                item["fresh_broker_buying_power_twd"] = str(fresh_available)
                item["batch_reserved_buy_twd_before"] = str(reserved_buy_twd)
                item["effective_buying_power_twd"] = str(effective_available)
                item["required_twd_with_buffer"] = str(required)
                item["fee_reserve_twd"] = str(fee_reserve)
                item["min_available_to_buy_twd"] = str(current_buy_config.min_available_to_buy_twd)
                daily_reserved = store.daily_reserved_buy_twd()
                current_daily_limit = current_buy_config.max_daily_buy_twd
                item["daily_reserved_buy_twd_before"] = str(daily_reserved)
                item["max_daily_buy_twd"] = str(current_daily_limit)

                if not health_order_test and daily_reserved + required > current_daily_limit:
                    raise AccountCheckError(
                        f"daily BUY cap: reserved={daily_reserved}, "
                        f"required={required}, max={current_daily_limit}"
                    )

                if reserved_buy_twd + required > effective_cycle_budget:
                    raise AccountCheckError(
                        f"round BUY budget: reserved={reserved_buy_twd}, "
                        f"required={required}, limit={effective_cycle_budget}"
                    )

                if reserved_buy_twd + required > effective_cycle_budget:
                    raise AccountCheckError(
                        f"round BUY budget: reserved={reserved_buy_twd}, "
                        f"required={required}, limit={effective_cycle_budget}"
                    )

                if effective_available - required < current_buy_config.min_available_to_buy_twd:
                    raise AccountCheckError(
                        f"BUY would cross minimum broker buying power: "
                        f"effective_available={effective_available}, "
                        f"required_with_buffer={required}, "
                        f"minimum={current_buy_config.min_available_to_buy_twd}"
                    )
                reserved_this_order_twd = required

            else:
                if account_snapshot.inventory is None:
                    raise AccountCheckError(
                        "inventory unavailable: "
                        + (account_snapshot.inventory_error or "unknown query failure")
                    )

                broker_initial = initial_sellable.get(intent.symbol, 0)
                broker_cash = realtime_cash_qty(account_snapshot.inventory, intent.symbol)
                ai_initial = ai_sellable_qty(broker_cash, broker_initial, ai_qty)
                already_reserved = reserved_sell_qty.get(intent.symbol, 0)
                effective_sellable = max(0, ai_initial - already_reserved)

                item["broker_sellable_qty_snapshot"] = broker_initial
                item["broker_cash_qty_snapshot"] = broker_cash
                item["ai_sellable_qty_snapshot"] = ai_initial
                item["batch_reserved_sell_qty_before"] = already_reserved
                item["effective_ai_sellable_qty"] = effective_sellable
                item["ai_managed_qty"] = ai_qty

                if effective_sellable <= 0:
                    raise AccountCheckError(
                        f"{intent.symbol}: target stock not found as available "
                        f"sellable cash inventory in this batch"
                    )
                if effective_sellable < plan.quantity:
                    raise AccountCheckError(
                        f"{intent.symbol}: effective AI sellable qty "
                        f"{effective_sellable} < requested {plan.quantity}"
                    )

            if stopped is not None and stopped():raise RiskRejected('USER_STOPPED_BEFORE_SEND')
            broker.stopped=stopped

            def on_submitted(sent: SendResult) -> None:
                item["broker_order_sent"] = True
                item["send_return_code"] = sent.return_code
                item["seq13"] = sent.seq13
                mark('broker_submission_persist_started',broker_seq13=sent.seq13)
                store.mark_submitted(
                    intent.decision_id,
                    {
                        "symbol": intent.symbol,
                        "side": intent.side.value,
                        "quantity": plan.quantity,
                        "limit_price": str(plan.limit_price),
                        "required_twd_with_buffer": str(reserved_this_order_twd),
                        "return_code": sent.return_code,
                        "seq13": sent.seq13,
                        "time_in_force": "ROD",
                        "market_session": "INTRADAY_ODD_LOT",
                        "submitted_at": item["submitted_at"],
                        "buy_plan": item.get("buy_plan"),
                        "order_management": item.get('order_management'),
                        "flow_exit_contract": item.get('flow_exit_contract'),
                        "analysis_reason":item.get('analysis_reason'),
                        "analysis_source":item.get('analysis_source'),
                        "pricing_policy": item.get('pricing_policy', 'AT_QUOTE'),
                        "entry_plan": item.get('entry_plan'),
                        "exit_plan": item.get('exit_plan'),
                        "timing_ref": item.get('timing_ref'),
                        **order_metadata,
                    },
                )
                mark('broker_submission_persist_finished')

            item.update(time_in_force="ROD", market_session="INTRADAY_ODD_LOT",
                        submitted_at=datetime.now().astimezone().isoformat())
            from .order_lifecycle import validate_replacement_before_send
            validate_replacement_before_send(store,intent.decision_id,plan.symbol,plan.side.value,
                                             plan.quantity,item.get('order_management'))
            store.mark_send_pending(intent.decision_id, {
                "symbol": plan.symbol, "side": plan.side.value,
                "quantity": plan.quantity, "limit_price": str(plan.limit_price),
                "required_twd_with_buffer": str(reserved_this_order_twd),
                "time_in_force": "ROD", "market_session": "INTRADAY_ODD_LOT",
                "submitted_at": item["submitted_at"],
                "buy_plan": item.get("buy_plan"),
                "order_management": item.get('order_management'),
                "flow_exit_contract": item.get('flow_exit_contract'),
                "analysis_reason":item.get('analysis_reason'),
                "analysis_source":item.get('analysis_source'),
                "pricing_policy": item.get('pricing_policy', 'AT_QUOTE'),
                "entry_plan": item.get('entry_plan'),
                "timing_ref": item.get('timing_ref'),
                **order_metadata,
            }, daily_limit_twd=(LiveExecutionConfig.load(config_path).max_daily_buy_twd
                                if intent.side == Side.BUY and not health_order_test else None))
            item["send_attempted"] = True
            mark('send_boundary',quote_timestamp=None if quote.quote_status=='USER_FIXED_LIMIT' else intent.quote_timestamp,
                 user_authorization_timestamp=intent.quote_timestamp if quote.quote_status=='USER_FIXED_LIMIT' else None,
                 bid=str(quote.bid),ask=str(quote.ask),
                 quantity=plan.quantity,limit_price=str(plan.limit_price))
            result = broker.send_limit_order(
                symbol=plan.symbol,
                side=plan.side,
                quantity=plan.quantity,
                price=plan.limit_price,
                observe_seconds=config.observe_seconds,
                on_submitted=on_submitted,
            )

            item.update(
                status=result.status.value,
                quantity=result.quantity,
                limit_price=str(result.price),
                send_return_code=result.send_return_code,
                seq13=result.seq13,
                filled_quantity=result.filled_quantity,
                broker_order_sent=result.broker_order_sent,
                send_attempted=result.send_attempted,
                crosscheck_performed=result.crosscheck_performed,
                crosscheck_status=result.crosscheck.status.value,
                accepted_event_count=len(result.crosscheck.accepted_rows),
                deal_event_count=len(result.crosscheck.fill_rows),
                cancel_event_count=len(result.crosscheck.cancel_rows),
                used_fallback=result.crosscheck.used_fallback,
                automatic_retry=False,
            )
            observe_fill(result,quote,intent.side)

            # Reserve the submitted quantity/value for the rest of this batch
            # even when final observation is ambiguous. This is deliberately
            # conservative and prevents duplicate spending/selling.
            if result.send_attempted and result.send_return_code in (0, None):
                if intent.side == Side.BUY:
                    reserved_buy_twd += reserved_this_order_twd
                else:
                    reserved_sell_qty[intent.symbol] = (
                        reserved_sell_qty.get(intent.symbol, 0)
                        + plan.quantity
                    )

            if result.changes_position:
                with span('ledger_fill_write'):
                    new_ai_qty = store.finish_with_fill(
                        intent.decision_id, result.status.value, item,
                        result.symbol, result.side, result.filled_quantity,
                    )
                item["ai_managed_qty_after_fill"] = new_ai_qty
            else:
                with span('ledger_status_write'):store.finish(intent.decision_id, result.status.value, item)

        except (RiskRejected, AccountCheckError) as exc:
            item.update(
                status="SKIPPED_CHECK_FAILED",
                reason=str(exc),
                broker_order_sent=False,
                crosscheck_performed=False,
            )
            store.finish(
                intent.decision_id,
                "SKIPPED_CHECK_FAILED",
                item,
            )

        except Exception as exc:
            uncertain = bool(item.get("send_attempted"))
            item.update(
                status="UNCONFIRMED" if uncertain else "FAILED",
                reason=f"{type(exc).__name__}: {exc}",
                automatic_retry=False,
            )
            if uncertain and not item.get("broker_order_sent"):
                item["broker_order_sent"] = None
            try:
                store.finish(intent.decision_id, item["status"], item)
            except Exception:
                # Keep the durable SEND_PENDING/SUBMITTED marker for manual
                # reconciliation if the database is unavailable.
                pass

        report["results"].append(item)
        mark('intent_finished',status=item['status'])

    report["processed_count"] = len(report["results"])
    report["status"] = "COMPLETE"
    return report
