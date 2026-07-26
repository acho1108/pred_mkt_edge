"""Favorite-longshot bias harvesting.

Prediction markets systematically underprice heavy favorites close to
resolution (the favorite-longshot bias: longshots are overbought, favorites
underbought). Buying liquid favorites in the 94-98.5c band with <72h to
close collects that premium. Unlike the arb strategies this carries real
tail risk — a 96c favorite losing costs 24x the typical win — so position
sizes and the number of concurrent positions are hard-capped, and it is the
first strategy to disable if drawdown bites.
"""
import re
from datetime import datetime, timezone

from ..data import polymarket as pm
from ..models import Signal

# Weather markets belong to weather_lag, which prices them from recorded
# observations; buying them blind at 94-98c is the documented "trap zone"
# (high WR, ~zero net edge) from the PolySniper post-mortem.
_WEATHER_RE = re.compile(r"temperature|°[CF]|\bdegrees\b", re.IGNORECASE)


def scan(cfg: dict, events: list[dict], books_cache: dict, open_market_ids: set[str]) -> list[Signal]:
    p = cfg["strategies"]["favorite_decay"]
    now = datetime.now(timezone.utc)
    signals: list[Signal] = []

    for ev in events:
        for m in ev.get("markets", []):
            if not pm.is_tradeable(m):
                continue
            if m.get("conditionId") in open_market_ids:
                continue  # one bite per market
            if float(m.get("volume24hr") or 0) < p["min_volume_24h"]:
                continue
            if p.get("exclude_weather", True) and _WEATHER_RE.search(m.get("question") or ""):
                continue
            end = m.get("endDate")
            if not end:
                continue
            try:
                end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
            except ValueError:
                continue
            hours_left = (end_dt - now).total_seconds() / 3600
            if not (0.5 <= hours_left <= p["max_hours_to_close"]):
                continue
            for i, (outcome, tid) in enumerate(pm.market_tokens(m)):
                book = books_cache.get(tid)
                if book is None or book.best_ask is None:
                    continue
                ask = book.best_ask
                fee = pm.taker_fee_per_share(m, ask)
                if p["min_price"] <= ask <= p["max_price"] and (1.0 - ask - fee) > 0.01:
                    signals.append(
                        Signal(
                            strategy="favorite_decay",
                            venue="polymarket",
                            market_id=m["conditionId"],
                            token_id=tid,
                            market_name=f"{m.get('question', '?')} [{outcome}]",
                            side="buy",
                            limit_price=ask,
                            size_usd=p["max_order_usd"],
                            edge=1.0 - ask - fee,
                            note=f"{hours_left:.0f}h to close, ask {ask:.3f}, fee {fee:.4f}",
                            fee_rate_bps=int(m.get("takerBaseFee") or 0),
                        )
                    )
                    break  # only the favorite side of one market
    return signals
