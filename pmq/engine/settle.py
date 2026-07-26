"""Settlement and mark-to-market for open positions."""
import json

from ..data import kalshi as ks
from ..data import polymarket as pm
from . import store


def settle_and_mark(conn, books_cache: dict) -> float:
    """Settle resolved markets, mark the rest to mid. Returns positions value."""
    positions = conn.execute("SELECT * FROM positions").fetchall()
    positions_value = 0.0

    for pos in positions:
        payout = None
        mark = None
        if pos["venue"] == "polymarket":
            market = pm.fetch_market_by_condition(pos["market_id"])
            if market is not None:
                idx = _outcome_index(market, pos["token_id"])
                if idx is not None:
                    payout = pm.resolution_payout(market, idx)
            book = books_cache.get(pos["token_id"])
            if book and book.best_bid is not None and book.best_ask is not None:
                mark = (book.best_bid + book.best_ask) / 2
        elif pos["venue"] == "kalshi":
            market = ks.fetch_market(pos["market_id"])
            if market is not None:
                payout = ks.resolution_payout(market, pos["token_id"])
                if payout is None:
                    bid = market.get(f"{pos['token_id']}_bid")
                    ask = market.get(f"{pos['token_id']}_ask")
                    if bid and ask:
                        mark = (bid + ask) / 200.0

        if payout is not None:
            proceeds = payout * pos["contracts"]
            pnl = proceeds - pos["cost_usd"]
            cash = store.get_state(conn, "cash", 0.0) or 0.0
            store.set_state(conn, "cash", cash + proceeds)
            conn.execute(
                "INSERT INTO settlements(ts, venue, market_id, token_id, market_name,"
                " strategy, contracts, cost_usd, payout_usd, pnl_usd)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (store.now(), pos["venue"], pos["market_id"], pos["token_id"],
                 pos["market_name"], pos["strategy"], pos["contracts"],
                 pos["cost_usd"], proceeds, pnl),
            )
            conn.execute(
                "DELETE FROM positions WHERE venue=? AND market_id=? AND token_id=?",
                (pos["venue"], pos["market_id"], pos["token_id"]),
            )
            store.log(conn, f"SETTLED {pos['market_name']}: payout ${proceeds:.2f}, pnl ${pnl:+.2f}")
        else:
            value = (mark if mark is not None else pos["cost_usd"] / max(pos["contracts"], 1e-9)) * pos["contracts"]
            positions_value += value

    return positions_value


def _outcome_index(market: dict, token_id: str) -> int | None:
    try:
        token_ids = json.loads(market.get("clobTokenIds") or "[]")
        return token_ids.index(token_id)
    except (json.JSONDecodeError, ValueError):
        return None
