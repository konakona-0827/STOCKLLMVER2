from research.strategy_skills.engine import signal, missing, parameters
from research.trading_skills.market import decimal


def validate(p):
    parameters(p, {"gain_fraction": (0, 1, False)})


def evaluate(f, held, p):
    if not held["quantity"]:
        return signal()
    q = f["observation"]
    if any(q.get(k) is None for k in ("last_price", "reference_price", "limit_up")):
        return missing("last_price", "reference_price", "limit_up")
    gain = q["last_price"] / q["reference_price"] - 1
    hit = gain > decimal(p["gain_fraction"]) and q["last_price"] < q["limit_up"]
    return signal("SELL" if hit else "NONE", gain_fraction=str(gain), limit_up=str(q["limit_up"]))
