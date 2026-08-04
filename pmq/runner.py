"""Main trading loop: scan -> signal -> risk -> execute -> settle -> snapshot."""
import socket
import time
import traceback
from collections import defaultdict

SINGLETON_PORT = 47831  # held while a loop runs; second instance exits cleanly


def _acquire_singleton() -> socket.socket | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", SINGLETON_PORT))
        return s  # released automatically when the process dies
    except OSError:
        s.close()
        return None

from . import config
from .data import kalshi as ks
from .data import polymarket as pm
from .engine import settle, store
from .engine.paper import PaperExecutor
from .engine.risk import MIN_ORDER_USD, RiskManager
from .strategies import (
    favorite_decay,
    pm_binary_arb,
    pm_mint_arb,
    pm_negrisk_arb,
    pm_weather_lag,
    weather_lag,
    xplat_arb,
)


def _collect_token_ids(events: list[dict]) -> list[str]:
    ids = []
    for ev in events:
        for m in ev.get("markets", []):
            if pm.is_tradeable(m):
                ids.extend(t for _, t in pm.market_tokens(m))
    return ids


def run_cycle(cfg: dict, conn, discover: bool = False) -> dict:
    """One full pass. Returns summary counts."""
    rm = RiskManager(cfg, conn)
    halt = rm.halted()

    n_events = max(
        cfg["strategies"]["pm_binary_arb"]["scan_top_events"],
        cfg["strategies"]["pm_negrisk_arb"]["scan_top_events"],
    )
    events = pm.fetch_top_events(n_events)
    books = pm.fetch_books(_collect_token_ids(events))

    if discover and cfg["strategies"]["xplat_arb"]["enabled"]:
        kalshi_markets = ks.fetch_matchable_markets()
        pairs = xplat_arb.discover_pairs(cfg, events, kalshi_markets)
        store.log(
            conn,
            f"pair discovery: {len(kalshi_markets)} matchable Kalshi markets, "
            f"{len(pairs)} total pairs in pairs.json",
        )

    signals = []
    scfg = cfg["strategies"]
    if scfg["pm_binary_arb"]["enabled"]:
        signals += pm_binary_arb.scan(cfg, events[: scfg["pm_binary_arb"]["scan_top_events"]], books)
    if scfg["pm_negrisk_arb"]["enabled"]:
        signals += pm_negrisk_arb.scan(cfg, events[: scfg["pm_negrisk_arb"]["scan_top_events"]], books)
    if scfg["xplat_arb"]["enabled"]:
        signals += xplat_arb.scan(cfg, events, books, conn)
    open_ids = {r["market_id"] for r in conn.execute("SELECT market_id FROM positions")}
    if scfg.get("weather_lag", {}).get("enabled"):
        signals += weather_lag.scan(cfg, open_ids)
    if scfg.get("pm_weather_lag", {}).get("enabled"):
        signals += pm_weather_lag.scan(cfg, events, books, open_ids)
    mint_count = 0
    if scfg.get("pm_mint_arb", {}).get("enabled") and not halt:
        mint_count = pm_mint_arb.scan_and_execute(cfg, conn, events, books)
    if scfg["favorite_decay"]["enabled"]:
        fav = favorite_decay.scan(cfg, events, books, open_ids)
        cap = scfg["favorite_decay"]["max_open_positions"] - sum(
            1 for r in conn.execute("SELECT 1 FROM positions WHERE strategy='favorite_decay'")
        )
        signals += sorted(fav, key=lambda s: -s.edge)[: max(cap, 0)]

    # Never add to a market we already hold: real arbs get consumed by the
    # market, but the paper simulator doesn't deplete the book, so re-entering
    # each cycle would compound phantom profit. Held legs kill their basket.
    held = {(r["venue"], r["market_id"]) for r in conn.execute("SELECT venue, market_id FROM positions")}
    held_groups = {s.group_id for s in signals if s.group_id and (s.venue, s.market_id) in held}
    signals = [
        s for s in signals
        if (s.venue, s.market_id) not in held and s.group_id not in held_groups
    ]

    fills = 0
    if halt:
        store.log(conn, f"trading halted: {halt}", level="WARN")
    elif signals:
        # Size every leg; drop whole groups where any leg hit a hard cap.
        # Basket legs waive the per-order minimum (min_notional=0) — the floor
        # is meant to stop uneconomic standalone orders, but applied per leg it
        # silently deleted whole arbs whose cheap side was worth under $5.
        sized, dead_groups = [], {}
        for sig in signals:
            usd, why = rm.size_order(sig, min_notional=0.0 if sig.group_id else None)
            if usd <= 0:
                store.log(
                    conn,
                    f"signal blocked [{sig.strategy}] {sig.market_name[:80]}: {why}",
                    level="WARN",
                )
                if sig.group_id:
                    dead_groups.setdefault(sig.group_id, why)
            sized.append((sig, usd))

        # The minimum applies to the basket as a whole.
        basket_usd = defaultdict(float)
        for s, u in sized:
            if s.group_id:
                basket_usd[s.group_id] += u
        for gid, total in basket_usd.items():
            if gid not in dead_groups and total < MIN_ORDER_USD:
                dead_groups[gid] = f"basket total ${total:.2f} below ${MIN_ORDER_USD:.2f} minimum"
                store.log(conn, f"basket {gid} dropped: {dead_groups[gid]}", level="WARN")

        sized = [(s, u) for s, u in sized if u > 0 and s.group_id not in dead_groups]
        if sized:
            if cfg["mode"] == "live":
                from .engine.live import LiveExecutor

                fills = LiveExecutor(cfg, conn).execute(sized)
            else:
                fills = PaperExecutor(cfg, conn, books).execute(sized)

    positions_value = settle.settle_and_mark(conn, books)
    cash = store.get_state(conn, "cash", 0.0) or 0.0
    equity = cash + positions_value
    conn.execute(
        "INSERT OR REPLACE INTO equity(ts, cash, positions_value, equity) VALUES(?,?,?,?)",
        (store.now(), cash, positions_value, equity),
    )
    conn.commit()
    return {
        "events": len(events),
        "signals": len(signals),
        "fills": fills,
        "mints": mint_count,
        "cash": cash,
        "positions_value": positions_value,
        "equity": equity,
        "halted": halt or "",
    }


