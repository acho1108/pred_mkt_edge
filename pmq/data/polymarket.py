"""Polymarket data client.

Gamma API  (https://gamma-api.polymarket.com) — market/event metadata.
CLOB API   (https://clob.polymarket.com)      — order books.
Both are public and need no auth for reads.
"""
import json

from ..http import get_json, post_json
from ..models import BookLevel, OrderBook

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


def fetch_events(limit: int = 100, offset: int = 0) -> list[dict]:
    """Open events sorted by 24h volume, with nested markets."""
    return get_json(
        f"{GAMMA}/events",
        params={
            "closed": "false",
            "active": "true",
            "limit": limit,
            "offset": offset,
            "order": "volume24hr",
            "ascending": "false",
        },
    )


def fetch_top_events(n: int) -> list[dict]:
    events: list[dict] = []
    offset = 0
    while len(events) < n:
        batch = fetch_events(limit=min(100, n - len(events)), offset=offset)
        if not batch:
            break
        events.extend(batch)
        offset += len(batch)
    return events


def market_tokens(market: dict) -> list[tuple[str, str]]:
    """[(outcome_name, clob_token_id), ...] for a gamma market dict."""
    try:
        outcomes = json.loads(market.get("outcomes") or "[]")
        token_ids = json.loads(market.get("clobTokenIds") or "[]")
    except json.JSONDecodeError:
        return []
    return list(zip(outcomes, token_ids))


def is_tradeable(market: dict) -> bool:
    return (
        market.get("enableOrderBook", False)
        and market.get("active", False)
        and not market.get("closed", True)
        and float(market.get("liquidity") or 0) > 0
    )


def fetch_books(token_ids: list[str]) -> dict[str, OrderBook]:
    """Batch-fetch order books. Returns {token_id: OrderBook}."""
    out: dict[str, OrderBook] = {}
    for i in range(0, len(token_ids), 50):
        chunk = token_ids[i : i + 50]
        raw = post_json(f"{CLOB}/books", [{"token_id": t} for t in chunk])
        for entry in raw:
            book = OrderBook(
                bids=sorted(
                    (BookLevel(float(l["price"]), float(l["size"])) for l in entry.get("bids", [])),
                    key=lambda l: -l.price,
                ),
                asks=sorted(
                    (BookLevel(float(l["price"]), float(l["size"])) for l in entry.get("asks", [])),
                    key=lambda l: l.price,
                ),
            )
            out[entry["asset_id"]] = book
    return out


def fetch_market_by_condition(condition_id: str) -> dict | None:
    """Gamma excludes closed markets from condition_ids lookups unless
    closed=true is passed explicitly — and settlement mostly queries markets
    that just closed, so try that first."""
    for extra in ({"closed": "true"}, {}):
        res = get_json(f"{GAMMA}/markets", params={"condition_ids": condition_id, **extra})
        if res:
            return res[0]
    return None


def taker_fee_per_share(market: dict, price: float) -> float:
    """Polymarket taker fee in dollars per share at the given price.

    Since mid-2026 most markets carry takerBaseFee=1000 (10%), charged as
    rate * min(p, 1-p) per share — small near the extremes, ~5c at p=0.5.
    """
    bps = int(market.get("takerBaseFee") or 0)
    return bps / 1e4 * min(price, 1 - price)


def resolution_payout(market: dict, outcome_index: int) -> float | None:
    """If the market is resolved, payout per contract (0 or 1) for the outcome, else None."""
    if not market.get("closed"):
        return None
    try:
        prices = json.loads(market.get("outcomePrices") or "[]")
        p = float(prices[outcome_index])
    except (json.JSONDecodeError, IndexError, ValueError):
        return None
    # Resolved markets report exact 0/1 outcome prices; anything else means not final yet.
    if p in (0.0, 1.0):
        return p
    return None
