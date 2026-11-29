from research.strategy_skills.engine import signal, missing, parameters


def validate(p):
    parameters(p, {})


def evaluate(f, held, p):
    if "previous_ma10" not in f:
        return missing("21_completed_daily_bars")
    hit = f["previous_ma5"] <= f["previous_ma10"] and f["ma5"] > f["ma10"] and f["ma5"] > f["previous_ma5"]
    return signal("BUY" if hit else "NONE", ma5=str(f["ma5"]), ma10=str(f["ma10"]),
                  previous_ma5=str(f["previous_ma5"]), previous_ma10=str(f["previous_ma10"]))
