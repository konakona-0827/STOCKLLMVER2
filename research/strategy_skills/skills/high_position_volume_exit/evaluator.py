from research.strategy_skills.engine import signal, missing, parameters
from research.trading_skills.market import decimal


def validate(p):
    parameters(p, {"price_percentile_min": (0, 1, False), "volume_ratio_min": (1, 100, False),
                   "turnover_fraction_min": (0, 1, False)})


def evaluate(f, held, p):
    if "price_percentile_60d" not in f or "average_volume_20d" not in f:
        return missing("60_completed_daily_bars", "last_price")
    if f["price_percentile_60d"] < decimal(p["price_percentile_min"]):
        return signal()
    q = f["observation"]
    if q.get("volume_scope") != "ALL_MARKET_COMMON_SHARES" or q.get("volume_unit") != "shares" or q.get("volume_shares") is None:
        return missing("whole_market_volume_in_shares")
    ratio = q["volume_shares"] / f["average_volume_20d"]
    if ratio < decimal(p["volume_ratio_min"]):
        return signal(volume_ratio=str(ratio))
    if q.get("listed_shares") is None:
        return missing("point_in_time_listed_shares")
    turnover = q["volume_shares"] / q["listed_shares"]
    hit = turnover > decimal(p["turnover_fraction_min"])
    return signal(("FORCE_EXIT" if held["quantity"] else "BLOCK_ENTRY") if hit else "NONE",
                  volume_ratio=str(ratio), turnover_fraction=str(turnover),
                  price_percentile=str(f["price_percentile_60d"]))
