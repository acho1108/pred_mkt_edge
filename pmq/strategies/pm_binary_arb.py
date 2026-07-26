"""Polymarket intra-market arbitrage.

In a binary market the YES and NO tokens each pay $1 on their outcome, so
YES_ask + NO_ask < $1 is a riskless basket: buy both, collect $1 at
resolution regardless of outcome. Dislocations appear in thin or fast-moving
books. Polymarket currently charges no trading fee; min_edge covers the
residual (slippage while both legs fill).
"""
import uuid

from ..data import polymarket as pm
from ..models import Signal


def scan(cfg: dict, events: list[dict], books_cache: dict) -> list[Signal]:
    p = cfg["strategies"]["pm_binary_arb"]
    min_edge = p["min_edge"]
    min_liq = cfg["risk"]["min_market_liquidity_usd"]
    signals: list[Signal] = []

    for ev in events:
        for m in ev.get("markets", []):
            if not pm.is_tradeable(m) or float(m.get("liquidity") or 0) < min_liq:
                continue
            tokens = pm.market_tokens(m)
            if len(tokens) != 2:
                continue
            books = [books_cache.get(tid) for _, tid in tokens]
            if any(b is None or b.best_ask is None for b in books):
                continue
            total_ask = sum(b.best_ask for b in books)
            fees = sum(pm.taker_fee_per_share(m, b.best_ask) for b in books)
            edge = 1.0 - total_ask - fees
            if edge < min_edge:
                continue
            group = f"binarb-{uuid.uuid4().hex[:8]}"
            # Depth available at top of book limits the basket size (contracts).
            depth = min(b.asks[0].size for b in books)
            for (outcome, tid), book in zip(tokens, books):
                signals.append(
                    Signal(
                        strategy="pm_binary_arb",
                        venue="polymarket",
                        market_id=m["conditionId"],
                        token_id=tid,
                        market_name=f"{m.get('question', '?')} [{outcome}]",
                        side="buy",
                        limit_price=book.best_ask,
                        size_usd=depth * book.best_ask,
                        edge=edge,
                        group_id=group,
                        note=f"YES+NO asks sum {total_ask:.3f} + fees {fees:.3f}",
                        fee_rate_bps=int(m.get("takerBaseFee") or 0),
                    )
                )
    return signals
