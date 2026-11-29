"""Read the existing FLOW daily cache; no account, model or broker connection."""
from copy import deepcopy

from .engine import digest


def freeze_flow(dataset_path, snapshot, watchlist, quotes=None):
    from opportunity_flow.data import load_dataset
    dataset = load_dataset(dataset_path)  # Existing shared dataset lock and hashes.
    result = deepcopy(snapshot)
    if result.get("bars"):
        raise ValueError("DO_NOT_MIX_FLOW_AND_EXTERNAL_DAILY_BARS")
    result["bars"] = []
    for symbol in watchlist:
        if dataset["errors"].get(symbol):
            raise ValueError("FLOW_DATASET_HAS_REJECTED_BARS:" + symbol)
        for b in dataset["grouped"].get(symbol, []):
            # Receipt is a conservative knowledge time, not a historical publication claim.
            result["bars"].append(dict(b, volume_unit="shares", available_at=b["retrieved_at"], received_at=b["retrieved_at"]))
    existing = {q["symbol"] for q in result.get("observations", [])}
    result.setdefault("observations", [])
    seen = set()
    for q in quotes or []:
        symbol = q["symbol"]
        if symbol in seen:
            raise ValueError("DUPLICATE_FLOW_QUOTE")
        seen.add(symbol)
        if symbol not in watchlist or symbol in existing:
            continue
        if q.get("source") != "CAPITAL_SKCOM" or q.get("quote_status") != "LIVE" or q.get("is_trial") is not False or q.get("quote_basis") != "capital_intraday_odd_lot":
            raise ValueError("LIVE_NONTRIAL_CAPITAL_ODDLOT_QUOTE_REQUIRED")
        # nRef and sDecimal are preserved raw SDK fields in the existing collector.
        raw = q.get("raw_stock", {})
        reference = None
        if type(raw.get("nRef")) is int and raw["nRef"] > 0 and type(raw.get("sDecimal")) is int and 0 <= raw["sDecimal"] <= 6:
            from decimal import Decimal
            reference = str(Decimal(raw["nRef"]) / 10**raw["sDecimal"])
        result["observations"].append(dict(symbol=symbol, last_price=q.get("last_price"),
            reference_price=reference, limit_up=q.get("limit_up"), session_high=q.get("high"),
            observed_at=q["quote_timestamp"], available_at=q["received_at"], received_at=q["received_at"],
            source_sha256=digest(q), evidence_id=q["evidence_id"],
            volume_scope="ODDLOT_ONLY", volume_unit=q.get("volume_unit"), volume_shares=q.get("volume")))
    result["flow_dataset_manifest_sha256"] = dataset["manifest_sha256"]
    result["flow_knowledge_time_basis"] = "ACTUAL_RETRIEVAL_NOT_INFERRED_PAST_PUBLICATION"
    return result