def main_loop(once: bool = False) -> None:
    lock = _acquire_singleton()
    if lock is None:
        print("another pmq loop is already running; exiting.", flush=True)
        return
    cfg = config.load()
    conn = store.connect()
    if not once and cfg.get("dashboard", {}).get("enabled", True):
        from . import dashboard

        port = cfg.get("dashboard", {}).get("port", dashboard.DEFAULT_PORT)
        try:
            dashboard.serve(port, background=True)
            store.log(conn, f"dashboard: http://127.0.0.1:{port}")
        except OSError as e:
            store.log(conn, f"dashboard failed to start on port {port}: {e}", level="WARN")
    if not once and cfg.get("research", {}).get("updown_collector_enabled"):
        from . import collector

        collector.start_collector_thread(cfg["research"].get("updown_sample_seconds", 10))
        store.log(conn, "up/down research collector started (passive, no trading)")
    if store.get_state(conn, "cash") is None:
        store.set_state(conn, "cash", cfg["paper_starting_cash"])
        store.log(conn, f"initialized paper bankroll: ${cfg['paper_starting_cash']:.2f}")
        conn.commit()

    cycle = 0
    while True:
        cycle += 1
        try:
            # Full Kalshi pair discovery is heavy; refresh every 10th cycle.
            summary = run_cycle(cfg, conn, discover=(cycle % 10 == 1))
            store.log(
                conn,
                f"cycle {cycle}: {summary['signals']} signals, {summary['fills']} fills, "
                f"{summary['mints']} mints, "
                f"equity ${summary['equity']:.2f} (cash ${summary['cash']:.2f} + "
                f"positions ${summary['positions_value']:.2f})"
                + (f" [HALTED: {summary['halted']}]" if summary["halted"] else ""),
            )
            conn.commit()
        except Exception:
            store.log(conn, f"cycle {cycle} error:\n{traceback.format_exc()}", level="ERROR")
            conn.commit()
        if once:
            break
        time.sleep(cfg["loop_interval_seconds"])
