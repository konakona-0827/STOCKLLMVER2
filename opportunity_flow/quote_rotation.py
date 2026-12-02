"""Per-symbol fair quote scheduling; state records attempts, never order rights."""
from .common import stamp
from .data import validate_quote


class SymbolRotation:
    def __init__(self, symbols, key, saved=None):
        self.symbols = tuple(dict.fromkeys(symbols))
        self.key = key
        self.sequence = 0
        self.attempts = {}
        self.valid_at = {}
        self.selected = []
        self.checked_at = None
        saved = saved if isinstance(saved, dict) else {}
        if saved.get('schema_version') != 2 or saved.get('key') != key:
            return  # Old positional cursors cannot certify per-symbol coverage.
        attempts, valid = saved.get('last_attempt'), saved.get('last_valid_at')
        sequence = saved.get('sequence')
        if (type(sequence) is not int or sequence < 0 or not isinstance(attempts, dict)
                or not isinstance(valid, dict) or any(type(v) is not int or not 0 < v <= sequence
                    for v in attempts.values())):
            return
        try:
            for value in valid.values():stamp(value)
        except (ValueError, TypeError):return
        self.sequence = sequence
        self.attempts = {s:v for s,v in attempts.items() if s in self.symbols}
        self.valid_at = {s:v for s,v in valid.items() if s in self.attempts}

    def select(self, candidates, limit):
        if type(limit) is not int or limit <= 0:raise ValueError('INVALID_QUOTE_BATCH_LIMIT')
        rows = {c['symbol']:c for c in candidates}
        def priority(s):
            c = rows.get(s, {})
            return c.get('state') == 'RESEARCH_READY' or bool((c.get('packet') or {}).get('selected_routes'))
        order = {s:i for i,s in enumerate(self.symbols)}
        oldest = lambda s:(self.attempts.get(s, 0), order[s])
        active = sorted((s for s in self.symbols if priority(s)), key=oldest)
        other = sorted((s for s in self.symbols if not priority(s)), key=oldest)
        if limit == 1:
            return sorted(self.symbols, key=oldest)[:1]
        # Even ten READY plans cannot starve the rest of the universe. Switching
        # between active and exploration does not reset a stock's position.
        reserve = min(4, len(other), limit-1) if active else limit
        chosen = active[:limit-reserve]
        chosen += other[:limit-len(chosen)]
        chosen += [s for s in active if s not in chosen][:limit-len(chosen)]
        return chosen

    def record(self, selected, quotes, at):
        at = stamp(at)
        selected = list(dict.fromkeys(selected))
        if any(s not in self.symbols for s in selected):raise ValueError('QUOTE_ATTEMPT_OUTSIDE_UNIVERSE')
        for symbol in selected:
            self.sequence += 1
            self.attempts[symbol] = self.sequence
            q = quotes.get(symbol) or {}
            _, problem = validate_quote(q, symbol, q.get('exchange'), at, 60)
            if problem is None:self.valid_at[symbol] = at.isoformat()
        self.selected, self.checked_at = selected, at.isoformat()

    def coverage(self, at):
        at = stamp(at)
        return dict(universe_size=len(self.symbols), attempted_symbols=len(self.attempts),
                    valid_seen_symbols=len(self.valid_at), never_attempted=len(self.symbols)-len(self.attempts),
                    checked_at=self.checked_at, order_permission=False)

    def export(self):
        return dict(schema_version=2, key=self.key, sequence=self.sequence,
                    last_attempt=self.attempts, last_valid_at=self.valid_at,
                    selected=self.selected, checked_at=self.checked_at)


def retained_quotes(previous, current, symbols, at):
    """Retain only still-fresh prior observations, bounded to the current universe."""
    allowed = set(symbols)
    result = {}
    for symbol, q in previous.items():
        if symbol not in allowed:continue
        _, problem = validate_quote(q, symbol, q.get('exchange'), stamp(at), 60)
        if problem is None:result[symbol] = q
    result.update({s:q for s,q in current.items() if s in allowed})
    return result
