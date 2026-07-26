"""Mint-and-sell arbitrage (the sell side of complement arbitrage).

A binary market's YES+NO pair can be minted for exactly $1 (CTF split).
When YES bid + NO bid exceeds $1 plus both sell fees, minting sets and
selling both legs into the bids is riskless instant profit — no position,
no resolution wait. Same for negRisk events when all YES bids sum > $1.

Paper mode executes the round trip synchronously (trades + settlement rows,
cash bump). Live mode would need CTF split transactions on Polygon — not
implemented; live runs log the opportunity and skip.
"""
import uuid

from ..data import polymarket as pm
from ..engine import store


def _sellable(book, max_usd: float) -> tuple[float, float]:
    """(contracts, proceeds) selling into bids from the top, capped by notional."""
    contracts = 0.0
    proceeds = 0.0
    for lvl in book.bids:
        take = min(lvl.size, max(0.0, (max_usd - proceeds)) / max(lvl.price, 1e-6))
        if take <= 0:
            break
        contracts += take
        proceeds += take * lvl.price
    return contracts, proceeds


def scan_and_execute(cfg: dict, conn, events: list[dict], books_cache: dict) -> int:
    p = cfg["strategies"]["pm_mint_arb"]
    min_edge = p["min_edge"]
    max_usd = cfg["risk"]["max_order_usd"]
    live = cfg["mode"] == "live"
    executed = 0

    for ev in events:
        # --- binary complement: YES bid + NO bid > $1 + fees ---
        for m in ev.get("markets", []):
            if not pm.is_tradeable(m):
                continue
            tokens = pm.market_tokens(m)
            if len(tokens) != 2:
                continue
            books = [books_cache.get(tid) for _, tid in tokens]
            if any(b is None or b.best_bid is None for b in books):
                continue
            bid_sum = sum(b.best_bid for b in books)
            fees = sum(pm.taker_fee_per_share(m, b.best_bid) for b in books)
            edge = bid_sum - fees - 1.0
            if edge < min_edge:
                continue
            executed += _execute_mint(
                cfg, conn, live, m, list(zip(tokens, books)), edge, max_usd,
                label=f"{m.get('question', '?')} (mint YES+NO, bids sum {bid_sum:.3f})",
            )

        # --- negRisk: sum of all YES bids > $1 + fees ---
        if ev.get("negRisk"):
            legs = []
            ok = True
            for m in ev.get("markets", []):
                if not pm.is_tradeable(m):
                    ok = False
                    break
                yes = next(((o, t) for o, t in pm.market_tokens(m) if o.lower() == "yes"), None)
                book = books_cache.get(yes[1]) if yes else None
                if book is None or book.best_bid is None:
                    ok = False
                    break
                legs.append(((yes[0], yes[1]), book, m))
            if ok and len(legs) >= 3:
                bid_sum = sum(b.best_bid for _, b, _ in legs)
                fees = sum(pm.taker_fee_per_share(m, b.best_bid) for _, b, m in legs)
                edge = bid_sum - fees - 1.0
                if edge >= min_edge:
                    executed += _execute_mint(
                        cfg, conn, live,
                        legs[0][2], [(t, b) for t, b, _ in legs], edge, max_usd,
                        label=f"{ev.get('title', '?')} (mint {len(legs)}-outcome set, "
                              f"YES bids sum {bid_sum:.3f})",
                    )
    return executed


def _execute_mint(cfg, conn, live, market, token_books, edge, max_usd, label) -> int:
    # Sets are limited by the thinnest leg's top-of-book depth.
    sets = min(_sellable(b, max_usd)[0] for _, b in token_books)
    sets = min(sets, max_usd)  # $1/set
    if sets < 5:
        return 0
    if live:
        store.log(conn, f"MINT ARB (live not implemented, skipping): {label}, edge {edge:.3f}")
        return 0

    cash = store.get_state(conn, "cash", 0.0) or 0.0
    if sets > cash:
        sets = cash
    if sets < 5:
        return 0

    proceeds = 0.0
    group = f"mint-{uuid.uuid4().hex[:8]}"
    fee_bps = int(market.get("takerBaseFee") or 0)
    for (outcome, tid), book in token_books:
        filled, leg_proceeds = 0.0, 0.0
        remaining = sets
        for lvl in book.bids:
            take = min(lvl.size, remaining)
            filled += take
            leg_proceeds += take * lvl.price
            remaining -= take
            if remaining <= 1e-9:
                break
        avg = leg_proceeds / max(filled, 1e-9)
        fee = fee_bps / 1e4 * min(avg, 1 - avg) * filled
        proceeds += leg_proceeds - fee
        conn.execute(
            "INSERT INTO trades(ts, mode, strategy, venue, market_id, token_id, market_name,"
            " side, contracts, avg_price, cost_usd, fee_usd, group_id, note)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (store.now(), "paper", "pm_mint_arb", "polymarket", market.get("conditionId"),
             tid, f"{label} [{outcome}]", "sell", filled, avg, -leg_proceeds, fee, group, ""),
        )

    pnl = proceeds - sets
    store.set_state(conn, "cash", cash - sets + proceeds)
    conn.execute(
        "INSERT INTO settlements(ts, venue, market_id, token_id, market_name, strategy,"
        " contracts, cost_usd, payout_usd, pnl_usd) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (store.now(), "polymarket", market.get("conditionId"), group, label,
         "pm_mint_arb", sets, sets, proceeds, pnl),
    )
    store.log(conn, f"MINT ARB {label}: {sets:.0f} sets, pnl ${pnl:+.2f}")
    return 1
