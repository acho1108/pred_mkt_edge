"""Polymarket negative-risk (multi-outcome) arbitrage.

For an event whose outcomes are mutually exclusive and exhaustive
(negRisk=true, e.g. "Who wins the nomination?"), exactly one YES token pays
$1. If the sum of best YES asks across all outcomes is below $1, buying one
of each YES is riskless: the basket costs sum(asks) and always pays $1.

Caveat: some neg-risk events are not strictly exhaustive (an unlisted
outcome can win, paying the basket $0) — e.g. "Nobel Peace Prize winner"
lists 20 candidates out of hundreds; its YES asks sum to ~0.63 and that is
not an arb. Exhaustiveness filter: the sum of best YES *bids* must also be
close to $1, i.e. the market itself prices the listed outcomes as covering
(nearly) all probability mass. A real dislocation has asks_sum < 1 < ~bids
neighborhood; a non-exhaustive event has both sums well below 1.
"""
MIN_BID_SUM = 0.97  # exhaustiveness floor
import uuid

from ..data import polymarket as pm
from ..models import Signal


def scan(cfg: dict, events: list[dict], books_cache: dict) -> list[Signal]:
    p = cfg["strategies"]["pm_negrisk_arb"]
    min_edge = p["min_edge"]
    signals: list[Signal] = []

    for ev in events:
        if not ev.get("negRisk"):
            continue
        markets = [m for m in ev.get("markets", []) if pm.is_tradeable(m)]
        if len(markets) < 3:
            continue
        legs = []  # (market, outcome_name, token_id, book)
        ok = True
        for m in markets:
            yes = next(((o, t) for o, t in pm.market_tokens(m) if o.lower() == "yes"), None)
            book = books_cache.get(yes[1]) if yes else None
            if book is None or book.best_ask is None:
                ok = False
                break
            legs.append((m, yes[0], yes[1], book))
        if not ok or not legs:
            continue

        total_ask = sum(b.best_ask for _, _, _, b in legs)
        fees = sum(pm.taker_fee_per_share(m, b.best_ask) for m, _, _, b in legs)
        edge = 1.0 - total_ask - fees
        if edge < min_edge:
            continue
        bid_sum = sum((b.best_bid or 0.0) for _, _, _, b in legs)
        if bid_sum < MIN_BID_SUM:
            continue  # listed outcomes don't cover full probability mass
        group = f"negrisk-{uuid.uuid4().hex[:8]}"
        depth = min(b.asks[0].size for _, _, _, b in legs)
        for m, outcome, tid, book in legs:
            signals.append(
                Signal(
                    strategy="pm_negrisk_arb",
                    venue="polymarket",
                    market_id=m["conditionId"],
                    token_id=tid,
                    market_name=f"{ev.get('title', '?')} :: {m.get('question', '?')}",
                    side="buy",
                    limit_price=book.best_ask,
                    size_usd=depth * book.best_ask,
                    edge=edge,
                    group_id=group,
                    note=f"{len(legs)} outcomes, YES asks sum {total_ask:.3f} + fees {fees:.3f}",
                    fee_rate_bps=int(m.get("takerBaseFee") or 0),
                )
            )
    return signals
