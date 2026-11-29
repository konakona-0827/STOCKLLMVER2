"""Point-in-time features from completed daily bars and explicit observations."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re

from research.trading_skills.market import decimal, instant

TAIPEI = timezone(timedelta(hours=8))


def source(row, at):
    if not re.fullmatch(r"[a-fA-F0-9]{64}", row.get("source_sha256", "")):
        raise ValueError("SOURCE_SHA256_REQUIRED")
    available, received = instant(row["available_at"]), instant(row["received_at"])
    if not available <= received <= at:
        raise ValueError("UNAVAILABLE_OR_FUTURE_SOURCE")


def history(rows, symbol, at, sessions):
    """Future/incomplete bars cannot change today's features; known gaps reject."""
    result, seen = [], set()
    for row in rows:
        if row["symbol"] != symbol:
            continue
        end = datetime.fromisoformat(row["date"] + "T13:30:00").replace(tzinfo=TAIPEI)
        if end > at:
            continue
        if instant(row["available_at"]) > at or instant(row["received_at"]) > at:
            continue
        source(row, at)
        day = row["date"]
        if day in seen or day not in sessions:
            raise ValueError("DUPLICATE_OR_UNVERIFIED_BAR")
        seen.add(day)
        if instant(row["available_at"]) < end:
            raise ValueError("BAR_AVAILABLE_BEFORE_CLOSE")
        b = dict(row)
        for key in ("open", "high", "low", "close"):
            b[key] = decimal(row[key])
        if not 0 < b["low"] <= min(b["open"], b["close"]) <= max(b["open"], b["close"]) <= b["high"]:
            raise ValueError("INVALID_OHLC")
        if type(b["volume"]) is not int or b["volume"] <= 0 or b.get("volume_unit") != "shares":
            raise ValueError("POSITIVE_VOLUME_IN_SHARES_REQUIRED")
        result.append(b)
    result.sort(key=lambda b: b["date"])
    expected = [d for d in sessions if datetime.fromisoformat(d + "T13:30:00").replace(tzinfo=TAIPEI) <= at]
    if result and (result[-1]["date"] != expected[-1] or
                   [b["date"] for b in result] != expected[-len(result):]):
        raise ValueError("STALE_OR_GAPPED_HISTORY")
    return result


def observation(row, symbol, at, max_age):
    if row is None:
        return {}
    if row["symbol"] != symbol or not row.get("evidence_id"):
        raise ValueError("OBSERVATION_IDENTITY_REQUIRED")
    source(row, at)
    observed = instant(row["observed_at"])
    if not observed <= instant(row["available_at"]):
        raise ValueError("INVALID_OBSERVATION_TIME")
    if observed.astimezone(TAIPEI).date() != at.astimezone(TAIPEI).date() or not 0 <= (at - observed).total_seconds() <= max_age:
        raise ValueError("STALE_OR_FUTURE_OBSERVATION")
    result = dict(row)
    for key in ("last_price", "reference_price", "limit_up", "session_high", "volume_shares"):
        if row.get(key) is not None:
            result[key] = decimal(row[key])
            if result[key] <= 0:
                raise ValueError("NONPOSITIVE_OBSERVATION")
            if key == "volume_shares" and result[key] != result[key].to_integral_value():
                raise ValueError("INTEGER_VOLUME_IN_SHARES_REQUIRED")
    if result.get("session_high") is not None and result.get("last_price") is not None and result["session_high"] < result["last_price"]:
        raise ValueError("INVALID_SESSION_HIGH")
    if result.get("limit_up") is not None and result.get("last_price") is not None and result["last_price"] > result["limit_up"]:
        raise ValueError("PRICE_ABOVE_REPORTED_LIMIT")
    if row.get("listed_shares") is not None:
        if type(row["listed_shares"]) is not int or row["listed_shares"] <= 0:
            raise ValueError("LISTED_SHARES_REQUIRED")
        source(row["share_capital_source"], at)
        if instant(row["share_capital_source"]["effective_at"]) > at:
            raise ValueError("FUTURE_SHARE_CAPITAL")
    return result


def mean(values):
    return sum(values, Decimal(0)) / len(values)


def ma(bars, end, window):
    return mean([b["close"] for b in bars[end-window+1:end+1]])


def percentile(price, bars):
    # Empirical CDF: ties count at or below, including constant-price histories.
    return Decimal(sum(b["close"] <= price for b in bars)) / len(bars)


def build(bars, obs):
    f = dict(observation=obs, bars=bars)
    observed_day = instant(obs["observed_at"]).astimezone(TAIPEI).date().isoformat() if obs else None
    context = [b for b in bars if observed_day is None or b["date"] < observed_day]
    if len(bars) >= 21:
        i = len(bars)-1
        f.update(ma5=ma(bars, i, 5), ma10=ma(bars, i, 10),
                 previous_ma5=ma(bars, i-1, 5), previous_ma10=ma(bars, i-1, 10),
                 resistance_20d=max(b["high"] for b in context[-20:]) if len(context) >= 20 else max(b["high"] for b in bars[-20:]),
                 prior_resistance_20d=max(b["high"] for b in bars[-21:-1]))
    if len(context) >= 20:
        f["average_volume_20d"] = mean([b["volume"] for b in context[-20:]])
    if len(context) >= 60 and obs.get("last_price") is not None:
        f["price_percentile_60d"] = percentile(obs["last_price"], context[-60:])
    return f
