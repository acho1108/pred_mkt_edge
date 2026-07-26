"""Kalshi public data client (trade-api v2). Prices arrive in cents; we normalize to dollars."""
from ..http import get_json
from ..models import BookLevel, OrderBook

BASE = "https://api.elections.kalshi.com/trade-api/v2"


def match_text(market: dict) -> str:
    """Text used for cross-venue matching: event title, market title, strike subtitle."""
    parts = [
        market.get("_event_title", ""),
        market.get("title", ""),
        market.get("yes_sub_title") or market.get("subtitle") or "",
    ]
    return " ".join(p for p in parts if p)


def is_parlay(market: dict) -> bool:
    """Multi-leg parlay markets can't correspond to a single Polymarket question."""
    return "MULTIGAME" in (market.get("ticker") or "") or "," in (market.get("title") or "")


def fetch_matchable_markets(max_events: int = 4000) -> list[dict]:
    """Markets worth cross-venue matching, via the events endpoint.

    The flat /markets list is ~99% sports parlays (each sports event explodes
    into hundreds of combo markets), so paging it never reaches the
    politics/econ/crypto markets that actually overlap with Polymarket.
    Events are compact and carry a category; we skip Sports entirely.
    """
    out: list[dict] = []
    seen_events = 0
    cursor = None
    while seen_events < max_events:
        params = {"status": "open", "limit": 200, "with_nested_markets": "true"}
        if cursor:
            params["cursor"] = cursor
        res = get_json(f"{BASE}/events", params=params)
        events = res.get("events", [])
        if not events:
            break
        seen_events += len(events)
        for ev in events:
            if ev.get("category") == "Sports":
                continue
            for m in ev.get("markets") or []:
                if m.get("status") != "active":
                    continue
                m["_event_title"] = ev.get("title", "")
                m["_category"] = ev.get("category", "")
                out.append(m)
        cursor = res.get("cursor")
        if not cursor:
            break
    return out


def fetch_open_markets(max_markets: int = 15000) -> list[dict]:
    markets: list[dict] = []
    cursor = None
    while len(markets) < max_markets:
        params = {"limit": 1000, "status": "open"}
        if cursor:
            params["cursor"] = cursor
        res = get_json(f"{BASE}/markets", params=params)
        batch = res.get("markets", [])
        if not batch:
            break
        markets.extend(batch)
        cursor = res.get("cursor")
        if not cursor:
            break
    return markets


def fetch_orderbook(ticker: str) -> dict[str, OrderBook]:
    """Returns {'yes': OrderBook, 'no': OrderBook} in dollar prices.

    Kalshi returns resting bids for each side; the ask for YES is implied
    by the best NO bid (yes_ask = 1 - no_bid) since contracts sum to $1.

    The current API nests dollar-string levels under orderbook_fp
    (yes_dollars/no_dollars, price-ascending); the legacy cents format
    under orderbook is kept as fallback.
    """
    res = get_json(f"{BASE}/markets/{ticker}/orderbook")
    fp = res.get("orderbook_fp") or {}
    if fp.get("yes_dollars") or fp.get("no_dollars"):
        yes_bids = [BookLevel(float(p), float(q)) for p, q in (fp.get("yes_dollars") or [])]
        no_bids = [BookLevel(float(p), float(q)) for p, q in (fp.get("no_dollars") or [])]
    else:
        ob = res.get("orderbook") or {}
        yes_bids = [BookLevel(p / 100.0, q) for p, q in (ob.get("yes") or [])]
        no_bids = [BookLevel(p / 100.0, q) for p, q in (ob.get("no") or [])]
    yes_bids.sort(key=lambda l: -l.price)
    no_bids.sort(key=lambda l: -l.price)
    yes_asks = [BookLevel(round(1 - l.price, 4), l.size) for l in no_bids]
    no_asks = [BookLevel(round(1 - l.price, 4), l.size) for l in yes_bids]
    return {
        "yes": OrderBook(bids=yes_bids, asks=yes_asks),
        "no": OrderBook(bids=no_bids, asks=no_asks),
    }


def fetch_market(ticker: str) -> dict | None:
    res = get_json(f"{BASE}/markets/{ticker}")
    return res.get("market")


def taker_fee(price: float, contracts: float) -> float:
    """Kalshi general-market taker fee: 0.07 * C * P * (1-P), rounded up to the cent."""
    import math

    fee = 0.07 * contracts * price * (1 - price)
    return math.ceil(fee * 100) / 100


def resolution_payout(market: dict, side: str) -> float | None:
    """Payout per contract for a settled market, else None.

    Kalshi reports resolved markets as 'finalized' (and historically
    'settled'); both carry a definitive result field.
    """
    if market.get("status") not in ("settled", "finalized"):
        return None
    result = market.get("result")  # 'yes' | 'no'
    if result not in ("yes", "no"):
        return None
    return 1.0 if result == side else 0.0
