"""Synthetic observations for plumbing verification, never historical evidence."""
from datetime import date, timedelta


def snapshot():
    days, day = [], date(2026, 6, 1)
    while len(days) < 91:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    at = days[-1] + "T10:00:00+08:00"
    bars = []
    for i, day in enumerate(days[:-1]):
        price = 90 + i / 10
        bars.append(dict(symbol="2330", date=day, open=price, high=price+.2, low=price-.2,
                         close=price, volume=1000, volume_unit="shares", available_at=day+"T14:00:00+08:00",
                         received_at=day+"T14:00:01+08:00", source_sha256="a"*64))
    return dict(mode="PAPER_ONLY", data_kind="SYNTHETIC_NOT_MARKET_DATA", calendar_verified=True,
                at=at, sessions=days, bars=bars,
                positions={"2330": dict(quantity=10, sellable_quantity=10)},
                observations=[dict(symbol="2330", last_price="108.2", reference_price="100", limit_up="110",
                    session_high="109", volume_shares=3000, volume_scope="ALL_MARKET_COMMON_SHARES", volume_unit="shares",
                    listed_shares=13000, share_capital_source=dict(available_at=at, received_at=at, effective_at=at, source_sha256="b"*64),
                    observed_at=at, available_at=at, received_at=at, source_sha256="c"*64, evidence_id="SYNTHETIC-001")])
