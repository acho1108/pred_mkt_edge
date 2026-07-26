"""Passive research collector for crypto up/down markets (no trading).

Purpose: test whether order-book imbalance — the strongest signal in the
prior PolySniper dataset (low ask depth -> 94% WR vs 51%, p<0.0001 on 1,723
trades) — still clears Polymarket's current two-sided fee structure
(taker AND maker base fee 1000 = 10% x min(p,1-p) per share, verified live
2026-07-07). Collect ~2 weeks of book+spot snapshots, then analyze offline.
No orders are ever placed from this module.

Market slugs are deterministic: {btc,eth,sol}-updown-{5m,15m}-<window start
epoch>, so windows are computed, not searched. Snapshots go to research.db
(separate file so pmq.db stays lean).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone

from .config import ROOT
from .data import polymarket as pm
from .http import get_json

RESEARCH_DB = ROOT / "research.db"
ASSETS = ("btc", "eth", "sol")
HORIZONS = {"5m": 300, "15m": 900}

SCHEMA = """
CREATE TABLE IF NOT EXISTS updown_snapshots (
    ts TEXT NOT NULL,
    slug TEXT NOT NULL,
    asset TEXT NOT NULL,
    horizon TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    window_end INTEGER NOT NULL,
    secs_left REAL,
    spot REAL,
    up_bid REAL, up_ask REAL,
    bid_depth_2c REAL, ask_depth_2c REAL,
    bid_depth_5c REAL, ask_depth_5c REAL,
    imbalance_2c REAL,
    book_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_snap_slug ON updown_snapshots(slug);
CREATE TABLE IF NOT EXISTS updown_outcomes (
    slug TEXT PRIMARY KEY,
    asset TEXT, horizon TEXT,
    window_start INTEGER,
    outcome TEXT,          -- 'up' | 'down'
    resolved_ts TEXT
);
CREATE TABLE IF NOT EXISTS updown_markets (
    slug TEXT PRIMARY KEY,
    condition_id TEXT,
    up_token_id TEXT,
    first_seen TEXT
);
"""


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(RESEARCH_DB, timeout=10)
    conn.executescript(SCHEMA)
    return conn


def _current_slugs(now_epoch: int) -> list[tuple[str, str, str, int, int]]:
    """(slug, asset, horizon, start, end) for windows active right now."""
    out = []
    for asset in ASSETS:
        for hname, secs in HORIZONS.items():
            start = (now_epoch // secs) * secs
            out.append((f"{asset}-updown-{hname}-{start}", asset, hname, start, start + secs))
    return out


def _market_for_slug(conn, slug: str) -> tuple[str, str] | None:
    """(condition_id, up_token_id) from cache or Gamma."""
    row = conn.execute(
        "SELECT condition_id, up_token_id FROM updown_markets WHERE slug=?", (slug,)
    ).fetchone()
    if row:
        return row if row[0] else None
    try:
        events = get_json("https://gamma-api.polymarket.com/events", params={"slug": slug})
    except RuntimeError:
        return None
    cond = up_token = None
    if events:
        for m in events[0].get("markets", []):
            tokens = dict(pm.market_tokens(m))
            up = tokens.get("Up") or tokens.get("Yes")
            if up:
                cond, up_token = m.get("conditionId"), up
                break
    conn.execute(
        "INSERT OR REPLACE INTO updown_markets(slug, condition_id, up_token_id, first_seen)"
        " VALUES(?,?,?,?)",
        (slug, cond, up_token, datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    conn.commit()
    return (cond, up_token) if cond else None


_spot_cache: dict[str, tuple[float, float]] = {}


def _spot(asset: str) -> float | None:
    """Coinbase public spot (research proxy; venue oracle is ground truth)."""
    now = time.time()
    cached = _spot_cache.get(asset)
    if cached and now - cached[0] < 5:
        return cached[1]
    try:
        res = get_json(f"https://api.coinbase.com/v2/prices/{asset.upper()}-USD/spot")
        px = float(res["data"]["amount"])
        _spot_cache[asset] = (now, px)
        return px
    except (RuntimeError, KeyError, ValueError):
        return None


def _depth(levels, best: float | None, cents: float) -> float:
    if best is None:
        return 0.0
    return sum(l.size for l in levels if abs(l.price - best) <= cents + 1e-9)


def _snapshot_window(conn, slug, asset, horizon, start, end) -> None:
    ids = _market_for_slug(conn, slug)
    if ids is None:
        return
    _, up_token = ids
    books = pm.fetch_books([up_token])
    book = books.get(up_token)
    if book is None:
        return
    bid, ask = book.best_bid, book.best_ask
    bd2, ad2 = _depth(book.bids, bid, 0.02), _depth(book.asks, ask, 0.02)
    conn.execute(
        "INSERT INTO updown_snapshots(ts, slug, asset, horizon, window_start, window_end,"
        " secs_left, spot, up_bid, up_ask, bid_depth_2c, ask_depth_2c,"
        " bid_depth_5c, ask_depth_5c, imbalance_2c, book_json)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            datetime.now(timezone.utc).isoformat(timespec="seconds"), slug, asset, horizon,
            start, end, round(end - time.time(), 1), _spot(asset), bid, ask, bd2, ad2,
            _depth(book.bids, bid, 0.05), _depth(book.asks, ask, 0.05),
            round(bd2 / ad2, 4) if ad2 > 0 else None,
            json.dumps({
                "bids": [(l.price, l.size) for l in book.bids[:6]],
                "asks": [(l.price, l.size) for l in book.asks[:6]],
            }),
        ),
    )


def _resolve_finished(conn) -> None:
    """Mark outcomes for windows that ended >2 min ago and lack an outcome."""
    cutoff = int(time.time()) - 120
    rows = conn.execute(
        "SELECT DISTINCT s.slug, s.asset, s.horizon, s.window_start FROM updown_snapshots s"
        " LEFT JOIN updown_outcomes o ON o.slug = s.slug"
        " WHERE o.slug IS NULL AND s.window_end < ?"
        " LIMIT 12",
        (cutoff,),
    ).fetchall()
    for slug, asset, horizon, start in rows:
        row = conn.execute(
            "SELECT condition_id FROM updown_markets WHERE slug=?", (slug,)
        ).fetchone()
        if not row or not row[0]:
            continue
        market = pm.fetch_market_by_condition(row[0])
        if market is None or not market.get("closed"):
            continue
        try:
            outcomes = json.loads(market.get("outcomes") or "[]")
            prices = json.loads(market.get("outcomePrices") or "[]")
        except json.JSONDecodeError:
            continue
        winner = None
        for name, price in zip(outcomes, prices):
            if float(price) == 1.0:
                winner = "up" if name.lower() in ("up", "yes") else "down"
        if winner:
            conn.execute(
                "INSERT OR REPLACE INTO updown_outcomes(slug, asset, horizon, window_start,"
                " outcome, resolved_ts) VALUES(?,?,?,?,?,?)",
                (slug, asset, horizon, start, winner,
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )


def collector_loop(sample_seconds: int = 10) -> None:
    conn = _db()
    last_resolve = 0.0
    while True:
        started = time.time()
        try:
            for slug, asset, horizon, start, end in _current_slugs(int(started)):
                _snapshot_window(conn, slug, asset, horizon, start, end)
            if started - last_resolve > 120:
                _resolve_finished(conn)
                last_resolve = started
            conn.commit()
        except Exception:  # noqa: BLE001 — research thread must never die
            conn.rollback()
        time.sleep(max(1.0, sample_seconds - (time.time() - started)))


def start_collector_thread(sample_seconds: int = 10) -> None:
    threading.Thread(
        target=collector_loop, args=(sample_seconds,), daemon=True, name="updown-collector"
    ).start()


def research_status() -> dict:
    conn = _db()
    snap = conn.execute(
        "SELECT COUNT(*) n, COUNT(DISTINCT slug) w, MIN(ts) t0, MAX(ts) t1 FROM updown_snapshots"
    ).fetchone()
    outc = conn.execute(
        "SELECT COUNT(*) n, SUM(CASE WHEN outcome='up' THEN 1 ELSE 0 END) ups FROM updown_outcomes"
    ).fetchone()
    return {
        "snapshots": snap[0], "windows_seen": snap[1],
        "first": snap[2], "last": snap[3],
        "outcomes": outc[0], "ups": outc[1],
    }
