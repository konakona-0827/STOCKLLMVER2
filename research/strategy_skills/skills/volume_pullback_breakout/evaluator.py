from research.strategy_skills.engine import signal, missing, parameters
from research.strategy_skills.features import mean, percentile
from research.trading_skills.market import decimal


def validate(p):
    parameters(p, {"initial_percentile_max": (0, 1, False), "first_rise_min": (0, 1, False),
                   "first_volume_ratio_min": (1, 100, False), "pullback_min": (2, 20, True),
                   "pullback_max": (2, 20, True), "pullback_volume_ratio_max": (0, 1, False),
                   "second_volume_ratio_min": (1, 100, False)})
    if p["pullback_min"] > p["pullback_max"]:
        raise ValueError("INVALID_PULLBACK_RANGE")


def evaluate(f, held, p):
    bars = f["bars"]
    if len(bars) < 60 + p["pullback_max"] + 2:
        return missing("60_day_context_and_breakout_pattern")
    last = bars[-1]
    for duration in range(p["pullback_min"], p["pullback_max"]+1):
        i = len(bars)-duration-2
        first, prior, pullback = bars[i], bars[i-1], bars[i+1:-1]
        base = mean([b["volume"] for b in bars[i-20:i]])
        low_position = percentile(prior["close"], bars[i-60:i]) <= decimal(p["initial_percentile_max"])
        first_rise = first["close"] / prior["close"] - 1 >= decimal(p["first_rise_min"])
        first_volume = first["volume"] / base >= decimal(p["first_volume_ratio_min"])
        # Quantified structure: actual retrace, all bars retain first breakout low.
        retained = min(b["low"] for b in pullback) >= first["low"]
        retraced = min(b["close"] for b in pullback) < first["close"]
        contracted = mean([b["volume"] for b in pullback]) / first["volume"] <= decimal(p["pullback_volume_ratio_max"])
        second = last["close"] > max(b["high"] for b in bars[i:-1]) and last["close"] > last["open"]
        volume = last["volume"] / mean([b["volume"] for b in bars[-21:-1]]) >= decimal(p["second_volume_ratio_min"])
        if all((low_position, first_rise, first_volume, retained, retraced, contracted, second, volume)):
            return signal("BUY", first_breakout_date=first["date"], pullback_sessions=duration,
                          retained_low=str(first["low"]), breakout_close=str(last["close"]))
    return signal()
