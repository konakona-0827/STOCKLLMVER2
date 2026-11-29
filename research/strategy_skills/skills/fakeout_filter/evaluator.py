from research.strategy_skills.engine import signal, missing, parameters


def validate(p):
    parameters(p, {})


def evaluate(f, held, p):
    if "resistance_20d" not in f:
        return missing("21_completed_daily_bars")
    last, q = f["bars"][-1], f["observation"]
    failed_daily = last["high"] > f["prior_resistance_20d"] and last["close"] <= f["prior_resistance_20d"]
    # During the next session, use actual observed high/last, never final daily OHLC.
    failed_intraday = (q.get("session_high") is not None and q.get("last_price") is not None and
                       q["session_high"] > f["resistance_20d"] and q["last_price"] <= f["resistance_20d"])
    return signal("BLOCK_ENTRY" if failed_daily or failed_intraday else "NONE",
                  failed_daily=failed_daily, failed_intraday=failed_intraday)
