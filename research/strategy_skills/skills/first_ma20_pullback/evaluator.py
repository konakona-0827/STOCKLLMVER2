from research.strategy_skills.engine import signal, missing, parameters
from research.strategy_skills.features import ma
from research.trading_skills.market import decimal


def validate(p):
    parameters(p, {"prior_days_above": (1, 30, True), "touch_tolerance": (0, .1, False),
                   "slope_sessions": (1, 20, True)})


def evaluate(f, held, p):
    bars = f["bars"]
    n, slope = p["prior_days_above"], p["slope_sessions"]
    if len(bars) < 20 + max(n, slope):
        return missing("ma20_and_prior_trend_history")
    i = len(bars)-1
    average, tolerance = ma(bars, i, 20), decimal(p["touch_tolerance"])
    rising = average > ma(bars, i-slope, 20)
    # No earlier low within the touch band in the frozen trend window.
    first = all(bars[j]["low"] > ma(bars, j, 20) * (1 + tolerance) for j in range(i-n, i))
    last = bars[-1]
    touch = average * (1-tolerance) <= last["low"] <= average * (1+tolerance)
    rebound = last["close"] >= average and last["close"] > max(last["open"], bars[-2]["close"])
    return signal("BUY" if rising and first and touch and rebound else "NONE",
                  ma20=str(average), rising=rising, first_touch=first, touched=touch, rebound=rebound)
